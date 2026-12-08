"""Copies new POS exports from the BI team's Azure Data Lake (ADLS Gen2) into the raw volume.

Ingestion mode "adls_sync" (docs/10_pos_ingestion_modes.md), for workspaces that cannot register the data
lake in Unity Catalog: Databricks on AWS or GCP, or Free Edition. On Azure Databricks prefer mode "adls",
which reads the files in place through an external volume. The pipeline is the same in every mode: it
reads the raw volume, and the daily job's file-arrival trigger fires when this script lands a new export.

* Lists <container>/<folder> recursively and keeps the files that follow the export contract
  (TB_Daily_TLD_MM-DD-YYYY-m.csv by default), whatever the folder layout of the lake (e.g. yyyy/mm/dd/).
* Copies only the files whose name is not in the raw volume yet. Raw data is immutable: an existing file is
  never overwritten, and a re-delivered file with a different size is reported for review instead.
* Each file is written under a temporary name and then renamed, so Auto Loader never reads half a file.
* Credentials come from a Databricks secret scope (job) or environment variables (laptop):
      --auth service_principal  ->  tenant-id, client-id, client-secret   (env: ADLS_TENANT_ID, ADLS_CLIENT_ID, ...)
      --auth sas                ->  sas-token                              (env: ADLS_SAS_TOKEN)
  The identity needs read and list rights on the folder only (e.g. Storage Blob Data Reader).

Examples
    # job task (serverless), see resources/jobs/adls_pos_sync_job.yml
    python src/ingestion/adls_pos_sync.py --account tacobuenobi --container pos --folder exports/tld \
        --target /Volumes/workspace/default/taco-bueno-raw --auth service_principal --secret-scope taco-bueno-adls

    # laptop: mirror the lake into ../data/raw for the local EDA (credentials in environment variables)
    python src/ingestion/adls_pos_sync.py --account tacobuenobi --container pos --folder exports/tld \
        --target ../data/raw --auth sas --dry-run
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

DEFAULT_PATTERN = r"^TB_Daily_TLD_\d{2}-\d{2}-\d{4}-m\.csv$"
PARTIAL_SUFFIX = ".partial"


@dataclass(frozen=True)
class RemoteFile:
    path: str            # path inside the container, e.g. exports/tld/2026/12/07/TB_Daily_TLD_12-07-2026-m.csv
    size: int

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


@dataclass
class SyncPlan:
    to_copy: list[RemoteFile]
    already_present: list[RemoteFile]
    conflicts: list[tuple[RemoteFile, int]]      # (remote file, size of the file already in the volume)
    ignored: list[RemoteFile]                     # names outside the export contract
    duplicates: list[RemoteFile]                  # same file name in two folders of the lake


def plan_sync(remote: Iterable[RemoteFile], local_sizes: dict[str, int], pattern: str = DEFAULT_PATTERN) -> SyncPlan:
    """Decides what to copy. Pure function: unit-tested without Azure."""
    rx = re.compile(pattern)
    plan = SyncPlan([], [], [], [], [])
    seen: dict[str, RemoteFile] = {}
    for f in sorted(remote, key=lambda r: r.path):
        if not rx.match(f.name):
            plan.ignored.append(f)
        elif f.name in seen:
            plan.duplicates.append(f)
        elif f.name in local_sizes:
            seen[f.name] = f
            if local_sizes[f.name] == f.size:
                plan.already_present.append(f)
            else:
                plan.conflicts.append((f, local_sizes[f.name]))
        else:
            seen[f.name] = f
            plan.to_copy.append(f)
    return plan


def local_files(target: Path) -> dict[str, int]:
    return {p.name: p.stat().st_size for p in target.iterdir() if p.is_file()} if target.exists() else {}


def copy_atomically(download: Callable[[str, Path], None], f: RemoteFile, target: Path) -> Path:
    """Downloads to <name>.partial (ignored by Auto Loader's file filter), then renames to the final name."""
    final = target / f.name
    partial = target / (f.name + PARTIAL_SUFFIX)
    download(f.path, partial)
    try:
        os.replace(partial, final)
    except OSError:          # storage without atomic rename: copy, then remove the temporary file
        shutil.copyfile(partial, final)
        partial.unlink(missing_ok=True)
    return final


# --------------------------------------------------------------------------- #
# Azure Data Lake access (only imported when the script really talks to Azure)
# --------------------------------------------------------------------------- #
class AdlsFolder:
    def __init__(self, account: str, container: str, credential):
        from azure.storage.filedatalake import DataLakeServiceClient

        service = DataLakeServiceClient(f"https://{account}.dfs.core.windows.net", credential=credential)
        self.fs = service.get_file_system_client(container)

    def list(self, folder: str) -> list[RemoteFile]:
        return [RemoteFile(p.name, int(p.content_length or 0))
                for p in self.fs.get_paths(path=folder or None, recursive=True) if not p.is_directory]

    def download(self, path: str, dest: Path) -> None:
        with open(dest, "wb") as out:
            self.fs.get_file_client(path).download_file().readinto(out)


def secret_getter(scope: str) -> Callable[[str], str]:
    """Environment variable ADLS_<KEY> first (laptop), then the Databricks secret scope (job)."""
    def get(key: str) -> str:
        env = os.environ.get("ADLS_" + key.upper().replace("-", "_"))
        if env:
            return env
        try:
            from databricks.sdk.runtime import dbutils  # available inside Databricks jobs and notebooks
            return dbutils.secrets.get(scope=scope, key=key)
        except Exception:
            import base64

            from databricks.sdk import WorkspaceClient   # outside Databricks: CLI profile credentials
            return base64.b64decode(WorkspaceClient().secrets.get_secret(scope=scope, key=key).value).decode()
    return get


def azure_credential(auth: str, secret: Callable[[str], str]):
    if auth == "sas":
        return secret("sas-token").lstrip("?")
    from azure.identity import ClientSecretCredential

    return ClientSecretCredential(secret("tenant-id"), secret("client-id"), secret("client-secret"))


# --------------------------------------------------------------------------- #
def sync(source, folder: str, target: Path, pattern: str = DEFAULT_PATTERN, dry_run: bool = False,
         max_files: int = 0, log=print) -> SyncPlan:
    plan = plan_sync(source.list(folder), local_files(target), pattern)
    log(f"Lake folder '{folder}': {len(plan.to_copy)} new, {len(plan.already_present)} already in {target}, "
        f"{len(plan.ignored)} outside the file contract, {len(plan.duplicates)} duplicated names")
    for f, local_size in plan.conflicts:
        log(f"WARNING: {f.name} was re-delivered with a different size ({f.size:,} vs {local_size:,} bytes); "
            "not overwritten. Review it and replace the file in the raw volume by hand if the new one is right.")
    for f in plan.duplicates:
        log(f"WARNING: {f.path} has the same name as another file in the lake; only the first one is copied.")
    batch = plan.to_copy[:max_files] if max_files else plan.to_copy
    if dry_run:
        for f in batch:
            log(f"would copy {f.path} ({f.size:,} bytes)")
        return plan
    target.mkdir(parents=True, exist_ok=True)
    for f in batch:
        copy_atomically(source.download, f, target)
        log(f"copied {f.path} -> {target / f.name}")
    return plan


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Copy new POS exports from Azure Data Lake Storage into the raw volume.")
    ap.add_argument("--account", required=True, help="Storage account name (ADLS Gen2, hierarchical namespace).")
    ap.add_argument("--container", required=True, help="Container (file system) with the exports.")
    ap.add_argument("--folder", default="", help="Folder inside the container; searched recursively.")
    ap.add_argument("--target", required=True, help="Raw volume (/Volumes/<catalog>/<schema>/<volume>) or local folder.")
    ap.add_argument("--auth", choices=["service_principal", "sas"], default="service_principal")
    ap.add_argument("--secret-scope", default="taco-bueno-adls")
    ap.add_argument("--pattern", default=DEFAULT_PATTERN, help="Regular expression the file names must match.")
    ap.add_argument("--max-files", type=int, default=0, help="Copy at most this many files per run (0 = all).")
    ap.add_argument("--dry-run", action="store_true", help="List what would be copied without copying.")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    missing = [n for n in ("account", "container") if not getattr(args, n).strip()]
    if missing:
        raise SystemExit(f"Set the bundle variables adls_{missing[0]} (and the other adls_* variables) first: "
                         "see docs/10_pos_ingestion_modes.md, mode adls_sync.")
    source = AdlsFolder(args.account, args.container, azure_credential(args.auth, secret_getter(args.secret_scope)))
    plan = sync(source, args.folder.strip("/"), Path(args.target), args.pattern, args.dry_run, args.max_files)
    copied = 0 if args.dry_run else len(plan.to_copy[:args.max_files] if args.max_files else plan.to_copy)
    print(f"Done: {copied} file(s) copied, {len(plan.conflicts)} conflict(s) to review.")
    return 0


if __name__ == "__main__":
    # Exit explicitly only on failure: serverless tasks run the script inside IPython (see run_ingestion.py).
    exit_code = main()
    if exit_code:
        sys.exit(exit_code)
