# Pipeline job: `taco_bueno_daily_orchestration`

Defined in [`resources/jobs/daily_orchestration_job.yml`](../resources/jobs/daily_orchestration_job.yml) and deployed with the bundle. It orchestrates everything that has to happen when a new POS export lands: external data, the Lakeflow pipeline, a data-quality gate, the ML refresh and the semantic layer.

## Task graph

```mermaid
flowchart LR
    A[ingest_external_data<br/><i>python task, fail-soft</i>] -->|ALL_DONE| B[refresh_lakeflow_pipeline<br/><i>pipeline task</i>]
    B --> C[data_quality_gate<br/><i>notebook</i>]
    C --> D{is_monday}
    C --> E{force_retrain}
    D -->|true| F[store_segmentation<br/><i>notebook, weekly</i>]
    E -->|true| F
    C --> G[demand_forecast<br/><i>notebook, daily</i>]
    F -->|NONE_FAILED| G
    G -->|ALL_DONE| H[publish_metric_views<br/><i>python task</i>]
```

| Task | Type | What it does | Depends on | Retries / timeout |
|---|---|---|---|---|
| `ingest_external_data` | Python script (serverless, environment with `requests`, `openpyxl`) | Pulls sports schedules and results for the last 14 days and the next 120 days from ESPN, MLB Stats API and NHL API into the landing volume (new immutable batch folder per run). | none | 2 retries, 5 min apart; 30 min timeout |
| `refresh_lakeflow_pipeline` | Pipeline task | Incremental update of `taco_bueno_lakeflow`: Auto Loader picks up only the new POS file and the new sports batch; materialized views refresh. | `ingest_external_data` with `run_if: ALL_DONE` | 1 retry after 10 min; 2 h timeout |
| `data_quality_gate` | Notebook | Error-level checks (reconciliation >= 99.5%, quarantine <= 0.5%, one header per ticket) fail the run; warnings (freshness, missing days, stores without location, failed expectations) are logged. Results are appended to `dq_gate_results`. | `refresh_lakeflow_pipeline` | 30 min timeout |
| `is_monday`, `force_retrain` | Condition tasks | `{{job.start_time.iso_weekday}} == 1`, or the job parameter `force_retrain_segments == true`. | `data_quality_gate` | none |
| `store_segmentation` | Notebook | Re-fits store segments and product demand-pattern clusters, logs them to MLflow and registers the models in Unity Catalog. | either condition true (`AT_LEAST_ONE_SUCCESS`) | 1 retry; 1 h timeout |
| `demand_forecast` | Notebook | Backtests 8 candidate models on rolling windows, chooses a champion per product cluster and role by WMAPE, refits it and the market traffic models, publishes forecasts and the strong-date calendar ([07](07_ml_models.md)). | `data_quality_gate` and `store_segmentation` with `run_if: NONE_FAILED` (runs whether segmentation ran or was skipped) | 1 retry; 1 h timeout |
| `publish_metric_views` | Python script (serverless, environment with `databricks-sdk`, `pyyaml`) | Re-creates the 7 Unity Catalog metric views from `src/semantic/metric_views/*.yaml` on the SQL warehouse and smoke-tests every measure and field ([11](11_metric_views.md)). | `demand_forecast` with `run_if: ALL_DONE` (definitions only: kept in sync even when ML is skipped) | 1 retry; 30 min timeout |

All tasks run on **serverless** compute: there are no clusters to size or keep alive, and billing stops when the run ends.

## Triggering and scheduling

* **Primary trigger: file arrival** on `raw_volume_path` (`/Volumes/workspace/default/taco-bueno-raw/` by default). The POS system exports one file per business day. The job starts when the file appears, waits 15 minutes after the last change (`wait_after_last_change_seconds: 900`) so a slow upload is never read half-written, and never starts twice within an hour (`min_time_between_triggers_seconds: 3600`). The trigger works the same in the three ingestion modes ([10](10_pos_ingestion_modes.md)):
  * `volume`: someone uploads the export to the raw volume.
  * `adls`: the BI team writes to their Azure Data Lake folder, which Unity Catalog exposes as an external volume, and the trigger watches that volume.
  * `adls_sync`: the scheduled job `taco_bueno_adls_pos_sync` ([`adls_pos_sync_job.yml`](../resources/jobs/adls_pos_sync_job.yml), hourly by default, paused unless that mode is chosen) copies new exports from the lake into the raw volume.
* **Alternative: schedule.** A job has a single trigger type. If the export is guaranteed by a fixed time, replace the `trigger` block with:

  ```yaml
  schedule:
    quartz_cron_expression: "0 0 6 * * ?"   # 06:00 every day
    timezone_id: America/Chicago
  ```
* **Manual / backfill runs:** `databricks bundle run daily_orchestration_job -t prod` (add `--params force_retrain_segments=true` to retrain the segments on demand).
* **Concurrency:** `max_concurrent_runs: 1` with `queue.enabled: true`. If two files land close together, the second run waits instead of competing for the same tables.
* **Dev vs prod:** in the `dev` target (development mode) the trigger is paused and resources are prefixed with `[dev <user>]`; the `prod` target deploys the same definitions unpaused.

## Failures, alerts and reruns

