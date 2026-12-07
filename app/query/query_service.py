"""Query a single catalog metric using an explicitly injected Hive connection."""

from collections.abc import Callable
from time import monotonic
from typing import Any

from pydantic import ValidationError

from app.catalog import Catalog

from .activity import ActivityRequest, ActivitySQL
from .hive_client import HiveClient, HiveFailure, remaining_timeout
from .models import ExecutionContext, QueryError, QueryPolicy, QueryRequest, QueryResult, QueryStatus
from .planner import (
    CATEGORY_DIMENSION, CATEGORY_GRAIN, DAU_DATE_DIMENSION, DAU_GRAIN, PlanningError, StructuredQuery, plan_query,
)
from .sql_compiler import compile_query
from .sql_templates import DAU_METRIC, DauPlan


ERRORS = {
    QueryStatus.PERMISSION_DENIED: "只读身份、授权范围或目录证据未通过检查。",
    QueryStatus.VALIDATION_ERROR: "请输入已登记的指标与 YYYY-MM-DD 日期。",
    QueryStatus.TIMEOUT: "查询超过设置的时间预算。",
    QueryStatus.EXECUTION_ERROR: "数据源连接、查询或结果解析失败。",
}


class QueryService:
    def __init__(self, catalog: Catalog, client: HiveClient | None = None, policy: QueryPolicy | None = None):
        self.catalog = catalog
        self.client = client
        self.policy = policy if policy is not None else QueryPolicy()

    def execution_context(self, request: StructuredQuery | ActivityRequest) -> ExecutionContext:
        return ExecutionContext(
            data_source_id=getattr(self.client, "data_source_id", None) or (
                self.catalog.snapshot.data_source_id if self.client is None else None
            ),
            time_range=request.time_range, snapshot_id=None, catalog_version=self.catalog.version,
        )

    def prepare(self, request: StructuredQuery | ActivityRequest, context: ExecutionContext, *, on_planned=None):
        """Apply the same logical and compiler checks for preview and execution."""
        logical = plan_query(self.catalog, request)
        if on_planned is not None:
            on_planned(logical)
        return logical, compile_query(self.catalog, logical, context, self.policy.max_rows)

    def query(
        self, request: QueryRequest | StructuredQuery | ActivityRequest | dict[str, Any], *,
        on_phase: Callable[[str, str, dict], None] | None = None,
    ) -> QueryResult:
        started = monotonic()
        metadata = {}
        phase = None
        validation: dict[str, Any] = {}

        def advance(next_phase: str, *, started_detail: dict | None = None, completed: dict | None = None) -> None:
            nonlocal phase
            if on_phase is not None:
                if phase is not None:
                    on_phase(phase, "success", completed or {})
                on_phase(next_phase, "running", started_detail or {})
            phase = next_phase

        def result(
            status: QueryStatus, *, phase_detail: dict | None = None, planning_error: PlanningError | None = None, **data,
        ) -> QueryResult:
            message = str(planning_error) if planning_error else ERRORS.get(status)
            code = planning_error.code if planning_error else status.value
            outcome = QueryResult(
                status=status, elapsed_ms=round((monotonic() - started) * 1000, 3),
                error=QueryError(code=code, message=message) if message else None,
                **metadata, **data,
            )
            if on_phase is not None and phase is not None:
                detail = dict(validation if phase == "validate" else {})
                detail.update(phase_detail or {})
                if outcome.error is not None:
                    detail["error"] = outcome.error.model_dump(mode="json")
                if phase == "partition" and outcome.partition_sql:
                    detail["partition_sql"] = outcome.partition_sql
                elif phase == "hive" and outcome.sql:
                    detail["sql"] = outcome.sql
                on_phase(phase, status.value, detail)
            return outcome

        advance("validate")
        try:
            if isinstance(request, ActivityRequest):
                structured = ActivityRequest.model_validate(request)
            elif isinstance(request, StructuredQuery):
                structured = StructuredQuery.model_validate(request)
            else:
                legacy = QueryRequest.model_validate(request)
                candidates = self.catalog.find_metrics(legacy.metric)
                if len(candidates) != 1:
                    raise PlanningError("metric_selection_required", "请指定唯一登记的指标和版本。")
                metric = candidates[0]
                is_dau = metric.metric_id == DAU_METRIC
                structured = StructuredQuery(
                    metric_id=metric.metric_id, metric_version=metric.version, dimensions=(DAU_DATE_DIMENSION if is_dau else CATEGORY_DIMENSION,),
                    time_range=legacy.window,
                    requested_grain=DAU_GRAIN if is_dau else CATEGORY_GRAIN,
                )
            window = structured.time_range
            metadata["time_range"] = window
            metadata["business_date"] = window.start_date if window.day_count == 1 else None
            context = self.execution_context(structured)
            validation["execution_context"] = context.model_dump(mode="json")
            logical, plan = self.prepare(structured, context)
        except ValidationError:
            return result(QueryStatus.VALIDATION_ERROR)
        except PlanningError as error:
            return result(error.status, planning_error=error)

        metric = logical.metric
        metadata.update(metric_id=metric.metric_id, metric_version=metric.version, metric_status=metric.status)
        validation.update(table=plan.table, columns=list(plan.columns), plan=logical.model_dump(mode="json"))
        if self.client is None:
            return result(QueryStatus.PERMISSION_DENIED)

        deadline = started + self.policy.timeout_seconds
        try:
            session = self.client.open_read_only(remaining_timeout(deadline))
            date_inputs = {"time_range": window.model_dump(mode="json")}
            if window.day_count == 1:
                date_inputs["business_date"] = window.start_date.isoformat()
            validation["read_only_verified"] = True
            user = getattr(session, "verified_user", None)
            if user:
                validation["verified_user"] = user
            advance("partition", started_detail={
                **date_inputs, "prepared_sql": plan.partition_sql,
            }, completed=validation)
            timeout = remaining_timeout(deadline)
            metadata["partition_sql"] = plan.partition_sql
            if not session.partition_exists(plan, timeout):
                return result(QueryStatus.PARTITION_MISSING, phase_detail={"partition_exists": False})

            advance("hive", started_detail={
                **date_inputs, "prepared_sql": plan.sql,
            }, completed={"partition_sql": plan.partition_sql, "partition_exists": True})
            timeout = remaining_timeout(deadline)
            metadata["sql"] = plan.sql
            if isinstance(plan, ActivitySQL):
                batch = session.select_activity(plan, timeout)
            elif isinstance(plan, DauPlan):
                batch = session.select_dau(plan, timeout)
            else:
                batch = session.select_categories(plan, timeout)
            hive_detail = {"sql": plan.sql}
            if batch.query_id:
                hive_detail["query_id"] = batch.query_id
            advance("format", completed=hive_detail)
            if batch.columns != plan.columns or isinstance(plan, DauPlan) and len(batch.rows) > 1:
                return result(QueryStatus.EXECUTION_ERROR)
            rows = batch.rows[:plan.max_rows]
            return result(
                QueryStatus.SUCCESS if rows else QueryStatus.EMPTY,
                phase_detail={"columns": list(batch.columns), "row_count": len(rows),
                              "truncated": len(batch.rows) > plan.max_rows},
                columns=batch.columns, rows=rows,
                truncated=len(batch.rows) > plan.max_rows, query_id=batch.query_id,
            )
        except HiveFailure as exc:
            return result(exc.status)
        except TimeoutError:
            return result(QueryStatus.TIMEOUT)
        except Exception:
            return result(QueryStatus.EXECUTION_ERROR)
