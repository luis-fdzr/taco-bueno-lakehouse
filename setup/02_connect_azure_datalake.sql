-- One-time setup for ingestion mode "adls" (Azure Databricks): the pipeline reads the POS exports that the
-- BI team dumps every day in their Azure Data Lake, in place, through a Unity Catalog external volume.
-- Nothing is copied; the files stay in the lake and the project only gets read access.
--
-- Before running this file (details and commands in docs/10_pos_ingestion_modes.md):
--   1. Azure: an "Access Connector for Azure Databricks" (managed identity) with the role
--      "Storage Blob Data Reader" on the container that holds the exports.
--   2. Unity Catalog: a storage credential for that access connector, marked read-only
--      (Catalog > External data > Credentials > Create credential > Azure Managed Identity,
--      or `databricks storage-credentials create`). Storage credentials have no CREATE statement in SQL.
--
-- Replace the placeholders, then run each statement in the SQL editor as a metastore admin
-- (or a user with CREATE EXTERNAL LOCATION on the metastore and the credential).
--   <storage-account>   ADLS Gen2 account (hierarchical namespace enabled)
--   <container>         container (file system) with the exports
--   <pos-folder>        folder the BI team writes to; subfolders such as yyyy/mm/dd/ are fine
--   <credential>        name of the storage credential from step 2
--   <catalog>.<schema>  where the project keeps its volumes (Free Edition: workspace.default)
--   <pipeline-owner>    user or service principal that deploys and runs the bundle

-- 1. External location: the container, governed by Unity Catalog.
CREATE EXTERNAL LOCATION IF NOT EXISTS taco_bueno_bi_lake
URL 'abfss://<container>@<storage-account>.dfs.core.windows.net/'
WITH (STORAGE CREDENTIAL `<credential>`)
COMMENT 'BI team data lake. The Taco Bueno pipeline only reads the POS exports folder.';

-- 2. External volume over the exports folder. Dropping it never deletes the files in the lake.
CREATE EXTERNAL VOLUME IF NOT EXISTS <catalog>.<schema>.`taco-bueno-pos-adls`
LOCATION 'abfss://<container>@<storage-account>.dfs.core.windows.net/<pos-folder>'
COMMENT 'POS exports (TB_Daily_TLD_MM-DD-YYYY-m.csv) dumped daily by the BI team. Read-only for the pipeline.';

-- 3. Read access for whoever runs the pipeline and the job (no write grants: raw data is immutable).
GRANT USE CATALOG ON CATALOG <catalog> TO `<pipeline-owner>`;
GRANT USE SCHEMA ON SCHEMA <catalog>.<schema> TO `<pipeline-owner>`;
GRANT READ VOLUME ON VOLUME <catalog>.<schema>.`taco-bueno-pos-adls` TO `<pipeline-owner>`;

-- 4. Check: the exports must be listed (nested folders included).
LIST '/Volumes/<catalog>/<schema>/taco-bueno-pos-adls/' LIMIT 20;

-- 5. Point the bundle at the volume and deploy (PowerShell; bash: export BUNDLE_VAR_raw_volume_path=...):
--      $env:BUNDLE_VAR_raw_volume_path = "/Volumes/<catalog>/<schema>/taco-bueno-pos-adls"
--      databricks bundle deploy -t prod
--    If the pipeline already ingested the same history from another location, run a full refresh once
--    (databricks bundle run taco_bueno_lakeflow -t prod --full-refresh-all): Auto Loader tracks files by
--    path, so the same exports at a new path would otherwise be ingested twice.
