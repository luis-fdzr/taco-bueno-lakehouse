"""Publishes the Unity Catalog metric views defined in src/semantic/metric_views/*.yaml.

Each YAML file is one metric view and its file name is the view name. `${catalog}` and `${schema}` are
replaced by the target's catalog and schema; the view is created with CREATE OR REPLACE VIEW ... WITH
METRICS on a SQL warehouse (always the latest SQL engine, which every YAML 1.1 feature needs). Smoke
queries then compute every measure and group by every field, so a broken definition fails this task
instead of a dashboard or a Genie answer.

Runs as the last task of the daily job (serverless Python task) or from a laptop with the CLI profile:

    python src/semantic/publish_metric_views.py --catalog workspace --schema dev_<user>_taco_bueno
    python src/semantic/publish_metric_views.py --catalog workspace --schema taco_bueno --dry-run
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

PLACEHOLDER = re.compile(r"\$\{(catalog|schema)\}")
MEASURE_REF = re.compile(r"MEASURE\(\s*`?([A-Za-z0-9_]+)`?\s*\)", re.IGNORECASE)
NAME = re.compile(r"^metric_[a-z0-9_]+$")


def _here() -> Path:
    """Folder of this script. Serverless Python tasks run it through exec(), where __file__ is undefined."""
    try:
        return Path(__file__).resolve().parent
    except NameError:
        import inspect
        return Path(inspect.currentframe().f_code.co_filename).resolve().parent


VIEW_DIR = _here() / "metric_views"


# --------------------------------------------------------------------------- #
# Definitions (pure functions, unit-tested)
# --------------------------------------------------------------------------- #
def load_definitions(view_dir: Path = VIEW_DIR, only: list[str] | None = None) -> dict[str, str]:
    """{view name: YAML text} for every metric_*.yaml in `view_dir`."""
    views = {p.stem: p.read_text(encoding="utf-8") for p in sorted(view_dir.glob("metric_*.yaml"))}
    if only:
        missing = set(only) - set(views)
        if missing:
            raise SystemExit(f"Unknown metric views: {sorted(missing)}")
        views = {k: v for k, v in views.items() if k in only}
    return views


def render(text: str, catalog: str, schema: str) -> str:
    return PLACEHOLDER.sub(lambda m: {"catalog": catalog, "schema": schema}[m.group(1)], text)


def quote(*parts: str) -> str:
    return ".".join(f"`{p}`" for p in parts)


def create_statement(fq_name: str, yaml_text: str) -> str:
    return f"CREATE OR REPLACE VIEW {fq_name}\nWITH METRICS\nLANGUAGE YAML\nAS $$\n{yaml_text.rstrip()}\n$$"


def fields_of(spec: dict) -> list[dict]:
    return spec.get("fields") or spec.get("dimensions") or []


def window_dependent(spec: dict) -> set[str]:
    """Measures that are window measures or are composed (through MEASURE()) from one."""
    exprs = {m["name"]: m["expr"] for m in spec["measures"]}
    dependent = {m["name"] for m in spec["measures"] if m.get("window")}
    changed = True
    while changed:
        changed = False
        for name, expr in exprs.items():
            if name not in dependent and set(MEASURE_REF.findall(expr)) & dependent:
                dependent.add(name)
                changed = True
    return dependent


def smoke_statements(fq_name: str, spec: dict) -> list[str]:
    """Queries that evaluate every measure and every field of a metric view."""
    measures = [m["name"] for m in spec["measures"]]
    windowed = window_dependent(spec)
    plain = [m for m in measures if m not in windowed]
    queries = [f"SELECT {', '.join(f'MEASURE(`{m}`) AS `{m}`' for m in plain)} FROM {fq_name}"]
    fields = [f["name"] for f in fields_of(spec)]
    queries.append(f"SELECT {', '.join(f'`{f}`' for f in fields)}, MEASURE(`{plain[0]}`) AS `{plain[0]}` "
                   f"FROM {fq_name} GROUP BY ALL LIMIT 1")
    orders = sorted({w["order"] for m in spec["measures"] for w in m.get("window") or []})
    for order in orders:
        cols = ", ".join(f"MEASURE(`{m}`) AS `{m}`" for m in measures if m in windowed)
        queries.append(f"SELECT `{order}`, {cols} FROM {fq_name} GROUP BY ALL ORDER BY `{order}` DESC LIMIT 3")
    return queries


def source_tables(spec: dict) -> list[str]:
    return [spec["source"]] + [j["source"] for j in spec.get("joins") or []]


# --------------------------------------------------------------------------- #
# Execution on a SQL warehouse
# --------------------------------------------------------------------------- #
class Warehouse:
    def __init__(self, warehouse_id: str | None, warehouse_name: str, profile: str | None):
        from databricks.sdk import WorkspaceClient

        self.w = WorkspaceClient(profile=profile) if profile else WorkspaceClient()
        if not warehouse_id:
            warehouse_id = next((wh.id for wh in self.w.warehouses.list() if wh.name == warehouse_name), None)
            if not warehouse_id:
                raise SystemExit(f"No SQL warehouse named {warehouse_name!r}; pass --warehouse-id.")
        self.id = warehouse_id

    def run(self, statement: str) -> list[list]:
        from databricks.sdk.service.sql import StatementState

        api = self.w.statement_execution
        r = api.execute_statement(warehouse_id=self.id, statement=statement, wait_timeout="50s")
        while r.status.state in (StatementState.PENDING, StatementState.RUNNING):
            time.sleep(2)
            r = api.get_statement(r.statement_id)
        if r.status.state != StatementState.SUCCEEDED:
            message = r.status.error.message if r.status.error else r.status.state
            raise RuntimeError(f"{message}\n--- statement ---\n{statement[:2000]}")
        return (r.result.data_array or []) if r.result else []

    def table_exists(self, full_name: str) -> bool:
        try:
            return bool(self.w.tables.exists(full_name=full_name).table_exists)
        except Exception:
            return False


def publish(catalog: str, schema: str, warehouse: Warehouse | None, only: list[str] | None = None,
            dry_run: bool = False) -> dict[str, str]:
    import yaml

    status = {}
    for name, text in load_definitions(only=only).items():
        rendered = render(text, catalog, schema)
        spec = yaml.safe_load(rendered)
        fq_name = quote(catalog, schema, name)
        statement = create_statement(fq_name, rendered)
        if dry_run:
            print(f"-- {name}\n{statement};\n")
            status[name] = "dry-run"
            continue
        missing = [t for t in source_tables(spec) if not warehouse.table_exists(t)]
        if missing:
            print(f"SKIPPED {name}: source tables not created yet: {missing}")
            status[name] = "skipped"
            continue
        warehouse.run(statement)
        plain = [m["name"] for m in spec["measures"] if m["name"] not in window_dependent(spec)]
        for query in smoke_statements(fq_name, spec):
            rows = warehouse.run(query)
            if rows and "GROUP BY" not in query:     # the totals query: print a few headline values
                print(f"  {name}: " + ", ".join(f"{k}={v}" for k, v in list(zip(plain, rows[0]))[:4]))
        print(f"PUBLISHED {fq_name}: {len(fields_of(spec))} fields, {len(spec['measures'])} measures")
        status[name] = "published"
    return status


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Create or replace the project's Unity Catalog metric views.")
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--schema", required=True)
    ap.add_argument("--warehouse-id", default="", help="SQL warehouse id (default: look up --warehouse-name).")
    ap.add_argument("--warehouse-name", default="Serverless Starter Warehouse")
    ap.add_argument("--profile", default=None,
                    help="CLI profile outside Databricks (default: the SDK's chain, i.e. the DEFAULT profile on a "
                         "laptop and the runtime's own credentials in a job).")
    ap.add_argument("--views", default="", help="Comma-separated subset, e.g. metric_store_sales.")
    ap.add_argument("--dry-run", action="store_true", help="Print the CREATE statements only.")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    only = [v.strip() for v in args.views.split(",") if v.strip()] or None
    warehouse = None if args.dry_run else Warehouse(args.warehouse_id or None, args.warehouse_name, args.profile)
    status = publish(args.catalog, args.schema, warehouse, only, args.dry_run)
    published = sum(s == "published" for s in status.values())
    print(f"{published} of {len(status)} metric views published in {args.catalog}.{args.schema}")
    if not args.dry_run and published == 0:
        raise RuntimeError("No metric view was published")
    return 0


if __name__ == "__main__":
    # Like run_ingestion.py: exit explicitly only on failure (serverless runs scripts inside IPython).
    if main():
        sys.exit(1)
