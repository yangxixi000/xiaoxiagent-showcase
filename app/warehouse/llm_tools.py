"""Pydantic contracts and handlers for the model-visible warehouse tools."""

from dataclasses import dataclass, field
import re
from typing import Annotated, Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.query.activity import ActivityOptions
from app.query.models import HiveInt, QueryResult, TimeRange
from app.query.planner import QueryPlan

from .agent import Intent, WarehouseAgent
from .tools import inspect_lineage, metadata_details, publication_evidence


Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z_0-9]{0,79}$")]
Version = Annotated[str, StringConstraints(pattern=r"^v[0-9]{1,6}$")]
TableName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z_0-9]{0,79}\.[a-z][a-z_0-9]{0,79}$")]
RunId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
MetricId = Literal["category_gmv", "category_completed_detail_count", "dau", "pv_1d",
                   "active_users_consecutive_nd", "active_users_rolling_nd", "active_users_cumulative_td",
                   "cohort_retention", "cohort_consecutive", "browse_order_funnel"]
QUALIFIED = re.compile(r"(?<![\w.])([a-z][a-z_0-9]*\.[a-z][a-z_0-9]*)(?:\.([a-z][a-z_0-9]*))?", re.I | re.ASCII)


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AssetInput(ToolInput):
    table: TableName | None = None
    field: Identifier | None = None


class MetricInput(ToolInput):
    metric_id: Identifier
    version: Version | None = None


class LineageInput(AssetInput):
    metric_id: Identifier | None = None
    version: Version | None = None


class PlanInput(ToolInput):
    metric_ids: list[MetricId] = Field(min_length=1, max_length=8)
    metric_version: Version
    dimensions: list[Literal["dt", "category_id"]] = Field(min_length=1, max_length=2)
    time_range: TimeRange
    category_id: HiveInt | None
    activity: ActivityOptions | None = None


class ExecuteInput(ToolInput):
    plan_id: RunId


class HistoryInput(ToolInput):
    run_id: RunId | None = None


class Observation(BaseModel):
    status: Literal["success", "empty", "clarification", "unsupported", "validation_error",
                    "partition_missing", "permission_denied", "timeout", "execution_error"]
    source: Literal["system", "catalog", "hive", "history"]
    data: dict


@dataclass
class Turn:
    agent: WarehouseAgent
    run_id: str
    question: str
    intent: Intent
    query_allowed: bool
    parent_result: dict | None
    lookup: Callable[[str], dict | None] | None
    evidence_window: TimeRange | None = None
    plan_requested: bool = False
    plan_ids: set[str] = field(default_factory=set)
    query_attempted: bool = False
    result: dict | None = None
    reusable: dict[tuple[str, str], Observation] = field(default_factory=dict)

    def expected_plan(self) -> dict | None:
        if self.intent.status != "ready":
            return None
        attributes = {
            "metric_ids": [self.intent.metric_id, *(item.metric_id for item in self.intent.companion_metrics)],
            "metric_version": self.intent.metric_version,
            "dimensions": [item.name for item in self.intent.dimensions],
            "time_range": self.intent.time_range.model_dump(mode="json"),
            "category_id": self.intent.filters[0].value if self.intent.filters else None,
        }
        if self.intent.activity_request is not None:
            attributes["activity"] = self.intent.activity_request.activity.model_dump(mode="json")
        return attributes


@dataclass(frozen=True)
class Tool:
    name: str
    step: str
    description: str
    arguments: type[ToolInput]
    handler: Callable
    permission: Literal["catalog_read", "local_plan", "scoped_hive_read", "history_read"]
    source: Literal["catalog", "system", "hive", "history"]

    def schema(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.arguments.model_json_schema(),
        }}


def _error(status, code, message):
    return status, {"error": {"code": code, "message": message}}


