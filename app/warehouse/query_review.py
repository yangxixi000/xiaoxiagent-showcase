"""Persist a review of existing query intent before the user starts execution."""

from time import monotonic

from pydantic import BaseModel, ConfigDict, ValidationError

from app.query.activity import ActivityRequest
from app.query.models import HiveInt, TimeRange
from app.query.planner import CATEGORY_DIMENSION, PlanningError, QueryFilter

WAITING = "waiting_for_input"
READY = "ready_to_execute"


class QueryEdits(BaseModel):
    """Only business dates and the existing category filter may be edited."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    time_range: TimeRange
    category_id: HiveInt | None = None


def apply_edits(agent, intent, edits):
    if intent.status != "ready":
        raise ValueError("请先补全查询。")
    window = edits.time_range
    day = window.start_date if window.day_count == 1 else None
    updates = {"time_range": window, "business_date": day, "range_requested": day is None}
    if "category_id" in edits.model_fields_set:
        metric = agent.catalog.find_metric(intent.metric_id, intent.metric_version)
        if intent.activity_request or not metric or CATEGORY_DIMENSION not in metric.filter_fields:
            raise ValueError("此计划未开放商品分类筛选。")
        updates["filters"] = (() if edits.category_id is None else
                              (QueryFilter(field=CATEGORY_DIMENSION, value=edits.category_id),))
    if intent.activity_request:
        options = intent.activity_request.model_dump()
        updates["activity_request"] = ActivityRequest.model_validate({**options, "time_range": window})
    result = intent.model_copy(update=updates)
    result.to_query()  # Revalidate the existing request model before planning.
    return result


def review_run(agent, run_id, question, intent, *, edits=None):
    def conclude(status, message):
        agent.store.finish_run(run_id, status, message)

    try:
        if edits is not None:
            intent = apply_edits(agent, intent, edits)
        status = WAITING if intent.status == "clarification" else "success" if intent.status == "ready" else intent.status
        agent._step(run_id, "parse", lambda _: (status, {**intent.model_dump(mode="json"), "context_only": False}),
                    inputs={"question": question})
        if intent.status != "ready":
            conclude(status, intent.message or "请补全业务日期、指标或适用条件。")
            return
        agent._step(run_id, "catalog", lambda _: ("success", agent._catalog_details(intent)))

        def preview(step_id):
            compiler_step = None
            started = 0.0

            def plan_built(logical):
                nonlocal compiler_step, started
                context = agent.query_service.execution_context(intent.to_query())
                compiler_step = agent.store.start_step(run_id, "compile", step_id, detail={
                    "table": logical.fact_table, "catalog_version": context.catalog_version,
                    "time_range": context.time_range.model_dump(mode="json"),
                })
                started = monotonic()

            def finish_compiler(status, detail):
                if compiler_step is not None:
                    agent.store.finish_step(run_id, compiler_step, status, (monotonic() - started) * 1000, detail)

            try:
                status, detail = agent._preview(intent, on_planned=plan_built)
            except Exception:
                finish_compiler("execution_error", {"error": "SQL 编译失败。"})
                raise
            finish_compiler(status, {key: detail[key] for key in ("preview_sql", "error", "answer") if key in detail})
            return status, {**detail, "outcome": status}

        detail = agent._step(run_id, "plan", preview)
        status = detail["outcome"]
        conclude(READY if status == "success" else status,
                 "查询计划已校验，请核对参数后执行。" if status == "success" else detail["answer"])
    except (ValidationError, PlanningError, ValueError) as error:
        message = str(error) if isinstance(error, PlanningError) else "请检查编辑后的日期范围和筛选条件。"
        conclude("validation_error", message)
    except Exception:
        conclude("execution_error", "暂时无法生成查询计划，请查看工具过程。")
