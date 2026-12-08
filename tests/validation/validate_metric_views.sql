-- =============================================================================
-- Metric views vs the tables they describe
--
-- Every KPI of the semantic layer (src/semantic/metric_views) is recomputed with
-- plain SQL on the gold and ML tables, the way the dashboard and the docs computed
-- it before the metric views existed. Every row must say MATCH: the metric views
-- change where a KPI is defined, never its value.
--
-- Run in the Databricks SQL editor after the daily job (the publish_metric_views
-- task creates the views). Point it at the target schema first
-- (dev: dev_<user>_taco_bueno, prod: taco_bueno).
-- =============================================================================
USE CATALOG workspace;
USE SCHEMA taco_bueno;

WITH
-- 1. Store sales: totals ------------------------------------------------------
mv_totals AS (
  SELECT MEASURE(net_sales) AS net_sales, MEASURE(gross_sales) AS gross_sales, MEASURE(discounts) AS discounts,
         MEASURE(tickets) AS tickets, MEASURE(store_days) AS store_days, MEASURE(avg_ticket) AS avg_ticket,
         MEASURE(net_sales_per_store_day) AS net_sales_per_store_day, MEASURE(discount_rate) AS discount_rate
  FROM metric_store_sales
),
direct_totals AS (
  SELECT sum(net_sales) AS net_sales, sum(gross_sales) AS gross_sales, sum(discounts) AS discounts,
         sum(tickets) AS tickets, count(*) AS store_days, sum(net_sales) / sum(tickets) AS avg_ticket,
         sum(net_sales) / count(*) AS net_sales_per_store_day, sum(discounts) / sum(gross_sales) AS discount_rate
  FROM mv_daily_store_sales
),
totals AS (
  SELECT '1. Store sales' AS section, s.metric, 'Total' AS dimension, s.mv_value, s.direct_value
  FROM mv_totals m CROSS JOIN direct_totals d
  LATERAL VIEW stack(8,
    'net_sales', m.net_sales, d.net_sales, 'gross_sales', m.gross_sales, d.gross_sales,
    'discounts', m.discounts, d.discounts, 'tickets', CAST(m.tickets AS DOUBLE), CAST(d.tickets AS DOUBLE),
    'store_days', CAST(m.store_days AS DOUBLE), CAST(d.store_days AS DOUBLE), 'avg_ticket', m.avg_ticket, d.avg_ticket,
    'net_sales_per_store_day', m.net_sales_per_store_day, d.net_sales_per_store_day,
    'discount_rate', m.discount_rate, d.discount_rate) s AS metric, mv_value, direct_value
),
-- 2. Monthly KPIs and year over year, against mv_executive_kpis ---------------
mv_monthly AS (
  SELECT month, MEASURE(net_sales_per_store_day) AS nspsd, MEASURE(tickets_per_store_day) AS tpsd,
         MEASURE(avg_ticket) AS avg_ticket, MEASURE(net_sales_per_store_day_yoy) AS nspsd_yoy,
         MEASURE(tickets_per_store_day_yoy) AS tpsd_yoy, MEASURE(avg_ticket_yoy) AS avg_ticket_yoy
  FROM metric_store_sales GROUP BY month
),
monthly AS (
  SELECT '2. Monthly KPIs' AS section, s.metric, date_format(k.month, 'yyyy-MM') AS dimension, s.mv_value, s.direct_value
  FROM mv_executive_kpis k JOIN mv_monthly m ON m.month = k.month
  LATERAL VIEW stack(6,
    'net_sales_per_store_day', m.nspsd, k.net_sales_per_store_day,
    'tickets_per_store_day', m.tpsd, k.tickets_per_store_day,
    'avg_ticket', m.avg_ticket, k.avg_ticket,
    'net_sales_per_store_day_yoy', m.nspsd_yoy, k.net_sales_per_store_day_yoy,
    'tickets_per_store_day_yoy', m.tpsd_yoy, k.tickets_per_store_day_yoy,
    'avg_ticket_yoy', m.avg_ticket_yoy, k.avg_ticket_yoy) s AS metric, mv_value, direct_value
),
-- 3. Markets and channel mix (new POS), as on the dashboard -------------------
mv_markets AS (
  SELECT market, MEASURE(net_sales_per_store_day) AS nspsd, MEASURE(delivery_share) AS delivery_share
  FROM metric_store_sales WHERE pos_system = 'New' GROUP BY market
),
markets AS (
  SELECT '3. Markets (new POS)' AS section, s.metric, d.market AS dimension, s.mv_value, s.direct_value
  FROM (SELECT market, avg(net_sales) AS nspsd, sum(net_sales_delivery) / sum(net_sales) AS delivery_share
        FROM mv_daily_store_sales WHERE pos_system = 'New' GROUP BY market) d
  JOIN mv_markets m USING (market)
  LATERAL VIEW stack(2, 'net_sales_per_store_day', m.nspsd, d.nspsd,
                        'delivery_share', m.delivery_share, d.delivery_share) s AS metric, mv_value, direct_value
),
-- 4. Ticket mix by channel (new POS) -------------------------------------------
mv_channels AS (
  SELECT channel, MEASURE(tickets) AS tickets, MEASURE(avg_ticket) AS avg_ticket
  FROM metric_ticket_mix WHERE pos_system = 'New' GROUP BY channel
),
channels AS (
  SELECT '4. Ticket mix (new POS)' AS section, s.metric, d.channel_group AS dimension, s.mv_value, s.direct_value
  FROM (SELECT channel_group, count(*) AS tickets, sum(net_sales) / count(*) AS avg_ticket
        FROM mv_tickets WHERE pos_system = 'New' GROUP BY channel_group) d
  JOIN mv_channels m ON m.channel = d.channel_group
  LATERAL VIEW stack(2, 'tickets', CAST(m.tickets AS DOUBLE), CAST(d.tickets AS DOUBLE),
                        'avg_ticket', m.avg_ticket, d.avg_ticket) s AS metric, mv_value, direct_value
),
-- 5. Product demand by category -----------------------------------------------
mv_categories AS (
  SELECT category, MEASURE(priced_units) AS priced_units, MEASURE(sales_amount) AS sales_amount
  FROM metric_product_demand GROUP BY category
),
categories AS (
  SELECT '5. Product demand' AS section, s.metric, d.category AS dimension, s.mv_value, s.direct_value
  FROM (SELECT category, sum(priced_units) AS priced_units, sum(sales_amount) AS sales_amount
        FROM mv_daily_product_demand GROUP BY category) d
  JOIN mv_categories m USING (category)
  LATERAL VIEW stack(2, 'priced_units', m.priced_units, d.priced_units,
                        'sales_amount', m.sales_amount, d.sales_amount) s AS metric, mv_value, direct_value
),
-- 6. Data quality --------------------------------------------------------------
quality AS (
  SELECT '6. Data quality' AS section, s.metric, 'Total' AS dimension, s.mv_value, s.direct_value
  FROM (SELECT MEASURE(missing_days) AS missing_days, MEASURE(reconciliation_rate) AS reconciliation_rate,
               MEASURE(quarantined_rows) AS quarantined_rows FROM metric_data_quality) m
  CROSS JOIN (SELECT count_if(day_status = 'Missing file') AS missing_days,
                     sum(reconciliation_rate * tickets) / sum(tickets) AS reconciliation_rate,
                     sum(quarantined_rows) AS quarantined_rows FROM mv_data_quality_daily) d
  LATERAL VIEW stack(3, 'missing_days', CAST(m.missing_days AS DOUBLE), CAST(d.missing_days AS DOUBLE),
                        'reconciliation_rate', m.reconciliation_rate, d.reconciliation_rate,
                        'quarantined_rows', CAST(m.quarantined_rows AS DOUBLE), CAST(d.quarantined_rows AS DOUBLE))
       s AS metric, mv_value, direct_value
),
-- 7. Forecasts: backtest WMAPE and the next horizon ---------------------------
mv_accuracy AS (
  SELECT forecast_type, MEASURE(wmape) AS wmape, MEASURE(baseline_wmape) AS baseline_wmape
  FROM metric_forecast_accuracy GROUP BY forecast_type
),
accuracy AS (
  SELECT '7. Forecasts' AS section, s.metric, m.forecast_type AS dimension, s.mv_value, s.direct_value
  FROM (SELECT CASE series_type WHEN 'product_units' THEN 'Products and combos (units)'
                                WHEN 'tickets_per_store' THEN 'Tickets per store, by market'
                                ELSE 'Net sales per store, by market' END AS forecast_type,
               sum(abs(actual - forecast)) / sum(abs(actual)) AS wmape,
               sum(abs(actual - baseline)) / sum(abs(actual)) AS baseline_wmape
        FROM ml_forecast_backtest GROUP BY 1) d
  JOIN mv_accuracy m USING (forecast_type)
  LATERAL VIEW stack(2, 'wmape', m.wmape, d.wmape, 'baseline_wmape', m.baseline_wmape, d.baseline_wmape)
       s AS metric, mv_value, direct_value
  UNION ALL
  SELECT '7. Forecasts', s.metric, 'Next horizon', s.mv_value, s.direct_value
  FROM (SELECT MEASURE(net_sales_forecast) AS net_sales, MEASURE(tickets_forecast) AS tickets FROM metric_market_forecast) m
  CROSS JOIN (SELECT sum(net_sales_forecast) AS net_sales, sum(tickets_forecast) AS tickets FROM ml_market_forecast) d
  LATERAL VIEW stack(2, 'net_sales_forecast', m.net_sales, d.net_sales, 'tickets_forecast', m.tickets, d.tickets)
       s AS metric, mv_value, direct_value
  UNION ALL
  SELECT '7. Forecasts', 'units_forecast', 'Next horizon', m.units, d.units
  FROM (SELECT MEASURE(units_forecast) AS units FROM metric_product_forecast) m
  CROSS JOIN (SELECT sum(units_forecast) AS units FROM ml_demand_forecast) d
),
all_checks AS (
  SELECT * FROM totals UNION ALL SELECT * FROM monthly UNION ALL SELECT * FROM markets
  UNION ALL SELECT * FROM channels UNION ALL SELECT * FROM categories UNION ALL SELECT * FROM quality
  UNION ALL SELECT * FROM accuracy
)
SELECT
  section, metric, dimension,
  CAST(mv_value AS DECIMAL(24, 6))                                   AS metric_view_value,
  CAST(direct_value AS DECIMAL(24, 6))                               AS direct_sql_value,
  CASE
    WHEN mv_value IS NULL AND direct_value IS NULL                    THEN 'MATCH'
    WHEN mv_value IS NULL OR direct_value IS NULL                     THEN 'MISSING'
    WHEN abs(mv_value - direct_value) <= greatest(0.005, abs(direct_value) * 1e-9) THEN 'MATCH'
    ELSE 'MISMATCH'
  END                                                                AS status
FROM all_checks
ORDER BY CASE status WHEN 'MISMATCH' THEN 0 WHEN 'MISSING' THEN 1 ELSE 2 END, section, dimension, metric;
