"""Cluster-based demand forecasting with model selection.

Every product series belongs to a demand-pattern cluster (k-means in 01_store_segmentation,
table ml_product_segments). A library of candidate models is backtested on several rolling forecast
origins; for each selection group (by default the cluster split by product role, menu item or bundle)
the candidate with the lowest pooled WMAPE becomes the group's champion and forecasts every series of
the group.

    WMAPE = sum(|actual - forecast|) / sum(|actual|)

i.e. the MAPE weighted by volume (identical to the WAPE used elsewhere in the project). Pooling the
errors of all series, days and folds of a group makes the choice much more stable than picking a
model per series on a single validation window, which is what the forecast did before.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.pipeline import make_pipeline

from .features import PRODUCT_FEATURES, categorizer, hgb

UNCLUSTERED = "Unclustered"

# Candidate library. Base models are fitted on the history before each forecast origin; blends average
# two base forecasts. Order matters only for ties (the first candidate wins).
BASE_MODELS = ["seasonal_naive_8w", "seasonal_naive_4w", "holt_winters", "global_gbm", "cluster_gbm"]
BLENDS = {
    "blend_gbm_naive": ("global_gbm", "seasonal_naive_8w"),     # the 50/50 blend the forecast already used
    "blend_gbm_hw": ("global_gbm", "holt_winters"),
    "blend_cluster_gbm_naive": ("cluster_gbm", "seasonal_naive_8w"),
}
CANDIDATES = BASE_MODELS + list(BLENDS)
CANDIDATE_DESCRIPTIONS = {
    "seasonal_naive_8w": "Same-weekday average of the 8 weeks before the forecast origin (the baseline).",
    "seasonal_naive_4w": "Same-weekday average of the 4 weeks before the forecast origin.",
    "holt_winters": "Exponential smoothing per series: damped additive trend and weekly seasonality, log units.",
    "global_gbm": "One gradient-boosting model for all series (calendar, sports, price, assortment, lagged level).",
    "cluster_gbm": "One gradient-boosting model per demand-pattern cluster, same features.",
    "blend_gbm_naive": "Average of global_gbm and seasonal_naive_8w.",
    "blend_gbm_hw": "Average of global_gbm and holt_winters.",
    "blend_cluster_gbm_naive": "Average of cluster_gbm and seasonal_naive_8w.",
}
# The methods the previous version chose from, per series, on a single validation window.
LEGACY_METHODS = ("global_gbm", "seasonal_naive_8w", "blend_gbm_naive")

# Unit at which a champion is chosen. "cluster_role" splits each demand-pattern cluster into menu items
# and bundles: bundles follow assortment and promotion changes that only the gradient-boosting models see.
SELECTION_LEVELS = ("cluster_role", "cluster", "series", "global")


@dataclass(frozen=True)
class Fold:
    name: str
    origin: pd.Timestamp      # first forecast day: models only see data strictly before it
    end: pd.Timestamp         # last forecast day (inclusive)
    split: str                # "selection" (chooses the champions) or "test" (scores the choice)


def wmape(actual, forecast) -> float:
    """Volume-weighted MAPE: sum(|actual - forecast|) / sum(|actual|)."""
    actual, forecast = np.asarray(actual, float), np.asarray(forecast, float)
    return float(np.abs(actual - forecast).sum() / max(np.abs(actual).sum(), 1e-9))


def rolling_folds(test_start: pd.Timestamp, last_day: pd.Timestamp, n_folds: int = 4, horizon_days: int = 91,
                  step_days: int = 30) -> list[Fold]:
    """`n_folds` selection windows of `horizon_days` that all end before `test_start`, plus the test window.

    Selection origins move back `step_days` at a time from test_start - horizon_days, so the most recent
    selection window ends the day before the test window starts and none of them sees test data.
    """
    test_start, last_day = pd.Timestamp(test_start), pd.Timestamp(last_day)
    folds = []
    for i in reversed(range(n_folds)):
        origin = test_start - pd.Timedelta(days=horizon_days + i * step_days)
        end = min(origin + pd.Timedelta(days=horizon_days - 1), test_start - pd.Timedelta(days=1))
        folds.append(Fold(f"selection_{n_folds - i}", origin, end, "selection"))
    folds.append(Fold("test", test_start, last_day, "test"))
    return folds


# --------------------------------------------------------------------------- #
# Candidate models
# --------------------------------------------------------------------------- #
def fit_gbm(train: pd.DataFrame, series: list[str], holidays: list[str], school: list[str]):
    """Gradient boosting on log1p(units) with the product as a categorical feature (the existing model)."""
    stats = train.groupby("product_key").agg(level=("y", lambda s: np.log1p(s).mean()),
                                             median_price=("avg_price", "median"))

    def prep(df: pd.DataFrame) -> pd.DataFrame:
        df = df.drop(columns=["level", "median_price"], errors="ignore").merge(
            stats, left_on="product_key", right_index=True, how="left")
        df["price_index"] = df["avg_price"] / df["median_price"]
        return df

    levels = {"product": series, "holiday": ["None"] + list(holidays), "school_period": list(school) + ["Unknown"]}
    model = make_pipeline(categorizer(levels), hgb(max_iter=600, min_samples_leaf=20))
    # Above 10,000 rows the model early-stops on a random 10% holdout chosen by row position. Spark returns
    # GROUP BY results in no particular order, so without a fixed order two runs on identical data could
    # train different models.
    tr = prep(train).sort_values(["product_key", "date"], kind="mergesort")
    model.fit(tr[PRODUCT_FEATURES], np.log1p(tr["y"]))
    return model, prep


def gbm_forecast(train: pd.DataFrame, target: pd.DataFrame, holidays: list[str], school: list[str]):
    series = sorted(set(train["product_key"]) | set(target["product_key"]))
    model, prep = fit_gbm(train, series, holidays, school)
    pred = np.clip(np.expm1(model.predict(prep(target)[PRODUCT_FEATURES])), 0, None)
    return pred, model, prep


def seasonal_naive(train: pd.DataFrame, target: pd.DataFrame, origin: pd.Timestamp, weeks: int) -> np.ndarray:
    """Average units of the same weekday over the `weeks` weeks before `origin` (product mean as fallback)."""
    win = train[(train["date"] < origin) & (train["date"] >= origin - pd.Timedelta(weeks=weeks))]
    profile = win.groupby(["product_key", "day_of_week"])["y"].mean()
    keys = pd.MultiIndex.from_frame(target[["product_key", "day_of_week"]])
    pred = profile.reindex(keys).to_numpy(dtype=float)
    fallback = target["product_key"].map(win.groupby("product_key")["y"].mean()).to_numpy(dtype=float)
    return np.where(np.isnan(pred), fallback, pred)


def holt_winters(train: pd.DataFrame, target: pd.DataFrame, origin: pd.Timestamp, history_days: int = 364,
                 min_obs: int = 56) -> np.ndarray:
    """Damped-trend, weekly-seasonal exponential smoothing per series on log1p(units).

    Missing export days inside the history are filled with the same weekday of the adjacent week (then
    interpolated) because the method needs a regular daily series; they are never scored.
    """
    from statsmodels.tsa.holtwinters import ExponentialSmoothing

    pred = np.full(len(target), np.nan)
    if target.empty:
        return pred
    horizon = (target["date"].max() - origin).days + 1
    hist = train[(train["date"] < origin) & (train["date"] >= origin - pd.Timedelta(days=history_days))]
    positions = {k: np.flatnonzero(target["product_key"].to_numpy() == k) for k in target["product_key"].unique()}
    for key, g in hist.groupby("product_key"):
        pos = positions.get(key)
        if pos is None or len(pos) == 0 or g["y"].notna().sum() < min_obs:
            continue
        s = np.log1p(g.set_index("date")["y"].sort_index())
        s = s.reindex(pd.date_range(s.index.min(), origin - pd.Timedelta(days=1), freq="D"))
        s = s.fillna(s.shift(7)).fillna(s.shift(-7)).interpolate(limit_direction="both")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                fit = ExponentialSmoothing(s.to_numpy(), trend="add", damped_trend=True, seasonal="add",
                                           seasonal_periods=7, initialization_method="estimated").fit()
            path = pd.Series(np.expm1(fit.forecast(horizon)), index=pd.date_range(origin, periods=horizon, freq="D"))
        except Exception:  # a series the optimizer cannot fit falls back to the other candidates
            continue
        pred[pos] = path.reindex(pd.DatetimeIndex(target["date"].to_numpy()[pos])).to_numpy()
    return np.clip(pred, 0, None)


def predict_candidates(train: pd.DataFrame, target: pd.DataFrame, origin: pd.Timestamp, clusters: pd.Series,
                       holidays: list[str], school: list[str], candidates=CANDIDATES):
    """Forecasts of each candidate for the `target` rows, from models fitted on `train` (date < origin).

    Returns (frame with one column per candidate aligned with `target`, fitted models). A base model that
    cannot forecast a row (too little history) falls back to global_gbm for that row.
    """
    need = set(candidates) | {m for c in candidates if c in BLENDS for m in BLENDS[c]} | {"global_gbm"}
    out = target[["date", "product_key"]].copy()
    models = {}
    out["global_gbm"], models["global_gbm"], models["global_gbm_prep"] = gbm_forecast(train, target, holidays, school)
    if "cluster_gbm" in need:
        pred = np.full(len(target), np.nan)
        g_target = target["product_key"].map(clusters).fillna(UNCLUSTERED).to_numpy()
        g_train = train["product_key"].map(clusters).fillna(UNCLUSTERED).to_numpy()
        for g in np.unique(g_target):
            mask = g_target == g
            tr = train[g_train == g]
            if tr["product_key"].nunique() == 0:
                continue
            pred[mask], models[f"cluster_gbm[{g}]"], _ = gbm_forecast(tr, target[mask], holidays, school)
        out["cluster_gbm"] = pred
    if "seasonal_naive_8w" in need:
        out["seasonal_naive_8w"] = seasonal_naive(train, target, origin, 8)
    if "seasonal_naive_4w" in need:
        out["seasonal_naive_4w"] = seasonal_naive(train, target, origin, 4)
    if "holt_winters" in need:
        out["holt_winters"] = holt_winters(train, target, origin)
    for m in need & set(BASE_MODELS):
        out[m] = out[m].fillna(out["global_gbm"])
    for blend, (a, b) in BLENDS.items():
        if blend in need:
            out[blend] = 0.5 * out[a] + 0.5 * out[b]
    return out[["date", "product_key"] + [c for c in CANDIDATES if c in need]], models


def backtest(hist: pd.DataFrame, folds: list[Fold], clusters: pd.Series, holidays: list[str], school: list[str],
             candidates=CANDIDATES, log=print) -> pd.DataFrame:
    """Long frame: one row per fold x product x day x candidate with actual `y` and `forecast`.

    `hist` needs the model features plus product_key, date, y and (optionally) product_role.
    """
    frames = []
    for f in folds:
        train = hist[hist["date"] < f.origin]
        target = hist[(hist["date"] >= f.origin) & (hist["date"] <= f.end)]
        if target.empty or train.empty:
            continue
        wide, _ = predict_candidates(train, target, f.origin, clusters, holidays, school, candidates)
        role = target["product_role"].to_numpy() if "product_role" in target else "Unknown"
        wide = wide.assign(y=target["y"].to_numpy(), product_role=role, fold=f.name, split=f.split, origin=f.origin)
        frames.append(wide)
        log(f"{f.name}: {f.origin.date()} -> {f.end.date()}, {target['product_key'].nunique()} series, "
            f"{len(target):,} rows, train to {train['date'].max().date()}")
    wide = pd.concat(frames, ignore_index=True)
    wide["cluster"] = wide["product_key"].map(clusters).fillna(UNCLUSTERED)
    cols = [c for c in candidates if c in wide.columns]
    return wide.melt(id_vars=["fold", "split", "origin", "date", "product_key", "product_role", "cluster", "y"],
                     value_vars=cols, var_name="candidate", value_name="forecast")


# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #
def selection_group(df: pd.DataFrame, level: str) -> pd.Series:
    """Label of the unit a champion is chosen for: e.g. 'High volume, soft fri · Bundle' for cluster_role."""
    if level == "cluster_role":
        return df["cluster"].astype(str) + " · " + df["product_role"].astype(str)
    if level == "cluster":
        return df["cluster"].astype(str)
    if level == "series":
        return df["product_key"].astype(str)
    if level == "global":
        return pd.Series("All series", index=df.index)
    raise ValueError(f"unknown selection level {level!r}; expected one of {SELECTION_LEVELS}")


def leaderboard(preds: pd.DataFrame, by=("cluster",)) -> pd.DataFrame:
    """Pooled WMAPE and bias per group and candidate; rank 1 = lowest WMAPE (ties: CANDIDATES order)."""
    by = list(by)
    order = {c: i for i, c in enumerate(CANDIDATES)}
    d = preds.assign(abs_err=(preds["y"] - preds["forecast"]).abs())
    agg = d.groupby(by + ["candidate"]).agg(abs_err=("abs_err", "sum"), actual=("y", "sum"),
                                            forecast=("forecast", "sum"), series=("product_key", "nunique"),
                                            rows=("y", "size")).reset_index()
    agg["wmape"] = agg["abs_err"] / agg["actual"].abs().clip(lower=1e-9)
    agg["bias"] = agg["forecast"] / agg["actual"].clip(lower=1e-9) - 1
    agg["_tie"] = agg["candidate"].map(order)
    agg = agg.sort_values(by + ["wmape", "_tie"])
    agg["rank"] = agg.groupby(by).cumcount() + 1
    return agg.drop(columns="_tie").reset_index(drop=True)


def choose(preds: pd.DataFrame, level: str, candidates=None) -> pd.Series:
    """Champion per product_key: the candidate with the lowest pooled WMAPE in the product's selection group."""
    p = preds if candidates is None else preds[preds["candidate"].isin(candidates)]
    p = p.assign(group=selection_group(p, level))
    lb = leaderboard(p, by=("group",))
    best = lb[lb["rank"] == 1].set_index("group")["candidate"]
    products = preds.drop_duplicates("product_key")
    groups = pd.Series(selection_group(products, level).to_numpy(), index=products["product_key"].to_numpy())
    return groups.map(best).rename("candidate")


