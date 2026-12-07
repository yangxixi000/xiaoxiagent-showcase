from datetime import date
from pathlib import Path
import subprocess

import pytest
from pydantic import ValidationError

from app.catalog import Catalog
from fixtures import hive_fixture_catalog
from app.catalog.models import CatalogSnapshot
from app.query import BeelineHiveClient, BeelineSettings, QueryPolicy, QueryService, QueryStatus
from app.query.hive_client import AUTH_SETTINGS, HiveFailure, HiveRows
from app.query.sql_templates import CATEGORY_COLUMNS, CategoryPlan


REQUEST = {"metric": "商品分类成交额", "business_date": "2026-07-03"}
ROW = (20, 341.75, 4, 1, "2026-07-03")
SELECT = (
    "SELECT category_id, gmv, order_cnt, gmv_rank, dt FROM ads.category_gmv "
    "WHERE dt >= '2026-07-03' AND dt < '2026-07-04' ORDER BY dt ASC, gmv_rank ASC, category_id ASC LIMIT 101"
)
PARTITIONS = "SHOW PARTITIONS ads.category_gmv PARTITION (dt='2026-07-03')"


class FakeHive:
    def __init__(self, *, exists=True, rows=(ROW,), failure=None, columns=CATEGORY_COLUMNS):
        self.exists = exists
        self.batch = HiveRows(columns, tuple(rows), "hive_test_query")
        self.failure = failure
        self.calls = []

    def open_read_only(self, timeout):
        assert timeout > 0
        self.calls.append("authorization")
        return self

    def partition_exists(self, plan, timeout):
        assert timeout > 0
        self.calls.append(plan.partition_sql)
        return self.exists

    def select_categories(self, plan, timeout):
        assert timeout > 0
        self.calls.append(plan.sql)
        if self.failure is not None:
            raise self.failure
        return self.batch


@pytest.fixture(scope="module")
def catalog():
    return hive_fixture_catalog()


def test_catalog_metric_generates_a_single_bounded_select(catalog):
    hive = FakeHive()
    result = QueryService(catalog, hive).query(REQUEST)
    assert result.status == QueryStatus.SUCCESS
    assert (result.metric_id, result.metric_version, result.metric_status) == ("category_gmv", "v1", "candidate")
    assert result.business_date == date(2026, 7, 3)
    assert hive.calls == ["authorization", PARTITIONS, SELECT]
    assert result.partition_sql == PARTITIONS
    assert result.sql == SELECT
    assert result.columns == CATEGORY_COLUMNS
    assert result.rows == (ROW,)
    assert result.query_id == "hive_test_query"
    assert result.elapsed_ms >= 0
    assert result.error is None


@pytest.mark.parametrize("value", ["2026-7-03", "2026-02-30", "2026-07-03\n", "20260703", 20260703])
def test_invalid_dates_fail_before_driver(catalog, value):
    hive = FakeHive()
    result = QueryService(catalog, hive).query(REQUEST | {"business_date": value})
    assert result.status == QueryStatus.VALIDATION_ERROR and not hive.calls


@pytest.mark.parametrize("extra", [
    {"business_date": "2026-07-03'; DROP TABLE ads.category_gmv;--"},
    {"metric": "dwd.order_detail"},
    {"table": "dwd.order_detail"},
    {"columns": ["phone"]},
    {"sql": "SELECT * FROM dwd.order_detail"},
])
def test_caller_cannot_inject_sql_or_override_asset_scope(catalog, extra):
    hive = FakeHive()
    result = QueryService(catalog, hive).query(REQUEST | extra)
    assert result.status == QueryStatus.VALIDATION_ERROR
    assert result.sql is None and hive.calls == []


