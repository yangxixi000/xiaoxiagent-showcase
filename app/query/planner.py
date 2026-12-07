"""Validate a warehouse request before the fixed Hive SQL template can run."""

from collections import deque
from collections.abc import Collection
from datetime import datetime, timezone
from typing import Literal

from pydantic import Field

from app.catalog import Catalog
from app.catalog.models import (
    FieldRef, JoinRelationship, LocatedEvidence, Metric, MetricLineage, Record, VerificationScope,
)

from .activity import (
    ACTIVITY_COLUMNS, ACTIVITY_GRAIN, ACTIVITY_SCHEMA, ACTIVITY_TABLE, ActivityRequest,
)
from .models import HiveInt, QueryStatus, TimeRange
from .sql_templates import (
    CATEGORY_COLUMNS, CATEGORY_MEASURE_COLUMNS, CATEGORY_TABLE, DAU_COLUMNS, DAU_METRIC, DAU_TABLE,
    category_schema_matches, dau_schema_matches,
)


DAU_DATE_DIMENSION = FieldRef(table=DAU_TABLE, name="dt")
DAU_GRAIN = ("dt",)
DAU_SCOPE = frozenset(FieldRef(table=DAU_TABLE, name=column) for column in DAU_COLUMNS)

CATEGORY_DIMENSION = FieldRef(table=CATEGORY_TABLE, name="category_id")
CATEGORY_GRAIN = ("dt", "category_id")
CATEGORY_DATE_DIMENSION = FieldRef(table=CATEGORY_TABLE, name="dt")
CATEGORY_DIMENSIONS = frozenset((CATEGORY_DIMENSION, CATEGORY_DATE_DIMENSION))
CATEGORY_VERSION = "v1"
CATEGORY_SCOPE = frozenset(FieldRef(table=CATEGORY_TABLE, name=column) for column in CATEGORY_COLUMNS)


class QueryFilter(Record, revalidate_instances="always"):
    field: FieldRef
    operator: Literal["eq"] = "eq"
    value: HiveInt


class MetricSelection(Record):
    metric_id: str = Field(min_length=1)
    version: str = Field(min_length=1)


class StructuredQuery(Record, revalidate_instances="always"):
    metric_id: str = Field(min_length=1)
    metric_version: str = Field(min_length=1)
    dimensions: tuple[FieldRef, ...] = Field(min_length=1)
    time_range: TimeRange
    filters: tuple[QueryFilter, ...] = ()
    companion_metrics: tuple[MetricSelection, ...] = Field(default=(), max_length=1)
    requested_grain: tuple[str, ...] = Field(min_length=1)


class QueryPlan(Record):
    catalog_version: str
    data_source_id: str | None = None
    request: StructuredQuery | ActivityRequest
    metric: Metric
    companion_metrics: tuple[Metric, ...] = ()
    fact_table: str
    fact_grain: tuple[str, ...]
    columns: tuple[str, ...]
    joins: tuple[JoinRelationship, ...]
    upstream_joins: tuple[JoinRelationship, ...]
    lineage: MetricLineage
    evidence: tuple[LocatedEvidence, ...]
    warnings: tuple[str, ...]
    metric_windows: dict[str, str] | None = None


class PlanningError(ValueError):
    def __init__(self, code: str, message: str, *, status: QueryStatus = QueryStatus.VALIDATION_ERROR):
        super().__init__(message)
        self.code = code
        self.status = status


def _denied(code: str, message: str) -> PlanningError:
    return PlanningError(code, message, status=QueryStatus.PERMISSION_DENIED)


def dimension_path(
    catalog: Catalog, fact: str, dimension: FieldRef, allowed: Collection[FieldRef],
    *, scope: VerificationScope | None = None, as_of: datetime | None = None,
) -> tuple[JoinRelationship, ...]:
    """Resolve a directed path only when each hop can be shown to avoid duplicating left-side rows."""
    if catalog.get_column(dimension.table, dimension.name) is None:
        raise _denied("unknown_field", f"目录中没有字段 {dimension.table}.{dimension.name}。")
    if dimension not in allowed:
        raise _denied("field_not_authorized", f"字段 {dimension.table}.{dimension.name} 未在查询授权范围内。")
    if fact == dimension.table:
        return ()

    now = as_of if as_of is not None else datetime.now(timezone.utc)
    pending = deque([(fact, frozenset((fact,)), (), None)])
    path = None
    blocked = None
    while pending:
        table, visited, steps, reason = pending.popleft()
        for join in catalog.get_join_relationships(table):
            target = join.target_table
            if target in visited:
                continue
            issue = reason or _join_issue(catalog, join, allowed, scope, now)
            extended = (*steps, join)
            if target != dimension.table:
                pending.append((target, visited | {target}, extended, issue))
            elif issue is not None:
                blocked = blocked or issue
            elif path is not None:
                raise _denied("join_ambiguous", "存在多条已登记的关联路径，需要明确选择。")
            else:
                path = extended
    if path is not None:
        return path
    if blocked is not None:
        raise blocked
    raise _denied("join_not_registered", f"目录中没有从 {fact} 到 {dimension.table} 的定向关联。")


