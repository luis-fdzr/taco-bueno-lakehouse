"""Features known in advance for every forecast day: calendar, sports exposure and lagged levels.

Moved out of the demand-forecast notebook so the product and market models, the model-selection
backtests and the unit tests all build features the same way.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.preprocessing import FunctionTransformer

ORIGIN = pd.Timestamp("2025-01-01")          # day 0 of the trend feature
LAG_DAYS = 98                                 # >= the 95-day horizon: lagged levels exist in training, backtest and future

CAL_FEATURES = ["day_of_week", "month", "week_of_year", "day_of_month", "is_weekend", "holiday", "school_period",
                "is_payday_window", "is_taco_tuesday", "trend_days"]
SPORT_COLS = ["nfl", "ncaaf", "nba", "baseball", "nhl", "mls", "local_venue", "postseason"]
SPORT_FEATURES = [f"share_{c}" for c in SPORT_COLS] + ["marquee"]

# Product & combo model: price and assortment are commercial decisions known in advance, so the forecast
# is conditional on them (backtests use the actual price list, the future the current one).
PRODUCT_FEATURES = (["product", "log_price", "price_index", "stores_selling", "level", "level_lag", "dow_level_lag",
                     "stores_reporting", "new_pos_share"] + CAL_FEATURES + SPORT_FEATURES)


def sports_shares(df: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    """Share of the stores with a known location exposed to each kind of game, per `keys` (e.g. date, market)."""
    g = df.groupby(keys)[SPORT_COLS + ["stores_with_location"]].sum()
    out = g[SPORT_COLS].div(g["stores_with_location"], axis=0).add_prefix("share_")
    out["marquee"] = df.groupby(keys)["marquee"].max()
    return out.reset_index()


def add_calendar(df: pd.DataFrame, cal: pd.DataFrame, date_col: str = "date") -> pd.DataFrame:
    """Joins the calendar dimension (mv_dim_calendar) and derives the model's calendar features."""
    out = df.merge(cal, left_on=date_col, right_on="calendar_date", how="left").drop(columns="calendar_date")
    out["holiday"] = out["holiday_name"].fillna("None").astype(str)
    out["school_period"] = out["school_period"].fillna("Unknown").astype(str)
    out["trend_days"] = (out[date_col] - ORIGIN).dt.days
    for c in ["is_weekend", "is_payday_window", "is_taco_tuesday"]:
        out[c] = out[c].astype(int)
    return out.drop(columns="holiday_name")


def categorizer(levels: dict) -> FunctionTransformer:
    """Text columns -> pandas categoricals with fixed levels, inside the model pipeline.

    Keeping this step in the pipeline lets the logged model take plain strings,
    which MLflow can describe in a signature (required by Unity Catalog).
    """
    def to_categories(X):
        X = X.copy()
        for col, cats in levels.items():
            X[col] = pd.Categorical(X[col].astype(str), categories=cats)
        return X
    return FunctionTransformer(to_categories, validate=False)


def hgb(**kw) -> HistGradientBoostingRegressor:
    """Gradient boosting with a fixed iteration budget.

    Early stopping is off on purpose: scikit-learn's default ("auto") turns it on above 10,000 rows and holds
    out a random 10% of the rows, so the fitted model, and any choice made from its backtest error, changed
    with the holdout drawn. A fixed budget makes every run reproducible.
    """
    kw.setdefault("early_stopping", False)
    return HistGradientBoostingRegressor(learning_rate=0.05, max_leaf_nodes=31, l2_regularization=1.0,
                                         categorical_features="from_dtype", random_state=42, **kw)


def lag_levels(df: pd.DataFrame, until: pd.Timestamp, lag_days: int = LAG_DAYS) -> pd.DataFrame:
    """Recent level of each product, observed `lag_days` before the target date.

    level_lag:     mean log units over 28 days ending `lag_days` before the date
    dow_level_lag: mean log units of the same weekday over 8 weeks ending `lag_days` before the date
    Missing export days stay missing (they are not zeros).
    """
    out = []
    days = pd.date_range(df.date.min(), until, freq="D")
    for key, g in df.groupby("product_key"):
        s = np.log1p(g.set_index("date")["y"]).reindex(days)
        lvl = s.rolling("28D", min_periods=7).mean().shift(lag_days)
        frame = pd.DataFrame({"date": days, "product_key": key, "level_lag": lvl.values})
        dow = pd.Series(s.values, index=days)
        frame["dow_level_lag"] = (dow.groupby(dow.index.day_of_week)
                                  .transform(lambda x: x.rolling(8, min_periods=3).mean().shift(lag_days // 7)).values)
        out.append(frame)
    return pd.concat(out, ignore_index=True)


def product_frame(base: pd.DataFrame, cal: pd.DataFrame, day_ctx: pd.DataFrame, sports_chain: pd.DataFrame) -> pd.DataFrame:
    """Product-day rows (date, product_key, y, avg_price, stores_selling) -> model features."""
    df = base.merge(day_ctx, on="date", how="left")
    df = df.merge(sports_chain.rename(columns={"event_date": "date"}), on="date", how="left")
    df[SPORT_FEATURES] = df[SPORT_FEATURES].fillna(0.0)
    df = add_calendar(df, cal)
    df["product"] = df["product_key"].astype(str)
    df["log_price"] = np.log(df["avg_price"].clip(lower=0.01))
    return df
