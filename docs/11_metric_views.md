# Semantic layer: Unity Catalog metric views

Most of the project's KPIs are ratios: average ticket, net sales per store-day, channel mix, discount rate, lift against a baseline, year-over-year change, WMAPE. Ratios are easy to get wrong when they are re-aggregated. An average of daily averages is not the period's average, a lift computed as a mean of ratios is dominated by small baselines, and channel mix is only meaningful on new-POS days. Before this layer, every one of those rules was re-implemented in each place that showed the number: `mv_executive_kpis`, the dashboard queries, `business_insights.sql` and the chart tool.

**Metric views** define each measure once, in Unity Catalog, as YAML: its formula, the dimensions it can be sliced by, its display name, format and synonyms. Any consumer aggregates it correctly at whatever grain the question needs: the AI/BI dashboard, Genie, the SQL editor, notebooks, or external BI tools through JDBC/ODBC.

## The seven metric views

| Metric view | Built on | Grain of the source | Fields | Measures | Answers questions like |
|---|---|---|---:|---:|---|
| `metric_store_sales` | `mv_daily_store_sales` + store segment (`ml_store_segments`) | store x day | 20 | 33 | net sales per store-day by market and month; YoY traffic; lift on Taco Tuesdays; delivery share by segment |
| `metric_ticket_mix` | `mv_tickets` + market (`mv_dim_store`) | ticket | 11 | 11 | average ticket by channel and daypart; share of discounted tickets; order duration |
| `metric_product_demand` | `mv_daily_product_demand` + demand-pattern cluster (`ml_product_segments`) | day x market x product | 10 | 9 | units and average menu price by category, cluster or market |
| `metric_product_forecast` | `ml_demand_forecast` | day x product (future) | 12 | 4 | expected units next month by category, cluster or champion model |
| `metric_market_forecast` | `ml_market_forecast` | day x market (future) | 5 | 8 | expected tickets and net sales with P10-P90 by market and week |
| `metric_forecast_accuracy` | `ml_forecast_backtest` + series attributes (`ml_forecast_metrics`) | day x series (backtest) | 9 | 9 | WMAPE, bias and value added over the naive baseline by cluster, model or product |
| `metric_data_quality` | `mv_data_quality_daily` | calendar day | 5 | 14 | missing export days, reconciliation, quarantine share and store coverage by month |

The definitions are in [`src/semantic/metric_views/`](../src/semantic/metric_views). Business rules that used to live in individual queries are now part of the measures:

* **Productivity per store-day** (`net_sales_per_store_day = net_sales / store_days`), so store openings, closures and missing export days do not distort trends.
* **Channel mix on new-POS days only** (`... FILTER (WHERE pos_system = 'New')`), because the legacy POS did not record delivery.
* **Lift as a ratio of sums** over the store-days that have a baseline, the method that keeps tiny baselines from dominating ([06](06_analysis_and_business_value.md)).
* **Year-over-year as window measures** (`window: order month, range current, offset -12 month`), the same comparison `mv_executive_kpis` makes with a self-join.
* **WMAPE as sum of absolute errors over sum of actuals**, which stays correct at any grain (by cluster, model, product or month), unlike an average of per-series errors.
* **Segments as dimensions:** store segments and product demand-pattern clusters come in through joins to the ML tables, so any KPI can be split by them.

Every field and measure carries a `display_name`, a `format` (currency, percentage, number) and, where useful, `synonyms` ("revenue", "traffic", "WAPE"...). Dashboards and Genie use that metadata. The views use YAML spec 1.1.

## How they are deployed

```mermaid
flowchart LR
    Y["src/semantic/metric_views/*.yaml<br/>(source placeholders)"] --> P["publish_metric_views.py"]
    P -->|"CREATE OR REPLACE VIEW ... WITH METRICS"| W[("SQL warehouse")]
    W --> MV["workspace.&lt;schema&gt;.metric_*"]
    P -->|"smoke queries: every measure, every field"| W
    MV --> D["AI/BI dashboard"]
    MV --> G["Genie"]
    MV --> S["SQL editor / notebooks / BI tools"]
```

