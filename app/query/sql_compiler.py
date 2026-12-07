"""Compile a catalog plan into the only SELECT shape accepted by the Hive adapter."""

from datetime import date, datetime, timezone

from app.catalog import Catalog
from app.catalog.models import DEMO_SOURCE, VerificationScope

from .activity import ActivityRequest, ActivitySQL
from .models import ExecutionContext
from .planner import (
    CATEGORY_DIMENSION, CATEGORY_DIMENSIONS, CATEGORY_GRAIN, CATEGORY_SCOPE, DAU_GRAIN,
    PlanningError, QueryPlan, plan_activity, _denied, _join_issue, category_filter_value, selected_measure_proofs,
)
from .sql_templates import (
    CATEGORY_COLUMNS, CATEGORY_TABLE, DAU_COLUMNS, DAU_METRIC, DAU_TABLE, PARALLEL_SOURCE, CategoryPlan, DauPlan,
)


def compile_query(
    catalog: Catalog, plan: QueryPlan, context: ExecutionContext, max_rows: int, *, as_of: datetime | None = None,
) -> CategoryPlan | DauPlan | ActivitySQL:
    if (plan.catalog_version != context.catalog_version or context.catalog_version != catalog.version
            or context.time_range != plan.request.time_range):
        raise _denied("execution_context_mismatch", "执行上下文与当前目录或已校验日期范围不一致。")
    bound_source = catalog.snapshot.data_source_id
    if (plan.data_source_id != bound_source
            or (bound_source is not None or context.data_source_id == PARALLEL_SOURCE)
            and context.data_source_id != bound_source):
        raise _denied("execution_data_source_mismatch", "查询计划、目录与实际数据源不匹配。")

    request = plan.request
    if isinstance(request, ActivityRequest):
        if plan != plan_activity(catalog, request):
            raise _denied("execution_plan_not_authorized", "活跃分析计划与可信 Catalog 重新规划的结果不一致。")
        table = catalog.get_table(plan.fact_table)
        scheduled = catalog.snapshot.activity_publication == "scheduled"
        days = tuple(sorted(date.fromisoformat(item.removeprefix("dt=")) for item in table.observed_partitions))
        return ActivitySQL(request=request, observation_start=days[0] if days else request.time_range.start_date,
                           max_rows=max_rows, scheduled=scheduled, verified_days=days if scheduled else ())
    is_dau = request.metric_id == DAU_METRIC
    table, columns, grain = (DAU_TABLE, DAU_COLUMNS, DAU_GRAIN) if is_dau else (
        CATEGORY_TABLE, CATEGORY_COLUMNS, CATEGORY_GRAIN,
    )
    if (
        plan.fact_table != table or plan.columns != columns
        or plan.fact_grain != grain or sorted(request.requested_grain) != sorted(grain)
    ):
        raise _denied("execution_plan_not_authorized", "执行计划的指标、表、字段或粒度超出允许范围。")
    proofs = selected_measure_proofs(catalog, request)
    if (plan.metric, *plan.companion_metrics) != tuple(item for item, _, _ in proofs):
        raise _denied("execution_plan_not_authorized", "执行计划的指标版本与当前目录不匹配。")

    if is_dau:
        if bound_source != PARALLEL_SOURCE or plan.joins or catalog.snapshot.activity_publication == "scheduled":
            raise _denied("execution_plan_not_authorized", "DAU 仅允许隔离 Spark 发布视图的单表查询。")
        return DauPlan(time_range=context.time_range)

    if plan.joins:
        registered = catalog.get_join_relationships()
        if any(join not in registered for join in plan.joins):
            raise _denied("join_not_registered", "执行计划引用了未登记的关联。")
        if not context.data_source_id or not context.snapshot_id:
            raise _denied("join_snapshot_unavailable", "后端未取得真实快照标识与数据源，无法执行关联。")
        window = context.time_range
        scope = VerificationScope(data_source=context.data_source_id, snapshot_id=context.snapshot_id,
                                  start_date=window.start_date, end_date=window.last_day)
        now = as_of if as_of is not None else datetime.now(timezone.utc)
        for join in plan.joins:
            issue = _join_issue(catalog, join, CATEGORY_SCOPE, scope, now)
            if issue is not None:
                raise issue
        raise _denied("join_compilation_disabled", "当前 SQL 编译器只执行单表查询。")

    dims = set(request.dimensions)
    if CATEGORY_DIMENSION not in dims or not dims.issubset(CATEGORY_DIMENSIONS) or len(dims) != len(request.dimensions):
        raise PlanningError("dimension_unsupported", "该指标仅支持业务日期及商品分类粒度。")
    category_id = category_filter_value(catalog, plan.metric, request.filters)
    return CategoryPlan(time_range=context.time_range, columns=plan.columns, max_rows=max_rows,
                        category_id=category_id, ads_schema="spark_ads" if bound_source == PARALLEL_SOURCE else "ads",
                        sqlite_demo=bound_source == DEMO_SOURCE)