def _asset(turn, args):
    catalog = turn.agent.catalog
    mentioned = {(table.lower(), name.lower() if name else None) for table, name in QUALIFIED.findall(turn.question)}
    if mentioned and (args.table, args.field) not in mentioned:
        return None, _error("validation_error", "asset_mismatch", "请按用户指定的表和字段查找。")
    name = args.table
    if name and name.startswith("spark_ads."):
        name = name.replace("spark_ads.", "ads.", 1)
    if name and catalog.get_table(name) is None:
        return None, _error("unsupported", "table_not_registered", f"当前 Catalog 未登记 {args.table}。")
    if args.field and (name is None or catalog.get_column(name, args.field) is None):
        return None, _error("unsupported", "field_not_registered", "当前 Catalog 未登记该字段。")
    return name, None


def _catalog(turn, args, _step_id):
    name, error = _asset(turn, args)
    if error:
        return error
    catalog = turn.agent.catalog
    selected = [catalog.get_table(name)] if name else catalog.snapshot.tables
    return "success", {"tables": [
        {"name": table.name, "layer": table.layer, "grain": table.grain, "partition_keys": list(table.partition_keys),
         "columns": [column.model_dump(mode="json") for column in table.columns
                     if args.field is None or column.name == args.field]}
        for table in selected
    ]}


def _metric(turn, args, _step_id):
    catalog = turn.agent.catalog
    metric = catalog.find_metric(args.metric_id, args.version)
    if not metric or metric.status == "retired":
        return _error("clarification", "metric_unresolved", "请指定 Catalog 已登记的唯一指标及版本。")
    return "success", metadata_details(catalog, (metric,))


def _lineage(turn, args, step_id):
    if args.metric_id and (args.table or args.field) or args.version and not args.metric_id:
        return _error("validation_error", "ambiguous_lineage_subject", "请选择一个指标或一张表（可以带字段）。")
    if args.metric_id:
        if QUALIFIED.search(turn.question):
            return _error("validation_error", "asset_mismatch", "请按用户指定的表和字段查找。")
        status, detail = _metric(turn, args, step_id)
    elif args.table:
        name, error = _asset(turn, args)
        if error:
            return error
        reference = name + ("." + args.field if args.field else "")
        status, detail = inspect_lineage(turn.agent.catalog, reference)
    else:
        return _error("clarification", "lineage_subject_missing", "请指定要追溯的指标、表或字段。")
    if status == "success":
        detail["spark_publications"] = publication_evidence(
            turn.agent.catalog, turn.agent.publication_dir, turn.evidence_window,
            args.metric_id or ("dau" if args.table in {"ads.dau", "spark_ads.dau"} else None),
        )
    return status, detail


def _plan(turn, args, _step_id):
    status, detail = turn.agent._preview(turn.intent)
    if status == "success":
        plan_id = uuid4().hex
        detail["plan_id"] = plan_id
    return status, detail


def _admit_plan(turn, args):
    if turn.intent.status != "ready":
        return _error(turn.intent.status, "query_context_unresolved",
                      turn.intent.message or "请补充指标、日期和商品分类范围。")
    supplied = args.model_dump(mode="json", exclude={"activity"} if args.activity is None else set())
    if supplied != turn.expected_plan():
        return _error("validation_error", "intent_mismatch", "工具参数须与用户本轮需求及已确认的上下文一致。")
    return None


def _admit_execution(turn, args):
    if not turn.query_allowed or args.plan_id not in turn.plan_ids or turn.query_attempted:
        return _error("validation_error", "execution_not_admitted",
                      "只允许执行本轮用户请求中通过校验的查询计划，每轮最多查一次。")
    return None


def _execute(turn, args, step_id):
    catalog = turn.agent._catalog_details(turn.intent)
    status, detail = turn.agent._execute_query(turn.run_id, step_id, turn.intent, catalog)
    detail["catalog"] = catalog
    return status, detail