* **As code.** Each YAML file is one metric view, and the file name is the view name. Sources are written as `${catalog}.${schema}.<table>` and resolved per bundle target, so the same definitions serve `dev_<user>_taco_bueno` and `taco_bueno`.
* **Published by the daily job.** The last task, `publish_metric_views`, runs [`publish_metric_views.py`](../src/semantic/publish_metric_views.py) on serverless. The script sends the statements to the SQL warehouse because the warehouse always has the newest SQL engine, which YAML 1.1 features such as window offsets need. It runs with `run_if: ALL_DONE`: the views are definitions only, so they are kept in sync with the repository even on a day when the ML tasks are skipped. A view whose source table does not exist yet (ML tables before the first ML run) is skipped with a warning.
* **Smoke-tested on every publish.** After each `CREATE`, the script computes every measure, groups by every field, and evaluates the window measures by their order field. A broken definition fails the task, not a dashboard tile.
* **Unit-tested in CI.** [`tests/test_metric_views.py`](../tests/test_metric_views.py) checks every YAML file: naming, spec version, placeholders, unique names, display names, and that every `MEASURE()` reference and window order resolves.
* **Reconciled against the tables.** [`tests/validation/validate_metric_views.sql`](../tests/validation/validate_metric_views.sql) recomputes each KPI with plain SQL on the gold and ML tables. Every row must say `MATCH` (results below).

Publish from a laptop after editing a definition (uses the CLI profile and looks up the warehouse by name):

```bash
pip install -e ".[databricks]"
python src/semantic/publish_metric_views.py --catalog workspace --schema dev_<user>_taco_bueno
python src/semantic/publish_metric_views.py --catalog workspace --schema taco_bueno --views metric_store_sales --dry-run
```

Metric views are created by a job task and not by the Lakeflow pipeline. The pipeline owns streaming tables and materialized views, while metric views are Unity Catalog view objects. Keeping them out of the pipeline also means a change to a definition never triggers a pipeline update. They are not materialized either: their sources are small gold tables, and the largest one, `mv_tickets` with 13.8M rows, answers in seconds on the serverless warehouse. If dashboard latency ever matters, the YAML spec supports a `materialization` block.

## How to query them

Every measure goes through `MEASURE()`. Fields are grouped and filtered like normal columns, and `SELECT *` is not supported:

```sql
-- Productivity and delivery mix by market (the channel rule is inside the measure)
SELECT market, MEASURE(net_sales_per_store_day), MEASURE(avg_ticket), MEASURE(delivery_share)
FROM metric_store_sales
WHERE pos_system = 'New'
GROUP BY market;

-- Year over year by month (window measures: group by month)
SELECT month, MEASURE(net_sales_per_store_day_yoy), MEASURE(tickets_per_store_day_yoy), MEASURE(avg_ticket_yoy)
FROM metric_store_sales
GROUP BY month ORDER BY month;

-- Average ticket by channel and daypart
SELECT channel, daypart, MEASURE(tickets), MEASURE(avg_ticket)
FROM metric_ticket_mix
WHERE pos_system = 'New'
GROUP BY ALL;

-- Forecast error by demand-pattern cluster and model
SELECT demand_cluster, model, MEASURE(wmape), MEASURE(baseline_wmape), MEASURE(forecast_value_added)
FROM metric_forecast_accuracy
WHERE forecast_type = 'Products and combos (units)'
GROUP BY ALL;

-- Lift of game days for each store segment, weekends only
SELECT store_segment, sports_context, MEASURE(net_sales_lift_vs_baseline)
FROM metric_store_sales
WHERE day_type = 'Weekend' AND holiday = 'No holiday'
GROUP BY ALL;
```

Rules worth knowing:

* YoY measures (`*_yoy`, `*_ly`) are window measures computed along `month`. Group by `month` to read them, and **do not filter dates in the `WHERE` clause of that query**. Filters apply before the window is computed, so `WHERE year = 2026` removes 2025 and every YoY value comes back empty. Compute all the months, then filter in an outer query:

  ```sql
  SELECT * FROM (
    SELECT month, MEASURE(tickets_per_store_day_yoy) AS tickets_yoy, MEASURE(days) AS days, MEASURE(days_ly) AS days_ly
    FROM metric_store_sales
    GROUP BY month
  )
  WHERE month >= '2026-01-01'
  ORDER BY month;
  ```

  A month is comparable when it and the same month a year earlier both have 25 or more days of data (`days`, `days_ly`). January 2026 is not comparable: there are only 6 days of January 2025.
