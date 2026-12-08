"""Static checks of the metric view definitions (src/semantic/metric_views/*.yaml): no workspace needed."""

import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from semantic import publish_metric_views as pmv  # noqa: E402

VIEWS = pmv.load_definitions()
SPECS = {name: yaml.safe_load(pmv.render(text, "cat", "sch")) for name, text in VIEWS.items()}


def test_views_exist():
    assert {"metric_store_sales", "metric_ticket_mix", "metric_product_demand", "metric_product_forecast",
            "metric_market_forecast", "metric_forecast_accuracy", "metric_data_quality"} <= set(VIEWS)


@pytest.mark.parametrize("name", sorted(VIEWS))
def test_view_follows_the_conventions(name):
    spec = SPECS[name]
    assert pmv.NAME.match(name), "metric views are named metric_<subject>"
    assert str(spec["version"]) == "1.1"
    assert len(spec["comment"]) > 40
    assert "${catalog}.${schema}." in VIEWS[name], "sources must use the target catalog and schema placeholders"
    for table in pmv.source_tables(spec):
        assert table.startswith("cat.sch."), table
    for join in spec.get("joins") or []:
        assert join.get("using") or join.get("on"), f"join {join['name']} needs using or on"
    items = pmv.fields_of(spec) + spec["measures"]
    names = [i["name"].lower() for i in items]
    assert len(names) == len(set(names)), "field and measure names must be unique (case-insensitive)"
    for item in items:
        assert item.get("expr") and item.get("display_name"), item["name"]
        assert len(item.get("synonyms") or []) <= 10


@pytest.mark.parametrize("name", sorted(VIEWS))
def test_measure_references_and_windows_resolve(name):
    spec = SPECS[name]
    measures = {m["name"] for m in spec["measures"]}
    fields = {f["name"] for f in pmv.fields_of(spec)}
    for m in spec["measures"]:
        assert set(pmv.MEASURE_REF.findall(m["expr"])) <= measures, m["name"]
        for w in m.get("window") or []:
            assert w["order"] in fields and w["range"], m["name"]


def test_render_and_statements():
    text = VIEWS["metric_store_sales"]
    rendered = pmv.render(text, "workspace", "dev_x_taco_bueno")
    assert "${" not in rendered and "workspace.dev_x_taco_bueno.mv_daily_store_sales" in rendered
    fq = pmv.quote("workspace", "dev_x_taco_bueno", "metric_store_sales")
    ddl = pmv.create_statement(fq, rendered)
    assert ddl.startswith("CREATE OR REPLACE VIEW `workspace`.`dev_x_taco_bueno`.`metric_store_sales`\nWITH METRICS")
    assert ddl.rstrip().endswith("$$")
    spec = yaml.safe_load(rendered)
    windowed = pmv.window_dependent(spec)
    assert {"net_sales_ly", "net_sales_per_store_day_yoy"} <= windowed and "net_sales" not in windowed
    queries = pmv.smoke_statements(fq, spec)
    assert "MEASURE(`net_sales_per_store_day_yoy`)" not in queries[0]        # totals query: no window measures
    assert any("`month`" in q and "net_sales_per_store_day_yoy" in q for q in queries[2:])
