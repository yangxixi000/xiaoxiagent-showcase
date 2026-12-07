"""Typed category equality, calendar parsing and stop-before-Hive regressions."""

from datetime import date
from unittest.mock import Mock

import pytest

from app.catalog import Catalog
from fixtures import hive_fixture_catalog
from app.catalog.models import FieldRef
from app.query import ExecutionContext, QueryService, QueryStatus, StructuredQuery, TimeRange, compile_query, plan_query
from app.query.hive_client import HiveClient, HiveFailure, HiveRows, _BeelineReadSession
from app.query.planner import CATEGORY_DIMENSION, CATEGORY_GRAIN, QueryFilter
from app.query.sql_templates import CATEGORY_COLUMNS
from app.warehouse.agent import parse_intent


DAY = date(2026, 7, 3)
WEEKEND = TimeRange(start_date=DAY, end_date=date(2026, 7, 6))


def structured(window=WEEKEND, filters=()):
    return StructuredQuery(
        metric_id="category_gmv", metric_version="v1", dimensions=(CATEGORY_DIMENSION,),
        time_range=window, requested_grain=CATEGORY_GRAIN, filters=filters,
    )


@pytest.mark.parametrize("phrase", ["查分类 11", "商品分类为 11", "只看 category_id 为 11 的数据"])
def test_filter_only_clarification_preserves_category_on_follow_up(phrase):
    catalog = hive_fixture_catalog()
    pending = parse_intent(phrase, catalog)
    assert pending.status == "clarification"
    assert pending.filters == (QueryFilter(field=CATEGORY_DIMENSION, value=11),)
    ready = parse_intent("2026-07-03 商品成交额", catalog, pending)
    assert ready.to_query() == structured(TimeRange.single_day(DAY), pending.filters)


def test_natural_range_includes_end_by_default_and_honors_explicit_exclusion():
    catalog = hive_fixture_catalog()
    question = "查询 2026-07-03 到 2026-07-05，商品分类 11 的成交额。"
    ready = parse_intent(question, catalog)
    assert ready.to_query() == structured(WEEKEND, (QueryFilter(field=CATEGORY_DIMENSION, value=11),))
    exclusive = parse_intent(question.replace("05，", "05（不含结束日），"), catalog).to_query()
    assert exclusive.filters == ready.filters and exclusive.time_range.end_date == date(2026, 7, 5)
    assert parse_intent("按商品分类 2026-07-03 查询成交额", catalog).to_query().filters == ()


@pytest.mark.parametrize("phrase", [
    "分类为十", "category_id > 11", "category_id != 11", "category_id 为 '11'",
    "分类 11.5", "分类 2147483648", "分类 11 或者分类 22", "category_id = 11 OR 1=1",
    "sku_id = 11",
])
def test_unknown_or_unsafe_natural_filter_requires_clarification(phrase):
    catalog = hive_fixture_catalog()
    parsed = parse_intent(f"查询 2026-07-03 按商品分类的成交额，只看 {phrase}", catalog)
    assert parsed.status == "clarification" and parsed.filters == ()


@pytest.mark.parametrize("invalid", ["11", True, 11.0, None, 2**31, -(2**31)-1, "11; DROP TABLE ads.category_gmv"])
def test_forged_category_values_are_rejected_before_hive(invalid):
    hive = Mock(spec=HiveClient)
    condition = QueryFilter.model_construct(field=CATEGORY_DIMENSION, operator="eq", value=invalid)
    result = QueryService(hive_fixture_catalog(), hive).query(structured().model_copy(update={"filters": (condition,)}))
    assert result.status == QueryStatus.VALIDATION_ERROR and result.sql is None
    assert not hive.mock_calls