* `metric_forecast_accuracy` mixes units, tickets per store and dollars per store, which do not add up across types. Always group or filter by `forecast_type`.
* P10/P90 bands summed over products or markets are a conservative envelope, not the P10/P90 of the total.

## Where they are used

* **AI/BI dashboard.** The KPI datasets (totals, monthly KPIs, YoY, channel mix, markets, weekday, daypart, holidays, forecast totals, backtest accuracy, segments by market, top products, quality totals) query the metric views. Analyses that are not plain KPIs keep reading their tables: event impact against the no-game control, segment profiles, strong dates, and the quality-gate history. See [`tools/dashboard/build_dashboard.py`](../tools/dashboard/build_dashboard.py).
* **Genie.** A Genie agent on the seven views answers questions in plain language with the same formulas as the dashboard; setup and test questions are in the next section.
* **SQL and notebooks.** The [`business_insights.sql`](../src/analysis/business_insights.sql) forecast-accuracy query now reads `metric_forecast_accuracy`.

## Using them in Genie

1. Open *Genie Agents > New*. Choose **Connect sources manually** instead of describing the agent, so that it uses exactly these views and not the tables underneath them. Select:
   * catalog `workspace`;
   * schema `dev_<user>_taco_bueno` (`taco_bueno` in prod);
   * the seven `metric_*` views;
   * the SQL warehouse.
2. Paste these rules into the agent's instructions. Add a line such as `Answer in Spanish.` to set the answer language:

   ```
   - For year-over-year measures (names ending in _yoy or _ly), always GROUP BY month over all months first, and filter the months you want in an outer query. Never filter dates in the WHERE clause of that query, because the prior year would disappear.
   - Net sales means sales after discounts and before tax.
   - Channel shares (drive-thru, in-store, delivery) already use only new-POS days.
   - In metric_forecast_accuracy always group or filter by forecast_type.
   ```

3. Ask questions. Under each answer, *Show code* should show SQL that reads a `metric_*` view through `MEASURE()`. Expected answers in the dev schema after the December 2026 runs:

| Question | Expected answer |
|---|---|
| What are total net sales, tickets and average ticket? | $181,707,415 · 13,788,668 tickets · $13.18 |
| Which market has the highest net sales per store-day? | Tulsa, $3,802 ($3,749 on new-POS days only); Dallas-Fort Worth is last, $2,509 ($2,469) |
| Average ticket by channel on the new POS | Delivery & digital $22.79 · In-store $13.12 · Drive-thru $12.54 |
| Year-over-year change in tickets per store-day by month in 2026 | Mar -4.5% · Apr -5.0% · May -6.3% · Jun -6.0% · Jul -8.7% · Aug -6.1% · Sep -8.7% |
| Expected net sales for December 2026 | $10.61M (P10-P90 $10.26M-$11.38M) |
| Forecast WMAPE by forecast type vs the seasonal naive | products 7.5% vs 8.1% · tickets per store 4.3% vs 5.0% · net sales per store 4.3% vs 4.5% |
| Which store segment has the highest delivery share? | Mid-volume · delivery-heavy, low drive-thru: 19.0% |

When an answer differs, its SQL usually shows why. An empty year-over-year result means the dates were filtered in the `WHERE` clause. A market figure that does not match depends on whether the query kept only `pos_system = 'New'`.

## Validation

`validate_metric_views.sql` in the dev schema after the verified run:

| Section | Checks | Result |
|---|---:|---|
| 1. Store sales totals (net, gross, discounts, tickets, store-days, average ticket, per store-day, discount rate) | 8 | MATCH |
| 2. Monthly KPIs and YoY against `mv_executive_kpis` (21 months x 6 KPIs) | 126 | MATCH |
| 3. Markets on the new POS (net sales per store-day, delivery share) | 12 | MATCH |
| 4. Ticket mix by channel on the new POS | 6 | MATCH |
| 5. Product demand by category (priced units, sales) | 38 | MATCH |
| 6. Data quality (missing days, reconciliation rate, quarantined rows) | 3 | MATCH |
| 7. Forecasts (backtest WMAPE and baseline by forecast type, next-horizon totals) | 9 | MATCH |

Headline values come out identical through the metric views: $181,707,415.06 of net sales, 13,788,668 tickets, a $13.18 average ticket and $2,845 per store-day.