@pytest.mark.parametrize("asset", ["missing_table", "missing_field", "foreign_metric_target"])
def test_incomplete_or_reassigned_catalog_scope_is_denied(catalog, asset):
    data = catalog.snapshot.model_dump(mode="json")
    if asset == "missing_field":
        # A real Catalog snapshot can omit an output field not used by this metric's definition.
        table = next(row for row in data["tables"] if row["name"] == "ads.category_gmv")
        table["columns"] = [column for column in table["columns"] if column["name"] != "order_cnt"]
        data["field_lineage"] = [edge for edge in data["field_lineage"] if edge["target"]["name"] != "order_cnt"]
    else:
        metric = data["metrics"][0]
        metric["output"] = {"table": "dwd.order_detail", "name": "order_price"}
        if asset == "missing_table":
            data["tables"] = [row for row in data["tables"] if row["name"] != "ads.category_gmv"]
            data["table_lineage"] = [edge for edge in data["table_lineage"] if edge["target"] != "ads.category_gmv"]
            data["field_lineage"] = [edge for edge in data["field_lineage"] if edge["target"]["table"] != "ads.category_gmv"]
            metric["dimensions"] = []
            metric["filter_fields"] = []
    reduced = Catalog(CatalogSnapshot.model_validate(data))
    hive = FakeHive()
    assert QueryService(reduced, hive).query(REQUEST).status == QueryStatus.PERMISSION_DENIED
    assert hive.calls == []


def test_missing_partition_is_different_from_empty_rows(catalog):
    hive = FakeHive(exists=False)
    missing = QueryService(catalog, hive).query(REQUEST)
    assert missing.status == QueryStatus.PARTITION_MISSING
    assert missing.sql is None
    assert hive.calls == ["authorization", PARTITIONS]
    empty = QueryService(catalog, FakeHive(rows=())).query(REQUEST)
    assert empty.status == QueryStatus.EMPTY
    assert empty.columns == CATEGORY_COLUMNS and empty.rows == ()
    assert empty.sql == SELECT


def test_limit_checks_one_extra_row_without_returning_it(catalog):
    hive = FakeHive(rows=(ROW, ROW, ROW))
    result = QueryService(catalog, hive, QueryPolicy(max_rows=2)).query(REQUEST)
    assert result.sql.endswith("LIMIT 3")
    assert len(result.rows) == 2
    assert result.truncated is True


@pytest.mark.parametrize(("error", "status"), [
    (RuntimeError("secret-db-password"), QueryStatus.EXECUTION_ERROR),
    (TimeoutError("secret-db-password"), QueryStatus.TIMEOUT),
    (HiveFailure(QueryStatus.PERMISSION_DENIED), QueryStatus.PERMISSION_DENIED),
])
def test_driver_failures_are_distinct_and_sanitized(catalog, error, status):
    result = QueryService(catalog, FakeHive(failure=error)).query(REQUEST)
    assert result.status == status
    assert result.sql == SELECT
    assert result.error.code == status.value
    assert "secret-db-password" not in result.model_dump_json()


def test_no_explicit_client_fails_closed(catalog):
    result = QueryService(catalog).query(REQUEST)
    assert result.status == QueryStatus.PERMISSION_DENIED
    assert result.partition_sql is None and result.sql is None


def beeline_settings(**changes):
    return BeelineSettings.model_validate({
        "executable": Path("test-fixtures/beeline").resolve(), "host": "localhost", "port": 10000,
        "password_file": Path("test-fixtures/dummy.pass").resolve(), "grant_review_ref": "unit-test",
        "tls": False,
    } | changes)


@pytest.mark.parametrize("changes", [
    {"username": "hive"}, {"grant_review_ref": ""}, {"host": "remote.test"},
    {"host": "localhost;auth=noSasl"}, {"password_file": Path("relative-secret")},
])
def test_connection_settings_refuse_unsafe_identities_and_uris(changes):
    with pytest.raises(ValidationError):
        beeline_settings(**changes)


def beeline_subprocess(monkeypatch, *, settings=None, identity="xiaoxi_ro", select_output=None):
    actual = {key: allowed[0] for key, allowed in AUTH_SETTINGS.items()} if settings is None else settings
    results = {
        **{f"SET {key}": f"{key}={value}\n" for key, value in actual.items()},
        "SELECT current_user() AS query_identity": f"query_identity\n{identity}\n",
        PARTITIONS: "partition\ndt=2026-07-03\n",
        SELECT: ("\t".join(CATEGORY_COLUMNS) + "\nNULL\t341.75\t4\t1\t2026-07-03\n"
                 if select_output is None else select_output),
    }
    received = []

    def run(args, **options):
        assert args[args.index("-n") + 1] == "xiaoxi_ro"
        assert args.count("-e") == 1
        assert options["timeout"] > 0
        assert options["stdin"] == subprocess.DEVNULL
        assert options.get("shell", False) is False
        assert "-w" in args and "-p" not in args
        sql = args[-1]
        received.append(sql)
        return subprocess.CompletedProcess(args, 0, results[sql], "")

    monkeypatch.setattr("app.query.hive_client.subprocess.run", run)
    return received


