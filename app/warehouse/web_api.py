"""Independent local FastAPI entry point for the warehouse workbench."""

import asyncio
import json
import re
from collections import Counter
from datetime import date
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.catalog import Catalog, load_catalog
from app.catalog.models import DEMO_SOURCE
from app.query import QueryService
from app.query.sql_templates import PARALLEL_SOURCE

from .agent import Intent, WarehouseAgent
from .llm_agent import FunctionCallingAgent, WarehouseModel, _NEW_TOPIC, _route, is_new_topic, parse_query_turn
from .query_review import READY, QueryEdits, review_run
from .run_store import RunStore
from .scheduled_catalog import with_activity_schedule
from .tools import lineage_dialogue_subject
from .workspace import Workspace, asset_name
from .workspace_api import execute_workspace, mount_workspace, workspace_intent


ROOT = Path(__file__).resolve().parents[2]
RunId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=500)
    follow_up_to: RunId | None = None
    context_table: str | None = Field(default=None, max_length=100)
    review_query: bool = False
    conversational: bool = False
    confirm_review: bool = False
    edits: QueryEdits | None = None

    @model_validator(mode="after")
    def review_contract(self):
        if self.confirm_review and (self.review_query or not self.follow_up_to or self.edits):
            raise ValueError("确认执行必须引用已审核的预览记录。")
        if self.edits and (not self.review_query or not self.follow_up_to):
            raise ValueError("修改参数必须引用预览记录并重新审核。")
        return self


def catalog_overview(catalog: Catalog, *, isolated_lab: bool) -> dict:
    snapshot = catalog.snapshot
    layers = Counter(table.layer for table in snapshot.tables)
    dates = set()
    for table in snapshot.tables:
        if table.partition_keys != ("dt",):
            continue
        for partition in table.observed_partitions:
            key, _, value = partition.partition("=")
            if key == "dt":
                try:
                    dates.add(date.fromisoformat(value))
                except ValueError:
                    continue
    source = {"engine": "HiveServer2", "environment": "isolated_lab" if isolated_lab else "not_configured"}
    if snapshot.data_source_id == DEMO_SOURCE:
        source = {"engine": "SQLite", "environment": "synthetic"}
    return {
        "source": source,
        "table_count": len(snapshot.tables),
        "column_count": sum(len(table.columns) for table in snapshot.tables),
        "metric_count": len(snapshot.metrics),
        "layers": [{"name": name, "table_count": layers[name]} for name in ("ODS", "DWD", "DIM", "DWS", "ADS")
                   if name in layers],
        "partition_range": {"start": min(dates).isoformat(), "end": max(dates).isoformat()} if dates else None,
        "metrics": [{
            "metric_id": metric.metric_id, "name": metric.name, "version": metric.version,
            "status": metric.status, "definition": metric.definition, "output_table": metric.output.table,
            "family": metric.family, "window_type": metric.window_type,
            "category_filter": any(field.name == "category_id" for field in metric.filter_fields),
        } for metric in snapshot.metrics],
    }


def spark_workflow_details(directory: Path) -> dict:
    workflow = json.loads((directory / "scheduler.json").read_text())
    result = {"project_code": workflow["project_code"], "workflows": []}
    for name in ("success", "failure"):
        instance = workflow[name]
        tasks = []
        for task in instance["tasks"]:
            run_id = task.get("run_id", "")
            if not re.fullmatch(r"[a-f0-9]{32}", run_id):
                continue
            run = json.loads((directory / f"{run_id}.json").read_text())
            if run["run_id"] != run_id or run["stage"] != task["name"] or run["exit_code"] != task["exit_code"]:
                raise ValueError("Spark run did not match the scheduler task")
            tasks.append({**task, "started_at": run["started_at"], "finished_at": run["finished_at"],
                          "spark": run.get("spark"), "outputs": run.get("outputs", [])})
        result["workflows"].append({**instance, "tasks": tasks})
    return result