def apply_choice(preds: pd.DataFrame, choice: pd.Series) -> pd.DataFrame:
    """Rows of `preds` whose candidate is the champion of their product."""
    return preds[preds["candidate"] == preds["product_key"].map(choice)]


STRATEGIES = {
    "baseline": "Seasonal naive (8 weeks) for every series",
    "previous": "Previous method: per series, best of GBM / naive / blend on one validation window",
    "global": "One model for all series, best pooled WMAPE over the selection folds",
    "series": "Per series, best of all candidates over the selection folds",
    "cluster": "Per demand-pattern cluster, best pooled WMAPE over the selection folds",
    "cluster_role": "Per cluster and product role (menu item / bundle), best pooled WMAPE over the selection folds",
}


def compare_strategies(preds: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Scores, on the test fold, champions chosen on the selection folds at different levels.

    'previous' reproduces what the forecast did before this change: per series, the best of the GBM,
    the seasonal naive and their blend on the most recent selection window only.
    """
    sel, test = preds[preds["split"] == "selection"], preds[preds["split"] == "test"]
    last = sel[sel["origin"] == sel["origin"].max()]
    products = preds.drop_duplicates("product_key")["product_key"].to_numpy()
    choices = {
        "baseline": pd.Series("seasonal_naive_8w", index=products, name="candidate"),
        "previous": choose(last, "series", LEGACY_METHODS),
        **{level: choose(sel, level) for level in ("global", "series", "cluster", "cluster_role")},
    }
    rows = []
    for key, ch in choices.items():
        s = apply_choice(test, ch)
        row = {"strategy": key, "description": STRATEGIES[key], "wmape": wmape(s["y"], s["forecast"]),
               "bias": float(s["forecast"].sum() / s["y"].sum() - 1)}
        for role, g in s.groupby("product_role"):
            row[f"wmape_{str(role).lower().replace(' ', '_')}"] = wmape(g["y"], g["forecast"])
        row.update({"series": s["product_key"].nunique(), "rows": len(s),
                    "models_used": ", ".join(sorted(ch.dropna().unique()))})
        rows.append(row)
    return pd.DataFrame(rows), choices


def residual_bands(preds: pd.DataFrame, choice: pd.Series, q=(0.1, 0.9)) -> pd.DataFrame:
    """P10/P90 of log residuals of each product's champion over every backtest fold (for prediction bands)."""
    s = apply_choice(preds, choice)
    r = s.assign(log_resid=np.log1p(s["y"]) - np.log1p(s["forecast"]))
    out = r.groupby("product_key")["log_resid"].quantile(list(q)).unstack()
    out.columns = ["q10", "q90"]
    return out


def select_and_forecast(hist: pd.DataFrame, future: pd.DataFrame, clusters: pd.Series, holidays: list[str],
                        school: list[str], backtest_start: pd.Timestamp, last_day: pd.Timestamp, n_folds: int = 4,
                        horizon_days: int = 91, step_days: int = 30, level: str = "cluster_role", log=print) -> dict:
    """End-to-end product forecast with cluster-based model selection.

    1. Backtest every candidate on `n_folds` rolling selection windows and on the test window
       (backtest_start .. last_day).
    2. Score the selection strategies on the test window, each choosing on the selection windows only
       (an honest out-of-sample comparison, including the previous method).
    3. Choose the production champions with the same procedure moved forward: the latest `n_folds`
       windows, which end on the last day with data.
    4. Refit the champions on all history and forecast `future`, with P10-P90 bands from each
       champion's backtest residuals.
    """
    if level not in SELECTION_LEVELS:
        raise ValueError(f"level must be one of {SELECTION_LEVELS}, got {level!r}")
    folds = rolling_folds(backtest_start, last_day, n_folds, horizon_days, step_days)
    preds = backtest(hist, folds, clusters, holidays, school, log=log)
    strategies, choices = compare_strategies(preds)
    backtest_choice = choices[level]
    deploy = preds[preds["fold"].isin([f.name for f in folds][-n_folds:])]
    champions = choose(deploy, level)

    boards = []
    for evaluation, part, choice in [("selection", preds[preds["split"] == "selection"], backtest_choice),
                                     ("test", preds[preds["split"] == "test"], backtest_choice),
                                     ("production", deploy, champions)]:
        part = part.assign(group=selection_group(part, level))
        board = leaderboard(part, by=("group",))
        winners = part.drop_duplicates("product_key").assign(champion=lambda d: d["product_key"].map(choice))
        winners = winners.drop_duplicates("group").set_index("group")["champion"]
        board["is_champion"] = board["candidate"] == board["group"].map(winners)
        boards.append(board.assign(evaluation=evaluation))
    board = pd.concat(boards, ignore_index=True).rename(columns={"group": "selection_group"})

    test = preds[preds["split"] == "test"]
    selected = apply_choice(test, backtest_choice)[["date", "product_key", "candidate", "forecast", "y"]]
    by_candidate = test.pivot_table(index=["date", "product_key"], columns="candidate", values="forecast")
    backtest_rows = selected.merge(by_candidate.reset_index(), on=["date", "product_key"], how="left")

    bands = residual_bands(preds, champions)
    origin = pd.Timestamp(last_day) + pd.Timedelta(days=1)
    wide, models = predict_candidates(hist, future, origin, clusters, holidays, school, sorted(set(champions.dropna())))
    fut = future.copy()
    fut["method"] = fut["product_key"].map(champions).fillna("global_gbm")
    available = [c for c in CANDIDATES if c in wide.columns]
    fut["units_forecast"] = np.select([(fut["method"] == c).to_numpy() for c in available],
                                      [wide[c].to_numpy() for c in available], default=np.nan)
    fut["global_gbm"] = wide["global_gbm"].to_numpy()
    fut["units_forecast"] = fut["units_forecast"].fillna(fut["global_gbm"])
    b = bands.reindex(fut["product_key"])
    log_fc = np.log1p(fut["units_forecast"].to_numpy())
    fut["units_lower"] = np.clip(np.expm1(log_fc + b["q10"].fillna(-0.15).to_numpy()), 0, None)
    fut["units_upper"] = np.clip(np.expm1(log_fc + b["q90"].fillna(0.15).to_numpy()), 0, None)
    groups = preds.drop_duplicates("product_key")
    return {
        "folds": folds, "preds": preds, "strategies": strategies, "choices": choices, "leaderboard": board,
        "backtest_rows": backtest_rows, "champions": champions, "bands": bands, "future": fut, "models": models,
        "groups": pd.Series(selection_group(groups, level).to_numpy(), index=groups["product_key"].to_numpy()),
    }
