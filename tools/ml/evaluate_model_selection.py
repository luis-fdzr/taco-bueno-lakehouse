"""Walk-forward check of the cluster-based model selection on several test windows.

Reads the same inputs as src/ml/02_demand_forecast.py from a SQL warehouse (CLI profile, like
tools/analysis/make_charts.py). For each test window it backtests every candidate on the rolling selection
folds before the window, chooses the champions at every selection level, and scores them on the window,
so the comparison with the previous method is out of sample each time.

    pip install -e ".[ml,databricks]"
    python tools/ml/evaluate_model_selection.py --schema dev_<user>_taco_bueno \
        --windows 2026-04-01:2026-06-30 2026-07-01:2026-09-27
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from forecasting import features as fe  # noqa: E402
from forecasting import model_selection as ms  # noqa: E402


class Warehouse:
    def __init__(self, profile: str, catalog: str, schema: str, warehouse_name: str):
        from databricks.sdk import WorkspaceClient

        self.w = WorkspaceClient(profile=profile)
        self.id = next(wh.id for wh in self.w.warehouses.list() if wh.name == warehouse_name)
        self.catalog, self.schema = catalog, schema

    def df(self, sql: str) -> pd.DataFrame:
        from databricks.sdk.service.sql import Disposition, Format, StatementState

        api = self.w.statement_execution
        r = api.execute_statement(warehouse_id=self.id, statement=sql, catalog=self.catalog, schema=self.schema,
                                  wait_timeout="50s", disposition=Disposition.INLINE, format=Format.JSON_ARRAY)
        while r.status.state in (StatementState.PENDING, StatementState.RUNNING):
            time.sleep(2)
            r = api.get_statement(r.statement_id)
        if r.status.state != StatementState.SUCCEEDED:
            raise RuntimeError(r.status.error.message if r.status.error else r.status.state)
        cols = r.manifest.schema.columns
        rows = list(r.result.data_array or [])
        chunk = r.result.next_chunk_index
        while chunk:
            nxt = api.get_statement_result_chunk_n(r.statement_id, chunk)
            rows += nxt.data_array or []
            chunk = nxt.next_chunk_index
        df = pd.DataFrame(rows, columns=[c.name for c in cols])
        for c in cols:
            kind = c.type_name.value if hasattr(c.type_name, "value") else str(c.type_name)
            if kind in ("DOUBLE", "FLOAT", "DECIMAL", "LONG", "INT", "SHORT", "BYTE"):
                df[c.name] = pd.to_numeric(df[c.name])
            elif kind in ("DATE", "TIMESTAMP"):
                df[c.name] = pd.to_datetime(df[c.name]).dt.tz_localize(None)
            elif kind == "BOOLEAN":
                df[c.name] = df[c.name].astype(str).str.lower().eq("true")
        return df


def load_inputs(sql: Warehouse, top_items: int = 25, min_bundle_units: float = 15000):
    cal = sql.df("""SELECT calendar_date, day_of_week, month, week_of_year, day_of_month, is_weekend, holiday_name,
                           school_period, is_payday_window, is_taco_tuesday FROM mv_dim_calendar""")
    sports = sql.df("""
      WITH stores AS (SELECT market, count(*) AS n FROM mv_dim_store WHERE has_sales AND latitude IS NOT NULL GROUP BY market),
      x AS (
        SELECT event_date, market,
          count(DISTINCT CASE WHEN involves_regional_team AND league = 'NFL' THEN store_id END) AS nfl,
          count(DISTINCT CASE WHEN involves_regional_team AND league = 'NCAAF' THEN store_id END) AS ncaaf,
          count(DISTINCT CASE WHEN involves_regional_team AND league = 'NBA' THEN store_id END) AS nba,
          count(DISTINCT CASE WHEN involves_regional_team AND league IN ('MLB', 'MiLB') THEN store_id END) AS baseball,
          count(DISTINCT CASE WHEN involves_regional_team AND league = 'NHL' THEN store_id END) AS nhl,
          count(DISTINCT CASE WHEN involves_regional_team AND league = 'MLS' THEN store_id END) AS mls,
          count(DISTINCT CASE WHEN is_local_venue THEN store_id END) AS local_venue,
          count(DISTINCT CASE WHEN involves_regional_team AND season_type = 'postseason' THEN store_id END) AS postseason,
          max(CASE WHEN is_national_marquee THEN 1 ELSE 0 END) AS marquee
        FROM mv_store_event_exposure GROUP BY event_date, market)
      SELECT x.*, s.n AS stores_with_location FROM x JOIN stores s USING (market)""")
    complete = set(sql.df("SELECT business_date FROM mv_data_quality_daily WHERE day_status = 'Complete'")["business_date"])
    prod = sql.df("""
      SELECT business_date AS date, product_key, any_value(product_role) AS product_role, sum(priced_units) AS y,
             sum(avg_menu_price * priced_units) / nullif(sum(priced_units), 0) AS avg_price, sum(stores_selling) AS stores_selling
      FROM mv_daily_product_demand WHERE product_role IN ('Menu item', 'Bundle') GROUP BY business_date, product_key""")
    day_ctx = sql.df("""SELECT business_date AS date, count(*) AS stores_reporting,
                               avg(CASE WHEN pos_system = 'New' THEN 1.0 ELSE 0 END) AS new_pos_share
                        FROM mv_daily_store_sales GROUP BY business_date""")
    clusters = sql.df("SELECT product_key, segment_name FROM ml_product_segments").set_index("product_key")["segment_name"]

    prod = prod[prod["date"].isin(complete)]
    last_day = max(complete)
    recent = prod[prod["date"] > last_day - pd.Timedelta(days=180)]
    active = prod[prod["date"] > last_day - pd.Timedelta(days=14)]["product_key"].unique()
    vol = recent[recent["product_key"].isin(active)].groupby(["product_key", "product_role"])["y"].sum().reset_index()
    series = set(vol[vol["product_role"] == "Menu item"].nlargest(top_items, "y")["product_key"]) | set(
        vol[(vol["product_role"] == "Bundle") & (vol["y"] >= min_bundle_units)]["product_key"])
    hist = fe.product_frame(prod[prod["product_key"].isin(series)], cal, day_ctx, fe.sports_shares(sports, ["event_date"]))
    hist = hist.merge(fe.lag_levels(hist, last_day + pd.Timedelta(days=95)), on=["date", "product_key"], how="left")
    holidays = sorted(cal["holiday_name"].dropna().unique())
    school = sorted(cal["school_period"].dropna().unique())
    return hist, clusters, holidays, school


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--schema", required=True)
    ap.add_argument("--catalog", default="workspace")
    ap.add_argument("--profile", default="DEFAULT")
    ap.add_argument("--warehouse-name", default="Serverless Starter Warehouse")
    ap.add_argument("--windows", nargs="+", default=["2026-04-01:2026-06-30", "2026-07-01:2026-09-27"],
                    help="Test windows start:end (inclusive).")
    ap.add_argument("--n-folds", type=int, default=4)
    args = ap.parse_args()

    hist, clusters, holidays, school = load_inputs(Warehouse(args.profile, args.catalog, args.schema, args.warehouse_name))
    print(f"{hist['product_key'].nunique()} series, {len(hist):,} product-days")
    tables = []
    for window in args.windows:
        start, end = (pd.Timestamp(x) for x in window.split(":"))
        folds = ms.rolling_folds(start, end, n_folds=args.n_folds)
        preds = ms.backtest(hist[hist["date"] <= end], folds, clusters, holidays, school, log=lambda *_: None)
        table, _ = ms.compare_strategies(preds)
        tables.append(table.assign(test_window=f"{start.date()}..{end.date()}"))
    out = pd.concat(tables, ignore_index=True)
    cols = ["test_window", "strategy", "wmape", "wmape_menu_item", "wmape_bundle", "bias", "models_used"]
    pd.set_option("display.width", 200, "display.max_colwidth", 90)
    print(out[cols].round(4).to_string(index=False))
    print("\nMean WMAPE over the windows:")
    print(out.groupby("strategy")["wmape"].mean().sort_values().round(4).to_string())


if __name__ == "__main__":
    main()
