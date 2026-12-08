# POS ingestion: volume upload or Azure Data Lake

The pipeline needs one thing from outside: the daily POS export, `TB_Daily_TLD_MM-DD-YYYY-m.csv`, one file per business day, with the same layout as the 597 historical files. The BI team dumps that export into their Azure Data Lake every day, so the pipeline can take it in three ways. The tables, the quality gate, the ML and the dashboard are the same in all three. Only two things change: where the file lands, and who puts it there.

| Mode | How the export arrives | What the pipeline reads (`raw_volume_path`) | What starts the daily job | Use it when | Copies of the file |
|---|---|---|---|---|---|
| **`volume`** (default, how the project ran so far) | A person or a process uploads the CSV to the raw volume | managed volume `taco-bueno-raw` | file arrival on the volume | Free Edition, demos, backfills, any workspace | 1 (in Unity Catalog) |
| **`adls`** | The BI team dumps it in their ADLS Gen2 folder, registered in Unity Catalog as an external volume | external volume `taco-bueno-pos-adls` over the lake folder | file arrival on the external volume | production on **Azure Databricks** | 0 (read in place) |
| **`adls_sync`** | The BI team dumps it in ADLS; the scheduled job `taco_bueno_adls_pos_sync` copies new files into the raw volume | managed volume `taco-bueno-raw` | the sync job lands the file, then file arrival on the volume | workspaces that cannot register the lake in Unity Catalog: Databricks on AWS or GCP, **Free Edition** | 1 |

```mermaid
flowchart LR
    BI["BI team<br/>daily POS dump"]
    UP["Upload<br/>(CLI, UI, Files API)"]
    subgraph Azure["Azure Data Lake Storage Gen2"]
        LAKE[("container/folder<br/>yyyy/mm/dd/TB_Daily_TLD_*.csv")]
    end
    subgraph UC["Unity Catalog"]
        RAW[("taco-bueno-raw<br/>managed volume")]
        EXT[("taco-bueno-pos-adls<br/>external volume")]
    end
    SYNC["taco_bueno_adls_pos_sync<br/>(scheduled job)"]
    AL["st_pos_lines_raw<br/>Auto Loader"]
    BI --> UP -->|"mode volume"| RAW
    BI --> LAKE
    LAKE -->|"mode adls: read in place"| EXT
    LAKE -->|"mode adls_sync: copy new files"| SYNC --> RAW
    RAW --> AL
    EXT --> AL
```

## What is the same in every mode

* **File contract.** Names follow `TB_Daily_TLD_MM-DD-YYYY-m.csv`, and the data is for the day before the date in the name. Files come in the 19-, 21- or 22-column layout with a header row. Auto Loader keeps only matching names (`pathGlobFilter`), so other files in the same folder are ignored. Subfolders such as `yyyy/mm/dd/` are fine: Auto Loader and the file-arrival trigger both look into nested folders. If the BI team renames the files, change `pathGlobFilter` in [`st_pos_lines_raw.py`](../src/transformations/bronze/st_pos_lines_raw.py); the `file_name_matches_contract` expectation will flag any file that breaks the contract.
* **Exactly once per file.** Auto Loader records each ingested file path in its checkpoint, so reruns never duplicate rows.
* **Raw data is read-only.** The pipeline and the job only need read access to the export location.
* **Trigger behavior.** The job starts 15 minutes after the last new file appears and at most once an hour (see [02_pipeline_job.md](02_pipeline_job.md)). An export that is overwritten in place under the same name does not start a run.

Only the bundle variables below select the mode. Nothing in `src/` changes.

| Variable | `volume` | `adls` | `adls_sync` |
|---|---|---|---|
| `raw_volume_path` | `/Volumes/workspace/default/taco-bueno-raw` (default) | `/Volumes/<catalog>/<schema>/taco-bueno-pos-adls` | default |
| `adls_account`, `adls_container`, `adls_folder` | empty | not used | the lake location |
| `adls_auth`, `adls_secret_scope` | not used | not used | `service_principal` or `sas`; scope with the credentials |
| `adls_sync_schedule`, `adls_sync_pause_status` | `PAUSED` | `PAUSED` | cron (default every hour at :05, Central time); `UNPAUSED` |