def _join_issue(
    catalog: Catalog, join: JoinRelationship, allowed: Collection[FieldRef],
    scope: VerificationScope | None, as_of: datetime,
) -> PlanningError | None:
    if any(field not in allowed for field in (*join.source_keys, *join.target_keys)):
        return _denied("join_key_not_authorized", f"关联 {join.relation_id} 包含未授权的关联键。")
    if join.status != "verified":
        return _denied("join_not_verified", f"关联 {join.relation_id} 缺少已核验的 SQL 证据。")
    if join.cardinality in {"one_to_many", "many_to_many"}:
        return _denied("join_fanout", f"关联 {join.relation_id} 可能放大成交额，已阻止查询。")
    if scope is not None:
        return _scoped_join_issue(catalog, join, scope, as_of)
    if catalog.get_relationship_verifications(join.relation_id):
        return _denied("join_verification_scope_required", f"关联 {join.relation_id} 需要可信的快照范围。")
    uniqueness = catalog.get_join_uniqueness_evidence(join)
    key = set(join.target_keys)
    if join.cardinality not in {"many_to_one", "one_to_one"} or not any(
        item.source.kind == "scheduler_job" and set(item.evidence.unique_key) == key for item in uniqueness
    ):
        return _denied("join_uniqueness_unproven", f"关联 {join.relation_id} 缺少目标键唯一性证据。")
    return None


def _scoped_join_issue(
    catalog: Catalog, join: JoinRelationship, scope: VerificationScope, as_of: datetime,
) -> PlanningError | None:
    item = catalog.latest_relationship_verification(join.relation_id, scope, as_of)
    if item is None or scope.snapshot_id is None or item.conclusion == "unavailable":
        return _denied("join_verification_missing", f"关联 {join.relation_id} 缺少匹配当前数据源、日期和快照的实测证据。")
    if item.valid_until is None or item.valid_until <= as_of:
        return _denied("join_verification_expired", f"关联 {join.relation_id} 的证据已过期。")
    if item.conclusion == "failed":
        return _denied("join_verification_failed", f"关联 {join.relation_id} 未通过当前快照的基数与完整性检查。")
    if not catalog.replay_artifacts_match(item):
        return _denied("join_verification_artifact_invalid", f"关联 {join.relation_id} 的快照或执行 SQL 缺失或校验失败。")
    return None


def category_filter_value(catalog: Catalog, metric: Metric, filters: tuple[QueryFilter, ...]) -> int | None:
    """Validate the sole v1 filter against both Catalog and the application allowlist."""
    if not filters:
        return None
    if len(filters) != 1:
        raise PlanningError("filters_unsupported", "一次查询只能指定一个商品分类编号。")
    item = QueryFilter.model_validate(filters[0])
    column = catalog.get_column(item.field.table, item.field.name)
    if column is None:
        raise _denied("unknown_field", "筛选字段在当前目录中不存在。")
    if item.field not in CATEGORY_SCOPE:
        raise _denied("field_not_authorized", "筛选字段不在查询授权范围内。")
    if item.field != CATEGORY_DIMENSION or item.field not in metric.filter_fields:
        raise PlanningError("filters_unsupported", "当前仅支持已登记的商品分类编号等值筛选。")
    if column.hive_type != "int":
        raise _denied("filter_type_mismatch", "商品分类编号字段的 Hive 类型不符合筛选约定。")
    return item.value


