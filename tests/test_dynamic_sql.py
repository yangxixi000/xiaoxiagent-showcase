"""Verify the approved relational shape, context binding and stop-before-Hive rule."""

from unittest.mock import Mock

import pytest

from fixtures import hive_fixture_catalog
from app.query import ExecutionContext, QueryService, QueryStatus, StructuredQuery, compile_query, plan_query
from app.query.hive_client import HiveClient, HiveFailure, _BeelineReadSession
from app.query.planner import CATEGORY_DATE_DIMENSION, CATEGORY_DIMENSION, CATEGORY_GRAIN
from app.warehouse.agent import parse_intent


WINDOW = {"start_date": "2026-07-03", "end_date": "2026-07-06"}
SELECT_COLUMNS = "category_id\tgmv\torder_cnt\tgmv_rank\tdt"


def structured(**changes):
    return StructuredQuery.model_validate({
        "metric_id": "category_gmv", "metric_version": "v1", "dimensions": (CATEGORY_DIMENSION,),
        "time_range": WINDOW, "requested_grain": CATEGORY_GRAIN,
    } | changes)


def context(catalog, query, **changes):
    return ExecutionContext.model_validate({
        "data_source_id": "isolated-hive", "time_range": query.time_range, "catalog_version": catalog.version,
    } | changes)


def test_multiday_compiler_keeps_daily_category_grain_and_exclusive_end():
    catalog = hive_fixture_catalog()
    request = structured(dimensions=(CATEGORY_DATE_DIMENSION, CATEGORY_DIMENSION))
    plan = plan_query(catalog, request)
    compiled = compile_query(catalog, plan, context(catalog, request), 12)
    assert "WHERE dt >= '2026-07-03' AND dt < '2026-07-06'" in compiled.sql
    assert compiled.sql.endswith("ORDER BY dt ASC, gmv_rank ASC, category_id ASC LIMIT 13")
    assert not any(token in compiled.sql for token in (" JOIN ", " SUM(", " GROUP BY "))
    assert compiled.partition_sql == "SHOW PARTITIONS ads.category_gmv"


@pytest.mark.parametrize("window", [
    {"start_date": "2026-07-06", "end_date": "2026-07-03"},
    {"start_date": "2026-07-03", "end_date": "2026-07-03"},
    {"start_date": "2026-02-30", "end_date": "2026-03-02"},
])
def test_invalid_ranges_never_open_hive(window):
    hive = Mock(spec=HiveClient)
    result = QueryService(hive_fixture_catalog(), hive).query({"time_range": window})
    assert result.status == QueryStatus.VALIDATION_ERROR and not hive.mock_calls


@pytest.mark.parametrize(("overrides", "expected"), [
    ({"fact_table": "ods.order_info"}, "execution_plan_not_authorized"),
    ({"catalog_version": "stale-catalog"}, "execution_context_mismatch"),
    ({"columns": ("unknown_field",)}, "execution_plan_not_authorized"),
    ({"columns": ("gmv; DROP TABLE ads.category_gmv",)}, "execution_plan_not_authorized"),
])
def test_invalid_or_injected_plan_rejected_by_actual_compiler_before_hive(monkeypatch, overrides, expected):
    catalog = hive_fixture_catalog()
    request = structured()
    forged = plan_query(catalog, request).model_copy(update=overrides)
    monkeypatch.setattr("app.query.query_service.plan_query", lambda *args: forged)
    hive = Mock(spec=HiveClient)
    result = QueryService(catalog, hive).query(request)
    assert result.error.code == expected and result.sql is None and not hive.mock_calls




def test_driver_checks_every_requested_day_and_excludes_the_end():
    catalog = hive_fixture_catalog()
    request = structured()
    plan = compile_query(catalog, plan_query(catalog, request), context(catalog, request), 30)
    read = Mock(return_value="partition\ndt=2026-07-03\ndt=2026-07-05\ndt=2026-07-06\n")
    session = _BeelineReadSession(read, "xiaoxi_ro")
    assert not session.partition_exists(plan, 20)
    read.return_value += "dt=2026-07-04\n"
    assert session.partition_exists(plan, 20)
    read.return_value = SELECT_COLUMNS + "\n1\t1.0\t2\t1\t2026-07-06\n"
    with pytest.raises(HiveFailure) as error:
        session.select_categories(plan, 20)
    assert error.value.status == QueryStatus.EXECUTION_ERROR


def test_natural_explicit_range_resolves_but_implicit_date_list_does_not():
    catalog = hive_fixture_catalog()
    intent = parse_intent("按天和商品分类查询 2026-07-03 至 2026-07-06（不含结束日）的成交额", catalog)
    assert intent.to_query().time_range.model_dump(mode="json") == WINDOW
    reverse = parse_intent("按商品分类查询 2026-07-06 至 2026-07-03 的成交额", catalog)
    assert reverse.status == "clarification"


def test_context_values_cannot_be_supplied_with_sql_request():
    hive = Mock(spec=HiveClient)
    result = QueryService(hive_fixture_catalog(), hive).query({
        "time_range": WINDOW, "snapshot_id": "forged", "data_source_id": "fake",
        "catalog_version": "untrusted", "sql": "DROP TABLE ads.category_gmv",
    })
    assert result.status == QueryStatus.VALIDATION_ERROR and not hive.mock_calls