Variables can be set per run with environment variables (`$env:BUNDLE_VAR_raw_volume_path = "..."` in PowerShell, `export BUNDLE_VAR_raw_volume_path=...` in bash), or permanently under a target in `databricks.yml`:

```yaml
targets:
  prod:
    variables:
      raw_volume_path: /Volumes/main/taco_bueno_raw/taco-bueno-pos-adls     # mode adls
```

## Mode `volume` (default)

This is how the project ran so far, and it needs no configuration.

1. Once: create the volumes with [`setup/00_create_volumes.sql`](../setup/00_create_volumes.sql) and upload the history: `databricks fs cp -r ..\data\raw dbfs:/Volumes/workspace/default/taco-bueno-raw/`.
2. Every day: upload the new export, unmodified, with any of these:
   * CLI: `databricks fs cp TB_Daily_TLD_12-08-2026-m.csv dbfs:/Volumes/workspace/default/taco-bueno-raw/`
   * Catalog Explorer: *Catalog > workspace > default > Volumes > taco-bueno-raw > Upload to this volume*
   * any automated process with `WRITE VOLUME`, through the Files REST API (`PUT /api/2.0/fs/files/Volumes/...`)

## Mode `adls` (Azure Databricks: read the lake in place)

Unity Catalog registers the BI team's folder as an **external volume**. The pipeline reads the exports where they already are, so nothing is copied, Unity Catalog governs access, and the files appear in lineage. Azure credentials (an access connector with a managed identity) can only be used from an Azure Databricks workspace. **This mode does not work on Databricks on AWS or GCP, nor on the Free Edition workspace this project was built on.** Use `adls_sync` there.

What you need: an Azure Databricks workspace with Unity Catalog; an ADLS Gen2 storage account with hierarchical namespace; Owner or User Access Administrator on the storage account (for the role assignment); and a metastore admin, or a user with `CREATE STORAGE CREDENTIAL` and `CREATE EXTERNAL LOCATION`.

1. **Azure: an identity that can read the folder.** Create an *Access Connector for Azure Databricks* with a system-assigned managed identity, then give it read access to the container:

   ```bash
   az databricks access-connector create --resource-group <rg> --name taco-bueno-connector \
     --location <region> --identity-type SystemAssigned
   az role assignment create --assignee <principalId of the connector> --role "Storage Blob Data Reader" \
     --scope /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<account>/blobServices/default/containers/<container>
   ```

   The pipeline only reads, so *Storage Blob Data Reader* is enough when the credential is marked read-only (next step). Databricks' generic guide assigns *Storage Blob Data Contributor* because it also creates and writes tables there. If the storage account has a firewall, allow trusted Azure services or add a resource-instance rule for the access connector.

2. **Unity Catalog: a read-only storage credential.** In *Catalog > External data > Credentials > Create credential*, choose type *Azure Managed Identity*, paste the access connector resource ID and tick *Limit to read-only use*. Or use the CLI (there is no SQL statement for this step):

   ```bash
   databricks storage-credentials create --json '{
     "name": "taco_bueno_bi_lake",
     "read_only": true,
     "azure_managed_identity": {"access_connector_id": "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Databricks/accessConnectors/taco-bueno-connector"}
   }'
   ```

3. **Unity Catalog: external location and external volume.** Fill in the placeholders of [`setup/02_connect_azure_datalake.sql`](../setup/02_connect_azure_datalake.sql) and run it in the SQL editor. It creates the external location for the container and the external volume `taco-bueno-pos-adls` over the exports folder. It grants read access to whoever runs the bundle and lists the folder as a check. Dropping an external volume never deletes the files in the lake.

