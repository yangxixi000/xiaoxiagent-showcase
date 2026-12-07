"""Project resource links from recorded tool receipts for both SSE and replay."""

import re

_ASSET = re.compile(r"^(?:ods|dim|dwd|dws|ads|spark_ads)\.[a-z_][a-z_0-9]*$")
_INPUT_KEYS = ("table", "field", "asset", "date", "business_date", "time_range", "metric_id",
               "metric_version", "category_id", "instance_id", "task_id", "filters")


def _asset(value):
    return value if isinstance(value, str) and _ASSET.fullmatch(value) else None


def _positive(value):
    return type(value) is int and value > 0


def step_view(step, detail=None):
    """Only structural fields of actual receipts can supply navigable resource identifiers."""
    facts = detail if detail is not None else step.get("detail") or {}
    name, step_id = step["name"], step["step_id"]
    args = facts.get("arguments") or {}
    plan = facts.get("plan") or {}
    metric = facts.get("metric") or plan.get("metric") or (facts.get("catalog") or {}).get("metric") or {}
    tables = facts.get("tables") or ()
    asset = _asset(facts.get("asset") or facts.get("table") or plan.get("fact_table")
                   or (metric.get("output") or {}).get("table"))
    resources = []

    def add(type_, identifier, tab=None):
        if identifier is not None:
            item = {"type": type_, "id": str(identifier)}
            if tab:
                item["tab"] = tab
            resources.append(item)

    report = facts.get("report") or {}
    log = facts.get("log") or {}
    workflow = facts.get("workflow") or facts.get("instance") or {}
    if name == "workspace_quality" and re.fullmatch(r"[a-f0-9]{32}", report.get("check_id") or ""):
        asset = _asset(report.get("asset"))
        add("quality.check", report["check_id"], "rules")
        if report.get("samples"):
            add("quality.sample", report["check_id"], "samples")
    elif name == "workspace_log" and _positive(log.get("instance_id")) and _positive(log.get("task_id")):
        add("scheduler.log", f"{log['instance_id']}:{log['task_id']}", "log")
    elif name == "workspace_workflow":
        if _positive(workflow.get("id")):
            add("scheduler.instance", workflow["id"], "tasks")
        code = workflow.get("workflowDefinitionCode") or facts.get("workflow_code")
        if _positive(code):
            add("scheduler.workflow", code, "dag")
    elif name in {"workspace_asset", "catalog_lookup"}:
        if not asset and len(tables) == 1:
            asset = _asset(tables[0].get("name"))
        add("asset.table", asset, "fields")
        field = args.get("field")
        if asset and len(tables) == 1 and field and any(
                item.get("name") == field for item in tables[0].get("columns", ())):
            resources.insert(0, {"type": "asset.column", "id": f"{asset}:{field}", "tab": "fields"})
    elif name == "lineage" and facts.get("lineage"):
        add("lineage.graph", asset, "lineage")
        add("query.lineage", step_id, "lineage")
    elif name == "metric_definition" and metric:
        add("query.metric", step_id, "metric")
    elif name in {"plan", "validate"} and plan:
        add("query.plan", step_id, "plan")
    elif name in {"compile", "partition", "hive"}:
        add("query.sql", step_id, "sql")
    elif name == "query" and "rows" in facts and facts.get("status"):
        add("query.result", step_id, "result")
    elif name == "format" and step.get("parent_step_id") and step["status"] in {"success", "empty"}:
        add("query.result", step["parent_step_id"], "result")

    if name in {"catalog", "plan", "validate", "query"}:
        if metric:
            add("query.metric", step_id, "metric")
        if facts.get("lineage") or plan.get("lineage"):
            add("query.lineage", step_id, "lineage")
    if asset:
        add("asset.table", asset, "fields")
    add("run.step", step_id, "step")
    error = facts.get("error")
    refs = [item["evidence"]["evidence_id"] for item in facts.get("evidence") or plan.get("evidence") or ()
            if item.get("evidence", {}).get("evidence_id")]
    if report.get("evidence_run_id"):
        refs.append(report["evidence_run_id"])
    if report.get("check_id"):
        refs.append(report["check_id"])
    status = step["status"]
    return {
        "step_type": name,
        "duration_ms": step["elapsed_ms"],
        "tool_name": facts.get("tool_name") or (name if name in {
            "workspace_asset", "workspace_quality", "workspace_workflow", "workspace_log", "catalog_lookup", "query",
        } else None),
        "resource_type": resources[0]["type"],
        "resource_id": resources[0]["id"],
        "resources": list({(item["type"], item["id"]): item for item in resources}.values()),
        "target_asset": asset,
        "input_summary": {key: args.get(key, facts.get(key)) for key in _INPUT_KEYS
                          if key in args or key in facts},
        "output_summary": facts.get("observation_summary") or facts.get("answer") or facts.get("row_count"),
        "evidence_refs": list(dict.fromkeys(refs)),
        "error_code": facts.get("error_code") or (error.get("code") if isinstance(error, dict) else error)
        or report.get("error"),
        "resource_status": (report.get("status") or (facts.get("task") or {}).get("state")
                            or workflow.get("state")) if status != "running" else None,
    }