@pytest.mark.parametrize(("field", "operator", "code"), [
    (FieldRef(table="ads.category_gmv", name="not_registered"), "eq", "unknown_field"),
    (FieldRef(table="ads.category_gmv", name="gmv"), "eq", "filters_unsupported"),
    (FieldRef(table="ads.category_gmv", name="category_id"), "gt", "validation_error"),
    (FieldRef(table="ads.category_gmv", name="category_id"), "eq OR 1=1", "validation_error"),
    (FieldRef.model_construct(table=404, name="category_id"), "eq", "validation_error"),
])
def test_compiler_rejects_unapproved_fields_and_ops_even_in_forged_plan(monkeypatch, field, operator, code):
    catalog = hive_fixture_catalog()
    ready = plan_query(catalog, structured())
    condition = QueryFilter.model_construct(field=field, operator=operator, value=11)
    forged = ready.model_copy(update={"request": ready.request.model_copy(update={"filters": (condition,)})})
    monkeypatch.setattr("app.query.query_service.plan_query", lambda *_: forged)
    hive = Mock(spec=HiveClient)
    result = QueryService(catalog, hive).query(structured())
    assert result.error.code == code and result.sql is None and result.partition_sql is None
    assert not hive.mock_calls


def test_filter_requires_catalog_opt_in_even_on_an_authorized_dimension():
    snapshot = hive_fixture_catalog().snapshot
    metric, = snapshot.metrics
    catalog = Catalog(snapshot.model_copy(update={"metrics": (metric.model_copy(update={"filter_fields": ()}),)}))
    hive = Mock(spec=HiveClient)
    result = QueryService(catalog, hive).query(structured(filters=(QueryFilter(field=CATEGORY_DIMENSION, value=11),)))
    assert result.error.code == "filters_unsupported" and not hive.mock_calls


@pytest.mark.parametrize(("window", "category", "rows", "status"), [
    (TimeRange.single_day(DAY), None, ((22, 12.75, 1, 2, "2026-07-03"),), QueryStatus.SUCCESS),
    (TimeRange.single_day(DAY), 11, ((11, 49.75, 2, 1, "2026-07-03"),), QueryStatus.SUCCESS),
    (WEEKEND, 11, ((11, 49.75, 2, 1, "2026-07-03"), (11, 75.0, 1, 2, "2026-07-05")), QueryStatus.SUCCESS),
    (WEEKEND, 9123456, (), QueryStatus.EMPTY),
])
def test_date_and_category_compile_with_no_reranking_and_keep_empty_state(window, category, rows, status):
    filters = () if category is None else (QueryFilter(field=CATEGORY_DIMENSION, value=category),)
    hive = Mock(spec=HiveClient)
    session = hive.open_read_only.return_value
    session.partition_exists.return_value = True
    session.select_categories.return_value = HiveRows(CATEGORY_COLUMNS, rows)
    result = QueryService(hive_fixture_catalog(), hive).query(structured(window, filters))
    assert result.status == status and result.rows == rows
    assert f"dt >= '{window.start_date}' AND dt < '{window.end_date}'" in result.sql
    if category is None:
        assert "AND category_id =" not in result.sql
    else:
        assert f"AND category_id = {category}" in result.sql
    assert "RANK()" not in result.sql and "gmv_rank" in result.sql and result.sql.endswith("LIMIT 101")


def test_driver_does_not_return_rows_outside_category_filter():
    catalog = hive_fixture_catalog()
    request = structured(filters=(QueryFilter(field=CATEGORY_DIMENSION, value=11),))
    context = ExecutionContext(data_source_id=None, time_range=WEEKEND, catalog_version=catalog.version)
    plan = compile_query(catalog, plan_query(catalog, request), context, 100)
    read = Mock(return_value="category_id\tgmv\torder_cnt\tgmv_rank\tdt\n22\t12.75\t1\t2\t2026-07-03\n")
    with pytest.raises(HiveFailure) as failure:
        _BeelineReadSession(read, "xiaoxi_ro").select_categories(plan, 10)
    assert failure.value.status == QueryStatus.EXECUTION_ERROR