def test_beeline_adapter_checks_settings_then_parses_actual_wire_shape(catalog, monkeypatch):
    calls = beeline_subprocess(monkeypatch)
    result = QueryService(catalog, BeelineHiveClient(beeline_settings())).query(REQUEST)
    assert result.status == QueryStatus.SUCCESS
    assert result.rows == ((None, 341.75, 4, 1, "2026-07-03"),)
    assert result.query_id is None
    assert calls[-2:] == [PARTITIONS, SELECT]


@pytest.mark.parametrize(("changed", "identity"), [
    ({"hive.security.authorization.enabled": "false"}, "xiaoxi_ro"),
    ({"hive.server2.authentication": "NONE"}, "xiaoxi_ro"),
    ({}, "hive"),
])
def test_beeline_denies_disabled_authorization_or_wrong_identity(catalog, monkeypatch, changed, identity):
    settings = {key: allowed[0] for key, allowed in AUTH_SETTINGS.items()} | changed
    calls = beeline_subprocess(monkeypatch, settings=settings, identity=identity)
    result = QueryService(catalog, BeelineHiveClient(beeline_settings())).query(REQUEST)
    assert result.status == QueryStatus.PERMISSION_DENIED
    assert PARTITIONS not in calls and SELECT not in calls


def test_beeline_timeout_is_reported_without_subprocess_output(catalog, monkeypatch):
    def run(args, **options):
        raise subprocess.TimeoutExpired(args, options["timeout"], stderr="fake-password")

    monkeypatch.setattr("app.query.hive_client.subprocess.run", run)
    result = QueryService(catalog, BeelineHiveClient(beeline_settings())).query(REQUEST)
    assert result.status == QueryStatus.TIMEOUT
    assert result.sql is None
    assert "fake-password" not in result.model_dump_json()


def test_beeline_rejects_a_forged_plan_before_reading_a_partition(monkeypatch):
    calls = beeline_subprocess(monkeypatch)
    session = BeelineHiveClient(beeline_settings()).open_read_only(5)
    forged = CategoryPlan.model_construct(time_range={"start_date": "2026-07-03';DROP TABLE ads.category_gmv",
                                                   "end_date": "2026-07-04"},
                                          columns=CATEGORY_COLUMNS, max_rows=1)
    with pytest.raises(ValidationError):
        session.partition_exists(forged, 5)
    assert PARTITIONS not in calls


@pytest.mark.parametrize(("stderr", "status"), [
    ("ERROR connecting to HiveServer2", QueryStatus.EXECUTION_ERROR),
    ("HiveAccessControlException: Permission denied", QueryStatus.PERMISSION_DENIED),
    ("Query timed out", QueryStatus.TIMEOUT),
])
def test_driver_exit_error_is_classified_without_exposing_diagnostics(catalog, monkeypatch, stderr, status):
    def run(args, **options):
        return subprocess.CompletedProcess(args, 1, "", stderr + " fake-secret-password")

    monkeypatch.setattr("app.query.hive_client.subprocess.run", run)
    result = QueryService(catalog, BeelineHiveClient(beeline_settings())).query(REQUEST)
    assert result.status == status
    assert result.partition_sql is None and result.sql is None
    assert "fake-secret-password" not in result.model_dump_json()


def test_beeline_rejects_unexpected_driver_columns(catalog, monkeypatch):
    beeline_subprocess(monkeypatch, select_output="gmv\tcategory_id\torder_cnt\tgmv_rank\tdt\n")
    result = QueryService(catalog, BeelineHiveClient(beeline_settings())).query(REQUEST)
    assert result.status == QueryStatus.EXECUTION_ERROR
    assert result.rows == ()