4. **Bundle: point the pipeline at the volume and deploy.**

   ```powershell
   $env:BUNDLE_VAR_raw_volume_path = "/Volumes/<catalog>/<schema>/taco-bueno-pos-adls"
   databricks bundle deploy -t prod
   databricks bundle run taco_bueno_lakeflow -t prod --full-refresh-all   # first time only, see "Switching modes"
   ```

5. **Check.** `databricks fs ls dbfs:/Volumes/<catalog>/<schema>/taco-bueno-pos-adls/` lists the exports. After the pipeline update, `mv_data_quality_daily` shows the new day as `Complete` and `SELECT DISTINCT source_file FROM st_pos_lines_raw` contains its file name.

Optional, for large folders: enable **file events** on the external location (*Catalog > External locations > taco_bueno_bi_lake > Enable file events*). Without them a file-arrival trigger supports up to 10,000 files in the watched location. With them there is no limit, and Auto Loader can use `cloudFiles.useManagedFileEvents` instead of listing the folder. File events need extra roles on the storage account (Storage Queue Data Contributor, and EventGrid EventSubscription Contributor on the resource group).

## Mode `adls_sync` (any workspace: copy new files into the raw volume)

A small scheduled job, [`taco_bueno_adls_pos_sync`](../resources/jobs/adls_pos_sync_job.yml), runs [`src/ingestion/adls_pos_sync.py`](../src/ingestion/adls_pos_sync.py) on serverless. It lists the lake folder recursively and copies only the exports whose name is not yet in the raw volume. The pipeline and the daily job stay exactly as in mode `volume`: the file-arrival trigger fires when the sync lands a file. The job is deployed in every mode but stays paused unless you turn it on.

How the sync behaves:

* **Idempotent:** it compares file names with the raw volume, so a run with nothing new copies nothing.
* **Never overwrites:** raw data is immutable. If the BI team re-delivers an export with a different size, the run logs a warning and leaves the file alone; replace it by hand after review, then run a full refresh so the corrected day is ingested again.
* **No half-written files:** each file is downloaded as `<name>.partial`, which Auto Loader ignores, then renamed.
* **Flat landing:** files from nested lake folders (`yyyy/mm/dd/`) land in the root of the raw volume, the same layout as the historical files. Names outside the file contract are ignored.

1. **Azure: an identity that can read the folder.** Either:
   * a **service principal** (recommended): an Entra ID app registration with a client secret and the role *Storage Blob Data Reader* on the container; or
   * a **SAS token** for the container with only *Read* and *List* permissions and an expiry date (rotate it before it expires).