def create_app(store: RunStore, agent: WarehouseAgent, *, isolated_lab: bool = False,
               spark_runs: Path | None = None, parallel_catalog: Path | None = None,
               historical_db: Path | None = None, model: WarehouseModel | None = None, activity_scheduled: bool = False,
               scheduler=None) -> FastAPI:
    active: set[asyncio.Task] = set()
    query_slot = asyncio.Semaphore(1)
    archive = RunStore(historical_db, read_only=True) if historical_db is not None else None

    def current_agent() -> WarehouseAgent:
        if parallel_catalog is None:
            return agent
        try:
            catalog = load_catalog(parallel_catalog)
            if catalog.snapshot.data_source_id != PARALLEL_SOURCE or any(
                source.kind != "spark_job" for source in catalog.snapshot.sources
            ):
                raise ValueError("Unexpected parallel Catalog provenance")
            if activity_scheduled:
                catalog = with_activity_schedule(catalog, parallel_catalog.parent.parent)
        except (OSError, ValueError):
            raise HTTPException(503, "无法核对 Spark 并行仓目录。") from None
        original = agent.query_service
        return WarehouseAgent(catalog, QueryService(catalog, original.client, original.policy), store,
                              publication_dir=parallel_catalog.parent / "active")

    @asynccontextmanager
    async def lifespan(_app):
        store.initialize()
        yield
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        if model is not None:
            await model.close()

    app = FastAPI(title="Xiaoxi Data Workspace", lifespan=lifespan)
    runtime = parallel_catalog.parent.parent if parallel_catalog else spark_runs
    mount_workspace(app, current_agent, store, runtime, scheduler, query_slot)

    @app.get("/", include_in_schema=False)
    def page():
        return FileResponse(ROOT / "web" / "warehouse.html")

    @app.get("/workspace/{section}", include_in_schema=False)
    def workspace_page(section: str):
        if section not in {"assets", "quality", "scheduler", "agent"}:
            raise HTTPException(404, "该工作台页面不存在。")
        return page()

    @app.get("/workspace/assets/{table}", include_in_schema=False)
    def table_page(table: str):
        if asset_name(current_agent().catalog, table) is None:
            raise HTTPException(404, "当前目录未登记此表。")
        return page()

    @app.get("/workspace.js", include_in_schema=False)
    def workspace_script():
        return FileResponse(ROOT / "web" / "workspace.js", media_type="text/javascript")

    @app.get("/workspace.css", include_in_schema=False)
    def workspace_styles():
        return FileResponse(ROOT / "web" / "workspace.css", media_type="text/css")

    @app.get("/execution-workspace.js", include_in_schema=False)
    def execution_workspace_script():
        return FileResponse(ROOT / "web" / "execution_workspace.js", media_type="text/javascript")

    @app.get("/query-ui.js", include_in_schema=False)
    def query_ui_script():
        return FileResponse(ROOT / "web" / "query_ui.js", media_type="text/javascript")

    @app.get("/warehouse.js", include_in_schema=False)
    def script():
        return FileResponse(ROOT / "web" / "warehouse.js", media_type="text/javascript")

    @app.get("/warehouse.css", include_in_schema=False)
    def styles():
        return FileResponse(ROOT / "web" / "warehouse.css", media_type="text/css")

    @app.get("/api/evaluation/capabilities")
    def evaluation_capabilities():
        return {"trace_version": 2, "model_enabled": model is not None}

    @app.get("/api/catalog/overview")
    def overview():
        catalog = current_agent().catalog
        details = catalog_overview(catalog, isolated_lab=isolated_lab)
        if catalog.snapshot.data_source_id:
            details["source"]["data_source_id"] = catalog.snapshot.data_source_id
        if spark_runs is not None:
            details["source"].update(environment="spark_lab", processing_engine="Spark")
        if parallel_catalog is not None:
            details["source"].update(environment="spark_parallel", processing_engine="Spark")
            for metric in details["metrics"]:
                metric["output_table"] = metric["output_table"].replace("ads.", "spark_ads.", 1)
                if activity_scheduled and (metric["metric_id"] == "dau" or metric["output_table"] == "spark_ads.user_activity"):
                    metric["output_table"] = "spark_ads.user_activity_scheduled"
            if activity_scheduled:
                details["source"]["activity_publication"] = "scheduled"
        return details

    @app.get("/api/spark/workflows")
    def spark_workflows():
        if spark_runs is None:
            raise HTTPException(404, "未启用 Spark 隔离实验室。")
        try:
            return spark_workflow_details(spark_runs)
        except (OSError, KeyError, ValueError):
            raise HTTPException(503, "当前无法核对 Spark 工作流记录。") from None

    def load_run(run_id: str) -> tuple[dict, RunStore]:
        card = store.get(run_id)
        if card is not None:
            return card, store
        if archive is not None and archive.path.is_file():
            history = archive.get(run_id)
            if history is not None:
                return history, archive
        raise HTTPException(404, "找不到该运行记录。")

    def optional_run(run_id: str) -> dict | None:
        try:
            return load_run(run_id)[0]
        except HTTPException as error:
            if error.status_code != 404:
                raise
            return None

    @app.post("/api/runs", status_code=202)
    async def create_run(body: Question):
        selected = current_agent()
        source = selected.catalog.snapshot.data_source_id or getattr(selected.query_service.client, "data_source_id", None)
        chosen_asset = asset_name(selected.catalog, body.context_table)
        if body.context_table and chosen_asset is None:
            raise HTTPException(404, "工作台上下文必须引用已登记表。")
        context = chosen_asset.name if chosen_asset else None
        previous = None
        reviewed = None
        parent_result = None
        history = []
        awaiting_lineage = False
        previous_table = None
        if body.follow_up_to:
            parent, parent_store = load_run(body.follow_up_to)
            if parent_store is not store or parent["status"] == "running":
                raise HTTPException(409, "请等待本轮完成，或另起问题。")
            if parent.get("data_source_id") != source and (parallel_catalog is not None or parent.get("data_source_id") is not None):
                raise HTTPException(409, "原问题属于其他数据源，请另起查询。")
            parsed = next((step["detail"] for step in parent["steps"] if step["name"] == "parse" and step["detail"]), None)
            if parsed and "status" in parsed:
                previous = Intent.model_validate(parsed)
                awaiting_lineage = parent["status"] == "clarification" and parsed.get("lineage_dialogue", False)
            previous_lineage = next((step.get("target_asset") for step in reversed(parent["steps"])
                                     if step["name"] == "lineage" and step["status"] == "success"), None)
            previous_table = previous_lineage
            if body.confirm_review or body.edits:
                if parent["status"] != READY or previous is None or previous.status != "ready":
                    raise HTTPException(409, "请先生成并校验查询计划。")
                plan_step = next((step["detail"] for step in parent["steps"] if step["name"] == "plan"), None)
                if body.confirm_review:
                    context_version = (plan_step or {}).get("execution_context", {}).get("catalog_version")
                    if selected.catalog.version != context_version:
                        raise HTTPException(409, "数据目录已变更，请重新预览。")
                    reviewed = previous
            history = parent_store.conversation(parent["run_id"])
            if model is not None:
                # Display the complete chain, but only use history since the last explicit topic change.
                boundary = max((i for i, item in enumerate(history) if is_new_topic(item["question"])), default=0)
                history = history[boundary:]
            for prior in reversed(history):
                if prior["status"] not in {"success", "empty", "partition_missing"}:
                    continue
                if prior.get("data_source_id") != parent.get("data_source_id"):
                    break
                earlier = parent if prior["run_id"] == parent["run_id"] else parent_store.get(prior["run_id"])
                if any(step["name"] == "query" for step in earlier["steps"]):
                    parent_result = earlier
                    break
        raw_question = parent["question"] if body.confirm_review or body.edits else body.question
        question = model.redact_question(raw_question) if model is not None else raw_question
        lineage_subject = None
        lineage_context = previous
        if body.conversational and not body.review_query and not reviewed and not body.edits:
            if not previous_table and parent_result:
                query_step = next((step for step in parent_result["steps"] if step["name"] == "query"), {})
                receipt = query_step.get("detail") or {}
                metric = (receipt.get("catalog") or {}).get("metric") or {}
                previous_table = (metric.get("output") or {}).get("table") or query_step.get("target_asset")
            old_table = asset_name(selected.catalog, previous_table)
            reset = _NEW_TOPIC.match(question)
            if reset:
                lineage_context = None
            lineage_subject = lineage_dialogue_subject(
                selected.catalog, question[reset.end():] if reset else question,
                awaiting_subject=awaiting_lineage and not reset, context_table=context,
                previous_table=old_table.name if old_table and not reset else None,
            )
        operation = None if reviewed or body.edits or lineage_subject is not None else workspace_intent(question, context)
        review = None
        if body.review_query and not operation:
            reset = _NEW_TOPIC.match(question)
            subject = question[reset.end():] if reset else question
            route = _route(subject)
            if body.edits:
                review = previous
            elif "query" in route.tools:
                review = parse_query_turn(route, subject, selected.catalog, None if reset else previous)
        run_id = store.start_run(question, body.follow_up_to, data_source_id=source)
        if reviewed is not None:
            selected._step(run_id, "review_confirmed", lambda _: ("success", {
                "preview_run_id": parent["run_id"], "catalog_version": context_version,
            }))

        async def execute_workspace_run():
            async with query_slot:
                await asyncio.to_thread(execute_workspace, selected, Workspace(selected, store, runtime),
                                        scheduler, run_id, question, context, operation)

        if lineage_subject is not None:
            execution = asyncio.to_thread(selected.execute_lineage_dialogue, run_id, lineage_subject, lineage_context)
        elif operation:
            execution = execute_workspace_run()
        elif review is not None:
            execution = asyncio.to_thread(review_run, selected, run_id, question, review, edits=body.edits)
        elif model is not None:
            execution = FunctionCallingAgent(selected, model, query_slot).execute(
                run_id, question, previous, parent_result=parent_result, lookup=optional_run, history=history,
                reviewed_intent=reviewed, conversational=body.conversational,
            )
        else:
            execution = asyncio.to_thread(selected.execute, run_id, question, previous,
                                          parent_result=parent_result, lookup=optional_run, reviewed_intent=reviewed)
        task = asyncio.create_task(execution)
        active.add(task)
        task.add_done_callback(active.discard)
        return {"run_id": run_id, "status": "running"}

    @app.get("/api/runs/{run_id}")
    def run_details(run_id: RunId):
        return load_run(run_id)[0]

    @app.get("/api/runs/{run_id}/conversation")
    def conversation(run_id: RunId):
        _, recorded_store = load_run(run_id)
        return {"turns": recorded_store.conversation(run_id)}

    @app.get("/api/runs/{run_id}/events")
    async def stream(run_id: RunId, last_event_id: Annotated[int, Header(ge=0, le=2**63 - 1)] = 0):
        _, recorded_store = load_run(run_id)

        async def events():
            after = last_event_id
            idle_polls = 0
            while True:
                records, finished = await asyncio.to_thread(recorded_store.event_page, run_id, after)
                for event in records:
                    after = event["event_id"]
                    yield f"id: {after}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                if finished:
                    return
                idle_polls = 0 if records else idle_polls + 1
                if idle_polls == 40:
                    yield ": keep-alive\n\n"
                    idle_polls = 0
                await asyncio.sleep(0.25)

        return StreamingResponse(events(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
        })

    return app
