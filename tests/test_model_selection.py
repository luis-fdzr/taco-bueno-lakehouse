"""Unit tests for the cluster-based model selection (synthetic data, no Spark, no network)."""

import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("sklearn")
pytest.importorskip("statsmodels")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from forecasting import features as fe  # noqa: E402
from forecasting import model_selection as ms  # noqa: E402

DOW_PROFILE = np.array([1.0, 1.1, 1.2, 1.2, 0.9, 0.8, 0.8])   # Monday..Sunday


def calendar(start="2025-01-01", end="2026-06-30") -> pd.DataFrame:
    days = pd.date_range(start, end, freq="D")
    return pd.DataFrame({
        "calendar_date": days, "day_of_week": days.day_of_week.map(lambda d: (d + 1) % 7 + 1),
        "month": days.month, "week_of_year": days.isocalendar().week.to_numpy(), "day_of_month": days.day,
        "is_weekend": days.day_of_week >= 5, "holiday_name": None, "school_period": "School in session",
        "is_payday_window": days.day.isin([1, 2, 3, 15, 16, 17]), "is_taco_tuesday": days.day_of_week == 1,
    })


def synthetic_history(products: dict, start="2025-01-01", end="2026-06-30", seed=7) -> pd.DataFrame:
    """products: key -> (level, role). Weekly pattern + mild noise; a few missing days like the real exports."""
    rng = np.random.default_rng(seed)
    days = pd.date_range(start, end, freq="D")
    rows = []
    for key, (level, role) in products.items():
        y = level * DOW_PROFILE[days.day_of_week] * rng.normal(1, 0.03, len(days))
        rows.append(pd.DataFrame({"date": days, "product_key": key, "product_role": role, "y": y.round(),
                                  "avg_price": 3.0, "stores_selling": 100.0}))
    df = pd.concat(rows, ignore_index=True)
    return df[~df["date"].isin(pd.to_datetime(["2025-07-07", "2025-07-08", "2025-12-25"]))]


def model_frame(products: dict, end="2026-06-30") -> pd.DataFrame:
    cal = calendar(end="2026-12-31")
    base = synthetic_history(products, end=end)
    day_ctx = pd.DataFrame({"date": pd.date_range("2025-01-01", "2026-12-31"), "stores_reporting": 100,
                            "new_pos_share": 1.0})
    sports = pd.DataFrame({"event_date": pd.to_datetime([]), **{f: [] for f in fe.SPORT_FEATURES}})
    hist = fe.product_frame(base, cal, day_ctx, sports)
    lags = fe.lag_levels(hist, pd.Timestamp(end) + pd.Timedelta(days=95))
    return hist.merge(lags, on=["date", "product_key"], how="left")


def test_wmape_is_volume_weighted():
    assert ms.wmape([100, 0], [90, 10]) == pytest.approx(0.2)
    assert ms.wmape([10, 1000], [0, 1000]) == pytest.approx(10 / 1010)
    assert ms.wmape([0, 0], [0, 0]) == 0.0


def test_rolling_folds_never_overlap_the_test_window():
    folds = ms.rolling_folds(pd.Timestamp("2026-07-01"), pd.Timestamp("2026-09-27"), n_folds=4, horizon_days=91)
    selection = [f for f in folds if f.split == "selection"]
    assert len(selection) == 4 and folds[-1].split == "test"
    assert [f.origin for f in selection] == sorted(f.origin for f in selection)
    assert all(f.end < pd.Timestamp("2026-07-01") for f in selection)
    assert all((f.end - f.origin).days + 1 <= 91 for f in selection)
    assert selection[-1].end == pd.Timestamp("2026-06-30")
    assert (folds[-1].origin, folds[-1].end) == (pd.Timestamp("2026-07-01"), pd.Timestamp("2026-09-27"))


def test_seasonal_naive_is_the_same_weekday_average():
    hist = synthetic_history({"a": (100, "Menu item")}).assign(
        day_of_week=lambda d: d["date"].dt.day_of_week)
    origin = pd.Timestamp("2026-06-01")
    target = pd.DataFrame({"product_key": ["a"] * 7, "date": pd.date_range(origin, periods=7)})
    target["day_of_week"] = target["date"].dt.day_of_week
    pred = ms.seasonal_naive(hist, target, origin, weeks=8)
    win = hist[(hist["date"] < origin) & (hist["date"] >= origin - pd.Timedelta(weeks=8))]
    expected = win.groupby("day_of_week")["y"].mean().reindex(target["day_of_week"]).to_numpy()
    assert np.allclose(pred, expected)


def test_holt_winters_follows_a_weekly_pattern():
    hist = synthetic_history({"a": (200, "Menu item")})
    origin = pd.Timestamp("2026-06-01")
    target = pd.DataFrame({"product_key": "a", "date": pd.date_range(origin, "2026-06-30")})
    actual = 200 * DOW_PROFILE[target["date"].dt.day_of_week]
    assert ms.wmape(actual, ms.holt_winters(hist, target, origin)) < 0.06


