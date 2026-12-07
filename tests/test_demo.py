import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.catalog import Catalog, load_catalog
from app.catalog.models import DEMO_SOURCE
from app.query import QueryService, QueryStatus
from demo.__main__ import make_demo_app
from demo.sqlite_client import DemoClient
from test_warehouse_workbench import finished_run, run_events, start


def test_offline_query_and_sse_recover_from_same_run_id(tmp_path):
    database = tmp_path / "runs.sqlite3"
    with TestClient(make_demo_app(database)) as http:
        overview = http.get("/api/catalog/overview").json()
        assert overview["source"] == {"engine": "SQLite", "environment": "synthetic", "data_source_id": DEMO_SOURCE}
        assert overview["metrics"][0]["status"] == "candidate"
        waiting = start(http, "查询商品分类成交额，只看分类 11", review_query=True)
        assert finished_run(http, waiting)["status"] == "waiting_for_input"

        preview = start(http, "查 2026-07-03 到 2026-07-04", follow_up_to=waiting, review_query=True)
        assert finished_run(http, preview)["status"] == "ready_to_execute"
        run_id = start(http, "确认执行", follow_up_to=preview, confirm_review=True)
        run = finished_run(http, run_id)
        assert run["status"] == "success"
        result = run["steps"][-1]["detail"]
        assert result["rows"] == [[11, 49.75, 2, 1, "2026-07-03"], [11, 18.0, 1, 2, "2026-07-04"]]
        assert "category_id = 11" in result["sql"]
        assert "dt < '2026-07-05'" in result["sql"]
        assert run_events(http, run_id)[-1]["status"] == "success"

        asset = http.get("/api/workspace/assets/ads.category_gmv").json()
        assert asset["sql_sources"][0]["kind"] == "demo_sql"
        assert "ROUND(SUM(order_price), 2)" in asset["sql_sources"][0]["sql"]
        assert not asset["preview_enabled"]
        assert http.get("/api/workspace/assets/ods.order_info/preview?date=2026-07-03").status_code == 403

    with TestClient(make_demo_app(database)) as reopened:
        assert reopened.get(f"/api/runs/{run_id}").json() == run


def test_sqlite_adapter_reads_real_synthetic_rows_and_distinguishes_missing_days(tmp_path):
    with TestClient(make_demo_app(tmp_path / "runs.sqlite3")) as http:
        day = finished_run(http, start(http, "查询 2026-07-03 各商品分类的成交额。"))
        rows = day["steps"][-1]["detail"]["rows"]
        assert rows == [[11, 49.75, 2, 1, "2026-07-03"], [22, 12.75, 1, 2, "2026-07-03"]]
        empty = finished_run(http, start(http, "查 2026-07-03 分类 999 的成交额"))
        missing = finished_run(http, start(http, "查 2026-07-03 到 2026-07-05 各商品分类成交额"))
        assert empty["status"] == "empty"
        assert missing["status"] == "partition_missing"


def test_demo_boundary_binds_source_and_forbids_mutation():
    client = DemoClient()
    with client.open_read_only(1)._database(1) as connection:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DROP TABLE ads.category_gmv")

    class WrongSource(DemoClient):
        data_source_id = "untrusted-demo-source"

        def open_read_only(self, timeout):
            pytest.fail("Evidence for the wrong data source must be blocked before opening a connection.")

    catalog = load_catalog()
    result = QueryService(catalog, WrongSource()).query({"metric": "category_gmv", "business_date": "2026-07-03"})
    assert result.status == QueryStatus.PERMISSION_DENIED
    assert result.error.code == "execution_data_source_mismatch"
    with pytest.raises(ValueError, match="requires SQL evidence"):
        Catalog(catalog.snapshot.model_copy(update={"data_source_id": None}))