def measure_proof(catalog: Catalog, metric_id: str, version: str) -> tuple[Metric, MetricLineage, tuple[LocatedEvidence, ...]]:
    metric = catalog.find_metric(metric_id, version)
    if metric is None or metric.metric_id != metric_id:
        raise PlanningError("metric_version_unavailable", "指标和版本未登记、已停用或无法唯一确定。")
    is_dau = metric.metric_id == DAU_METRIC
    if not (is_dau or metric.metric_id in CATEGORY_MEASURE_COLUMNS) or metric.version != CATEGORY_VERSION:
        raise PlanningError("template_unavailable", "当前没有可执行的模板支持该指标版本。")
    schema_matches = dau_schema_matches if is_dau else category_schema_matches
    if not schema_matches(catalog, metric):
        raise _denied("fact_schema_mismatch", "指标目标表、分区或字段与允许的查询模板不一致。")
    fact = catalog.get_table(metric.output.table)
    metric_grain = tuple(part.strip() for part in metric.grain.split("×"))
    grain = DAU_GRAIN if is_dau else CATEGORY_GRAIN
    dimensions = {DAU_DATE_DIMENSION} if is_dau else CATEGORY_DIMENSIONS
    if (fact.grain_status != "verified" or fact.grain_keys != grain or metric_grain != fact.grain_keys
            or set(metric.dimensions) != dimensions):
        raise _denied("fact_grain_unverified", "指标与事实表的粒度不匹配，或事实表粒度缺少核验证据。")
    lineage = catalog.get_metric_lineage(metric.metric_id, metric.version)
    evidence = catalog.get_evidence(metric.metric_id, metric.version)
    if not any(edge.status == "verified" and edge.target == metric.output for edge in lineage.fields) or not any(
        item.source.kind in catalog.verified_sql_kinds for item in evidence
    ):
        raise _denied("metric_evidence_missing", "指标缺少已核验的字段血缘或 SQL 证据。")
    return metric, lineage, evidence


def selected_measure_proofs(catalog: Catalog, request: StructuredQuery):
    selectors = [(request.metric_id, request.metric_version),
                 *((item.metric_id, item.version) for item in request.companion_metrics)]
    if len({metric_id for metric_id, _ in selectors}) != len(selectors):
        raise PlanningError("duplicate_metric", "请为每个指标指定唯一版本。")
    proofs = tuple(measure_proof(catalog, *selector) for selector in selectors)
    if any(metric.metric_id == DAU_METRIC for metric, _, _ in proofs):
        if len(proofs) != 1:
            raise PlanningError("dau_companion_unsupported", "DAU 只支持单独查询。")
        admit_dau_request(catalog, request)
    else:
        for metric, _, _ in proofs:
            category_filter_value(catalog, metric, request.filters)
    return proofs


def admit_dau_request(catalog: Catalog, request: StructuredQuery) -> None:
    fields = (*request.dimensions, *(item.field for item in request.filters))
    for field in fields:
        if catalog.get_column(field.table, field.name) is None:
            raise _denied("unknown_field", "DAU 请求引用未知字段。")
        if field not in DAU_SCOPE:
            raise _denied("field_not_authorized", "DAU 请求字段不在授权范围内。")
    if request.time_range.day_count != 1 or request.requested_grain != DAU_GRAIN:
        raise PlanningError("dau_single_day", "DAU 仅接受单个业务日期。")
    if request.dimensions != (DAU_DATE_DIMENSION,) or request.filters:
        raise PlanningError("dau_dimensions_unsupported", "DAU 只支持业务日期，且无其他过滤条件。")


def plan_activity(catalog: Catalog, request: ActivityRequest) -> QueryPlan:
    from .sql_templates import PARALLEL_SOURCE

    request = ActivityRequest.model_validate(request)
    table = catalog.get_table(ACTIVITY_TABLE)
    if (catalog.snapshot.data_source_id != PARALLEL_SOURCE or table is None or
            table.grain_status != "verified" or table.grain_keys != ACTIVITY_GRAIN or table.partition_keys != ("dt",)
            or tuple((column.name, column.hive_type) for column in table.columns) != ACTIVITY_SCHEMA):
        raise _denied("activity_scope_unverified", "隔离活跃分析资产、字段或粒度未通过 Catalog 校验。")
    metrics = tuple(catalog.find_metric(metric, request.metric_version) for metric in request.metric_ids)
    if any(item is None or item.family != "user_activity" or
           (item.output.table, item.output.name) != (("ads.dau", "dau") if item.metric_id == "dau" else
                                                      (ACTIVITY_TABLE, "value")) for item in metrics):
        raise _denied("activity_metric_unverified", "有指标未登记于活跃指标族，或输出字段超出允许范围。")
    evidence = catalog.get_evidence(ACTIVITY_TABLE + ".value.pv_1d") or catalog.get_evidence(ACTIVITY_TABLE + ".value")
    lineage = MetricLineage(tables=catalog.get_table_lineage(ACTIVITY_TABLE),
                            fields=tuple(dict.fromkeys(edge for id_ in request.metric_ids for column in ACTIVITY_COLUMNS
                                for edge in catalog.get_field_lineage(ACTIVITY_TABLE, column, metric_id=id_))))
    if ((not table.observed_partitions and catalog.snapshot.activity_publication != "scheduled") or not evidence or not any(item.source.kind == "spark_job" for item in evidence)
            or not any(edge.status == "verified" and edge.target.name == "value" for edge in lineage.fields)):
        raise _denied("activity_receipt_missing", "该活跃分析快照缺少已核验的 Spark 发布或字段血缘。")
    return QueryPlan(catalog_version=catalog.version, data_source_id=catalog.snapshot.data_source_id,
                     request=request, metric=metrics[0], companion_metrics=metrics[1:], fact_table=ACTIVITY_TABLE,
                     fact_grain=ACTIVITY_GRAIN, columns=ACTIVITY_COLUMNS, joins=(), upstream_joins=(), lineage=lineage, evidence=evidence,
                     warnings=("候选口径。活跃分群以隔离快照首次观察为界。",), metric_windows=request.window_type)