def leaderboard_preds() -> pd.DataFrame:
    """Two clusters with known champions: 'x' is best in cluster A, 'y' in cluster B."""
    rows = []
    for split in ["selection", "test"]:
        for product, cluster, role in [("p1", "A", "Menu item"), ("p2", "A", "Bundle"), ("p3", "B", "Menu item")]:
            for day in range(10):
                err = {"x": 1 if cluster == "A" else 30, "y": 20 if cluster == "A" else 2, "z": 10}
                for cand, e in err.items():
                    rows.append({"fold": split, "split": split, "origin": pd.Timestamp("2026-01-01"),
                                 "date": pd.Timestamp("2026-01-01") + pd.Timedelta(days=day), "product_key": product,
                                 "product_role": role, "cluster": cluster, "y": 100.0, "candidate": cand,
                                 "forecast": 100.0 + e})
    return pd.DataFrame(rows)


def test_choose_picks_the_lowest_pooled_wmape_per_group():
    preds = leaderboard_preds()
    by_cluster = ms.choose(preds, "cluster")
    assert by_cluster.to_dict() == {"p1": "x", "p2": "x", "p3": "y"}
    assert set(ms.choose(preds, "global")) == {"z"}            # x and y each fail badly in one cluster
    assert ms.choose(preds, "series").to_dict() == {"p1": "x", "p2": "x", "p3": "y"}
    assert ms.choose(preds, "cluster_role").to_dict() == {"p1": "x", "p2": "x", "p3": "y"}
    lb = ms.leaderboard(preds, by=("cluster",))
    assert lb[(lb["cluster"] == "A") & (lb["rank"] == 1)]["wmape"].iloc[0] == pytest.approx(0.01)


def test_selection_group_labels():
    df = pd.DataFrame({"product_key": ["p"], "cluster": ["Steady"], "product_role": ["Bundle"]})
    assert ms.selection_group(df, "cluster_role").iloc[0] == "Steady · Bundle"
    assert ms.selection_group(df, "global").iloc[0] == "All series"
    with pytest.raises(ValueError):
        ms.selection_group(df, "nope")


def test_compare_strategies_scores_every_strategy_on_the_test_fold():
    table, choices = ms.compare_strategies(leaderboard_preds().replace({"candidate": {"z": "seasonal_naive_8w"}}))
    assert set(table["strategy"]) == set(ms.STRATEGIES)
    cluster = table.set_index("strategy").loc["cluster"]
    assert cluster["wmape"] == pytest.approx((10 * 1 + 10 * 1 + 10 * 2) / 3000)
    assert cluster["wmape"] < table.set_index("strategy").loc["baseline"]["wmape"]


def test_gbm_does_not_depend_on_the_row_order_of_its_input():
    """Spark returns rows in any order; the fitted model must not (early stopping holds out rows by position)."""
    products = {f"item_{i}": (50 + 30 * i, "Menu item") for i in range(24)}       # > 10,000 rows: early stopping on
    hist = model_frame(products)
    train, target = hist[hist["date"] < "2026-06-01"], hist[hist["date"] >= "2026-06-01"]
    assert len(train) > 10_000
    shuffled = train.sample(frac=1.0, random_state=1)
    a, _, _ = ms.gbm_forecast(train, target, [], ["School in session"])
    b, _, _ = ms.gbm_forecast(shuffled, target, [], ["School in session"])
    assert np.allclose(a, b)


def test_backtest_end_to_end_on_synthetic_series():
    products = {"steady_item": (300, "Menu item"), "steady_combo": (80, "Bundle"), "small_item": (40, "Menu item")}
    hist = model_frame(products)
    clusters = pd.Series({"steady_item": "Steady", "steady_combo": "Steady"})       # small_item is unclustered
    folds = ms.rolling_folds(pd.Timestamp("2026-06-01"), pd.Timestamp("2026-06-30"), n_folds=2, horizon_days=28,
                             step_days=28)
    preds = ms.backtest(hist, folds, clusters, holidays=[], school=["School in session"], log=lambda *_: None)
    assert set(preds["candidate"]) == set(ms.CANDIDATES)
    assert preds["forecast"].notna().all() and (preds["forecast"] >= 0).all()
    assert set(preds["cluster"]) == {"Steady", ms.UNCLUSTERED}
    table, _ = ms.compare_strategies(preds)
    assert table["wmape"].between(0, 0.25).all()
    bands = ms.residual_bands(preds, ms.choose(preds, "cluster_role"))
    assert set(bands.index) == set(products) and (bands["q10"] <= bands["q90"]).all()