def _history(turn, args, _step_id):
    record = turn.parent_result
    if args.run_id:
        if args.run_id not in turn.question.lower() or turn.lookup is None:
            return _error("validation_error", "unspecified_run_id", "请提供希望查询的运行 ID。")
        record = turn.lookup(args.run_id)
    if record is None or record.get("data_source_id") != turn.agent.catalog.snapshot.data_source_id:
        return _error("unsupported", "history_not_found", "当前数据源未找到该运行记录。")
    query = next((step["detail"] for step in record["steps"] if step["name"] == "query"), None) or {}
    return "success", {"history_run_id": record["run_id"], "recorded_source": record["data_source_id"],
                       "recorded_status": record["status"], "recorded_query": _query_sample(query)}


def _explain(turn, _args, _step_id):
    if turn.result is None:
        return _error("clarification", "result_unavailable", "本轮尚无查询结果。已完成的历史查询请用历史记录工具。")
    return turn.result["status"], _query_sample(turn.result)


def _query_sample(detail):
    allowed = ("status", "columns", "sql", "truncated", "time_range", "explanation", "error", "elapsed_ms")
    rows = detail.get("rows", [])
    return {**{key: detail[key] for key in allowed if key in detail},
            "row_count": len(rows), "sample_rows": rows[:30], "sample_limited": len(rows) > 30}


def validate_receipt(tool: Tool, status: str, detail: dict) -> None:
    """Validate the payload the model and trace are about to consume."""
    if not isinstance(detail, dict):
        raise ValueError("Expected a tool receipt object")
    if tool.name == "execute_query":
        result = QueryResult.model_validate(detail)
        if result.status != status or bool(result.rows) != (status == "success"):
            raise ValueError("Inconsistent query result status")
        if status in {"success", "empty"} and (not result.columns or
                any(len(row) != len(result.columns) for row in result.rows)):
            raise ValueError("Inconsistent query columns")
    if status != "success":
        return
    if tool.name == "prepare_query":
        QueryPlan.model_validate(detail["plan"])
        if not re.fullmatch(r"[a-f0-9]{32}", detail["plan_id"]):
            raise ValueError("Invalid plan reference")
    if tool.name == "lookup_catalog" and not isinstance(detail.get("tables"), list):
        raise ValueError("Missing Catalog tables")
    if tool.name == "get_lineage" and not isinstance(detail.get("lineage", {}).get("tables"), list):
        raise ValueError("Missing Catalog lineage")


def model_observation(tool: Tool | None, status: str, detail: dict) -> Observation:
    if tool and tool.name == "execute_query" and "rows" in detail:
        data = _query_sample(detail)
    else:
        data = detail
    return Observation(status=status, source=tool.source if tool else "system", data=data)


TOOLS = (
    Tool("lookup_catalog", "catalog_lookup", "读取 Catalog 表或字段。用户给出具体表或字段时传入原名称；不查询 Hive。",
         AssetInput, _catalog, "catalog_read", "catalog"),
    Tool("get_metric_definition", "metric_definition", "读取已登记指标的真实定义、版本、候选状态和 SQL 证据。",
         MetricInput, _metric, "catalog_read", "catalog"),
    Tool("get_lineage", "lineage", "查指标或表/字段的血缘及 SQL 证据；有业务日期时附已核验的 Spark 发布证据。",
         LineageInput, _lineage, "catalog_read", "catalog"),
    Tool("prepare_query", "plan", "按当前对话需求提交完整结构化计划，校验 Catalog、口径、范围和维度；日期结束日不包含。成功返回 plan_id，不访问 Hive。",
         PlanInput, _plan, "local_plan", "system"),
    Tool("execute_query", "query", "仅用本轮 prepare_query 返回的 plan_id 执行受控 Hive SELECT。用户只要求预览时不要调用。",
         ExecuteInput, _execute, "scoped_hive_read", "hive"),
    Tool("get_run_history", "history", "读取本会话最近的实际查询，或用户明确给出的同数据源 run_id。",
         HistoryInput, _history, "history_read", "history"),
    Tool("inspect_result", "explain", "读取本轮 Hive 返回和核验事实，用于回答用户关于本次结果的含义。历史结果使用 get_run_history。",
         ToolInput, _explain, "scoped_hive_read", "hive"),
)
REGISTRY = {tool.name: tool for tool in TOOLS}