def plan_query(
    catalog: Catalog, request: StructuredQuery | ActivityRequest, *, scope: VerificationScope | None = None,
    as_of: datetime | None = None,
) -> QueryPlan:
    """Build a logical plan against the registered ADS scope."""
    if isinstance(request, ActivityRequest):
        return plan_activity(catalog, request)
    window = request.time_range
    if scope is not None and (scope.start_date != window.start_date or scope.end_date != window.last_day):
        raise _denied("join_verification_scope_mismatch", "关系验证日期与查询日期不一致。")
    if request.metric_id == DAU_METRIC and catalog.snapshot.activity_publication == "scheduled":
        if (request.metric_version != "v1" or window.day_count != 1 or request.dimensions != (DAU_DATE_DIMENSION,)
                or request.requested_grain != DAU_GRAIN or request.filters or request.companion_metrics):
            raise PlanningError("dau_scope_unsupported", "DAU 只支持已登记版本的单日全站查询。")
        return plan_activity(catalog, ActivityRequest(metric_ids=(DAU_METRIC,), metric_version="v1",
                                                      time_range=window))
    proofs = selected_measure_proofs(catalog, request)
    metric = proofs[0][0]
    fact = catalog.get_table(metric.output.table)
    if sorted(request.requested_grain) != sorted(fact.grain_keys):
        raise PlanningError("requested_grain_mismatch", "请求粒度与现有 ADS 粒度不一致。")

    now = as_of if as_of is not None else datetime.now(timezone.utc)
    is_dau = metric.metric_id == DAU_METRIC
    joins = ()
    if not is_dau:
        joins = tuple(join for dim in request.dimensions
                      for join in dimension_path(catalog, fact.name, dim, CATEGORY_SCOPE, scope=scope, as_of=now))
        if (CATEGORY_DIMENSION not in request.dimensions or len(request.dimensions) != len(set(request.dimensions))
                or not set(request.dimensions).issubset(CATEGORY_DIMENSIONS) or joins):
            raise PlanningError("dimension_unsupported", "该指标仅支持业务日期及商品分类粒度。")
    def unique(items):
        return tuple(dict.fromkeys(items))

    lineage = MetricLineage(tables=unique(edge for _, flow, _ in proofs for edge in flow.tables),
                            fields=unique(edge for _, flow, _ in proofs for edge in flow.fields))
    evidence = unique(item for _, _, located in proofs for item in located)
    upstream = {edge.source for edge in lineage.tables if edge.status == "verified"}
    upstream_joins = tuple(join for join in catalog.get_join_relationships() if join.source_table in upstream)
    warnings = []
    if any(item.status == "candidate" for item, _, _ in proofs):
        warnings.append("指标口径尚未审批（candidate），结果按当前已登记的 ADS 口径展示。")
    if any(join.cardinality == "unknown" for join in upstream_joins):
        warnings.append("上游维表键唯一性缺少全局保证。此查询读取现成 ADS，未增加 JOIN。")
    return QueryPlan(
        catalog_version=catalog.version, data_source_id=catalog.snapshot.data_source_id,
        request=request, metric=metric, fact_table=fact.name, fact_grain=fact.grain_keys, columns=DAU_COLUMNS if is_dau else CATEGORY_COLUMNS,
        companion_metrics=tuple(item for item, _, _ in proofs[1:]),
        joins=joins, upstream_joins=upstream_joins, lineage=lineage, evidence=evidence, warnings=tuple(warnings),
    )