2. **Databricks: store the credentials in a secret scope** (never in the repository or in job parameters):

   ```bash
   databricks secrets create-scope taco-bueno-adls
   # service principal
   databricks secrets put-secret taco-bueno-adls tenant-id --string-value <tenant-id>
   databricks secrets put-secret taco-bueno-adls client-id --string-value <application-id>
   databricks secrets put-secret taco-bueno-adls client-secret        # prompts for the value
   # or a SAS token (then set adls_auth = sas)
   databricks secrets put-secret taco-bueno-adls sas-token             # prompts for the value
   ```

   The identity that runs the job (the deployer, or the bundle's run-as user in prod) needs `READ` on the scope; the creator has `MANAGE`.

3. **Bundle: set the lake location and unpause the job, then deploy.**

   ```powershell
   $env:BUNDLE_VAR_adls_account = "<storage-account>"
   $env:BUNDLE_VAR_adls_container = "<container>"
   $env:BUNDLE_VAR_adls_folder = "<pos-folder>"            # searched recursively
   $env:BUNDLE_VAR_adls_auth = "service_principal"          # or sas
   $env:BUNDLE_VAR_adls_sync_pause_status = "UNPAUSED"
   # optional: $env:BUNDLE_VAR_adls_sync_schedule = "0 30 6 * * ?"   (once a day at 06:30 Central)
   databricks bundle deploy -t prod
   databricks bundle run adls_pos_sync_job -t prod          # first sync now instead of waiting for the schedule
   ```

   The first sync copies every export the raw volume does not have yet. With the full history that is about 600 files and 11 GB, which takes a few minutes on serverless. Development mode (`-t dev`) always pauses schedules; run the job by hand there.

4. **Check.** The task output reports `Lake folder '<folder>': N new, M already in /Volumes/..., ...`. The new files appear in `taco-bueno-raw`, and about 15 minutes later the daily job starts on its own.

The same script mirrors the lake to a laptop for the local EDA. Set the credentials in environment variables (`ADLS_TENANT_ID`, `ADLS_CLIENT_ID`, `ADLS_CLIENT_SECRET`, or `ADLS_SAS_TOKEN`), install the extras (`pip install -e ".[azure]"`), and run:

```powershell
python src/ingestion/adls_pos_sync.py --account <account> --container <container> --folder <folder> --auth sas --target ..\data\raw --dry-run
```

## Switching modes on an existing deployment

| From -> to | What to do |
|---|---|
| `volume` -> `adls_sync` (or back) | Nothing else: the raw volume stays the source. Files already there are skipped by name. |
| `volume` or `adls_sync` -> `adls` | Set `raw_volume_path`, deploy, then run **one full refresh**: `databricks bundle run taco_bueno_lakeflow -t prod --full-refresh-all` (15-20 minutes for the full history). Auto Loader remembers files by path, so the same exports at a new path would be ingested a second time. The full refresh rebuilds bronze, silver and gold from the new location. |
| `adls` -> `volume` or `adls_sync` | Same: restore `raw_volume_path`, deploy, full refresh. |

## Security and governance

* **Least privilege everywhere:** a reader role on the container, a read-only credential, and `READ VOLUME` on the external volume. Nothing in the project writes to the lake.
* **No secrets in code:** mode `adls` uses a managed identity, which has no secret at all; mode `adls_sync` reads a secret scope at run time. SAS tokens should have an expiry date and only Read and List permissions.
* **Auditable:** external locations, volumes, grants and reads are recorded by Unity Catalog. The sync job logs every file it copies, and every conflict.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Creating the external location fails validation | The credential has no role on the container, the role assignment has not propagated yet (allow a few minutes), or the account has no hierarchical namespace | Check the role assignment; with *Storage Blob Data Reader*, mark the credential read-only |
| `PERMISSION_DENIED` when listing the external volume | Missing `READ VOLUME` (or `USE CATALOG` / `USE SCHEMA`) for the user running the pipeline | Re-run the grants in `setup/02_connect_azure_datalake.sql` |
| `This request is not authorized` / HTTP 403 from the lake | Storage firewall | Allow trusted Azure services or the access connector |
| The daily job does not start in mode `adls` | Trigger watching more than 10,000 files without file events; export overwritten under the same name | Enable file events; ask for new names, or run the job by hand |
| Sync job fails with "Set the bundle variables adls_account..." | Mode variables not set for this target | Set `adls_account`, `adls_container`, `adls_folder` and deploy again |
| Sync job fails with `ClientAuthenticationError` or `AuthenticationFailed` | Wrong secret values, expired SAS token or expired client secret | Update the secret scope; no redeploy needed |
| Sync log shows "re-delivered with a different size" | The BI team sent a corrected export | Review it, replace the file in the raw volume, run a full refresh |
| Duplicated rows after a mode change | The full refresh after moving to or from `adls` was skipped | Run `--full-refresh-all` |

## How each mode was tested

* **`volume`:** every run documented in this repository, including the 597-file history.
* **`adls_sync`:** unit tests with a fake lake folder ([`tests/test_adls_pos_sync.py`](../tests/test_adls_pos_sync.py)): new files only, nested folders, conflicts, duplicate names, dry run, idempotency and no partial files. The Azure SDK calls were checked against `azure-storage-file-datalake` 12. The job is deployed (paused) in the dev workspace, and the bundle validates with the variables set. It has not been run against the BI team's storage account, because this workspace has no credentials for it.
* **`adls`:** the SQL and the bundle configuration are validated. Running it needs an Azure Databricks workspace; the Free Edition workspace used for this project runs on AWS.