| Situation | What happens | What to do |
|---|---|---|
| Sports API down or rate-limited | The ingestion task logs a warning and exits 0 (`--fail-on-error false`). The pipeline still runs on the sports data already landed; `sports_events_age_hours` raises a warning in the gate. | Nothing. The next run fills the window (it always re-fetches 14 days back). |
| Transient failure (network, serverless capacity) | Task-level retries (`max_retries`, `min_retry_interval_millis`). | Nothing. |
| Pipeline update fails | Task fails after its retry; on-failure e-mail to `notification_email`; the pipeline also e-mails on update/flow failure. Downstream tasks do not run. | Fix the cause, then **Repair run**: only the failed task and its dependents re-run. |
| Bad data (quality gate fails) | The run stops before the ML tasks, so no forecast is published on top of bad data. Details in `dq_gate_results`. | Inspect `st_orders_quarantine` and `mv_data_quality_daily`, correct the source, Repair run. |
| Run takes too long | Health rule `RUN_DURATION_SECONDS > 7200` sends a warning e-mail; job timeout at 4 h. | Check the pipeline event log for the slow flow. |
| Late or re-delivered export | Auto Loader ingests a file once per path (exactly-once checkpoint). A missing day shows as `Missing file` in `mv_data_quality_daily` until it arrives; when it does, the next update ingests it and the materialized views include it. | Drop the file in the raw volume; the trigger fires. |
| Logic change that needs history recomputed | Not automatic. | `databricks bundle run taco_bueno_lakeflow -t prod --full-refresh-all` (or `--full-refresh <table>` for one table). |
| A metric view fails to publish (definition error, source column renamed) | `publish_metric_views` fails after its retry; the previous version of the view stays in place, so dashboards keep working. Other views are still published. | Fix the YAML (CI checks it), then Repair run or publish from a laptop with `publish_metric_views.py`. |
| ADLS sync fails (mode `adls_sync`: expired secret, firewall, lake unavailable) | The sync job fails and e-mails `notification_email`; nothing reaches the raw volume, so the daily job does not start; the gate's freshness warning shows the gap. | Fix the credential or network, then run the sync job again; it only copies what is missing. |

### Why reruns are safe (idempotency)

* **Bronze**: Auto Loader records every ingested file in its checkpoint, so rerunning never duplicates rows.
* **Sports events**: AUTO CDC keeps one row per `event_id` ordered by `fetched_at`; re-fetching the same window updates rows instead of adding them.
* **Silver/gold materialized views**: declarative, so each refresh produces the same result for the same inputs.
* **ML tables**: written with `overwrite`, and each run is a new MLflow run; the registered model version records which run published what.
* **Metric views**: `CREATE OR REPLACE` from the YAML in the repository; re-running publishes the same definitions.
* **ADLS sync**: copies only names missing from the raw volume and never overwrites, so overlapping or repeated runs are harmless.
* **`dq_gate_results`**: append-only by design (it is the history of the checks), keyed by `run_ts`.

## Parameters

| Parameter | Default | Used by |
|---|---|---|
| `catalog` | `workspace` | quality gate, ML notebooks |
| `schema` | bundle schema (`taco_bueno` in prod) | quality gate, ML notebooks |
| `force_retrain_segments` | `false` | `force_retrain` condition |
| `forecast_horizon_days` | `95` | `demand_forecast` |

Bundle variables (in `databricks.yml`) set the volume paths, the POS ingestion mode (`raw_volume_path` and the `adls_*` variables, see [10](10_pos_ingestion_modes.md)), the local/regional radius for sports matching, the SQL warehouse that publishes the metric views and the alert recipient.

The demand-forecast notebook has its own parameters with defaults: `backtest_start` (`auto` = the last 89 days with data), `n_folds` (4 selection windows), `selection_level` (`cluster_role`, `cluster`, `series` or `global`), `top_menu_items`, `min_bundle_units_180d` and `strong_date_threshold`.

## Verified run

The full job ran on serverless compute in the `dev` target (`[dev a01750690] taco_bueno_daily_orchestration`) on December 7, 2026, with `force_retrain_segments=true`:

| Task | Duration | Result |
|---|---:|---|
| `ingest_external_data` | 2.6 min | fetched 3,195 games for the rolling window (Nov 24, 2026 to Apr 7, 2027) directly from ESPN, MLB Stats API and NHL API inside Databricks (serverless egress works) |
| `refresh_lakeflow_pipeline` | 3.2 min | incremental update: the new sports batch was ingested; the calendar dimension and the views that read it were recomputed after the holiday-name fix |
| `data_quality_gate` | 0.8 min | passed: every error-level check green (reconciliation 99.92% over the last 7 days, 0 quarantined rows, 0 inconsistent headers); warnings for freshness (the historical dataset ends 2026-09-27), 11 stores without location and 8 expectations with failures |
| `is_monday` / `force_retrain` | 0 min | `force_retrain_segments=true` routed to segmentation |
| `store_segmentation` | 1.6 min | the same 4 store segments and 3 product clusters as before, both models registered |
| `demand_forecast` | 4.6 min | 8 candidate models backtested on 5 windows, a champion chosen per product cluster and role, forecasts and strong dates published |
| `publish_metric_views` | 0.9 min | 7 of 7 metric views published, every measure and field smoke-tested |

A second run on December 8 followed the model's reproducibility fix (fixed iteration budget, see [07](07_ml_models.md)). Segmentation was skipped (not Monday, no force), so the run tested `NONE_FAILED` with a skipped dependency. `demand_forecast` took 4.9 minutes and `publish_metric_views` 1.2; the forecasts and metrics in these docs come from that run.

Earlier runs found and fixed: a pandas API difference (`Series.clip(min=)`) in `demand_forecast`, recovered with **Repair run** (only the failed task re-ran, as documented above).

Before that, two deployment issues specific to serverless Python tasks were found and fixed in `run_ingestion.py`. The script is executed through `exec()`, so `__file__` is undefined. It also runs inside IPython, where even `sys.exit(0)` is reported as a failure, so the script now exits explicitly only on errors.
