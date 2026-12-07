"""Workspace HTTP and natural-language operations sharing the same services."""

from datetime import date, datetime, timedelta
import re
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.query.hive_client import HiveFailure
from .workspace import RULES, Workspace, asset_name

ASSET = re.compile(r"(?<![a-z_0-9])(?:ods|dim|dwd|dws|ads|spark_ads)[._][a-z_][a-z_0-9]*(?![a-z_0-9])", re.I)
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
WORKFLOW = re.compile(r"(?:工作流|调度)实例\s*#?\s*(\d{1,10})")
TASK = re.compile(r"任务实例\s*#?\s*(\d{1,10})")


class QualityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    table: str = Field(max_length=100)
    date: date


def mount_workspace(app, current_agent, store, runtime, scheduler, query_slot):
    def workspace():
        return Workspace(current_agent(), store, runtime)

    def get_data(action, *args, **options):
        try:
            return action(*args, **options)
        except LookupError as error:
            raise HTTPException(404, str(error)) from None
        except PermissionError as error:
            raise HTTPException(403, str(error)) from None
        except HiveFailure as error:
            code = {"permission_denied": 403, "timeout": 504}.get(error.status.value, 503)
            raise HTTPException(code, f"Hive 查询状态 {error.status.value}") from None
        except (ValueError, TypeError, RuntimeError, OSError):
            raise HTTPException(503, "当前无法验证实际数据或服务状态。") from None

    def scheduler_call(method, *args):
        if scheduler is None:
            raise HTTPException(503, "隔离 DolphinScheduler 只读接口未配置或不可用。")
        return get_data(getattr(scheduler, method), *args)

    @app.get("/api/workspace/assets")
    def assets():
        return get_data(workspace().index)

    @app.get("/api/workspace/assets/{table}")
    def asset(table: str):
        return get_data(workspace().detail, table)

    @app.get("/api/workspace/assets/{table}/preview")
    async def preview(table: str, date: date, limit: int = Query(default=20, ge=1, le=50)):
        page = workspace()
        asset = get_data(page.table, table)
        async with query_slot:
            return await run_in_threadpool(get_data, page.read, asset, date, limit)

    @app.get("/api/workspace/quality")
    def quality_reports(table: str | None = None, check_id: str | None = None):
        page = workspace()
        name = get_data(page.table, table).name if table else None
        return {"records": store.quality_checks(page.source_id, name, check_id=check_id), "rules": RULES}

    @app.post("/api/workspace/quality")
    async def quality_check(body: QualityRequest):
        page = workspace()
        async with query_slot:
            result = await run_in_threadpool(get_data, page.quality, body.table, body.date)
        return {**result, "rule_labels": RULES}

    @app.get("/api/workspace/scheduler")
    def workflows():
        return scheduler_call("list")

    @app.get("/api/workspace/scheduler/workflows/{code}")
    def definition(code: int):
        return scheduler_call("definition", code)

    @app.get("/api/workspace/scheduler/instances/{identifier}")
    def instance(identifier: int):
        return scheduler_call("instance", identifier)

    @app.get("/api/workspace/scheduler/instances/{identifier}/tasks/{task_id}/log")
    def logs(identifier: int, task_id: int, offset: int = Query(default=0, ge=0, le=10000)):
        return scheduler_call("log", identifier, task_id, offset)


def workspace_intent(question, context):
    if re.search(r"为什么.{0,16}(没|未|迟)|没(有)?更新|未更新", question) and re.search(r"DAU|日活", question, re.I):
        return "diagnose"
    if WORKFLOW.search(question) or TASK.search(question) or re.search(r"工作流.*(状态|完成|失败)|调度.*日志", question):
        return "scheduler"
    if re.search(r"质检|数据质量|质量检查|检查", question) and (context or ASSET.search(question)):
        return "quality"
    if context and re.search(r"字段|表结构|上游|下游|血缘|这个表", question):
        return "asset"
    return None


def asset_link(table):
    return {"label": table, "href": "/workspace/assets/" + table}


def scheduler_link(identifier):
    return {"label": f"工作流实例 #{identifier}", "href": f"/workspace/scheduler?instance={identifier}"}


def execute_workspace(agent, service, scheduler, run_id, question, context, intent):
    """Typed workspace actions recorded with the existing SQLite/SSE step lifecycle."""

    def step(name, arguments, operation):
        def execute(_step_id):
            status, detail = operation()
            return status, {"outcome": status, **detail}
        return agent._step(run_id, name, execute, inputs={"arguments": arguments})

    def clarify(text):
        return "clarification", {"answer": text}

    def scheduler_step(identifier=None):
        if not scheduler:
            return "unsupported", {"answer": "隔离 DolphinScheduler 只读接口未配置。"}
        if identifier is None:
            listed = scheduler.list()
            matches = [item for item in listed["workflows"] if item["name"].casefold() in question.casefold()]
            if len(matches) == 1:
                history = scheduler.definition(matches[0]["code"])["instances"]
                if history:
                    return scheduler_step(max(history, key=lambda item: item["id"])["id"])
            return "clarification", {"answer": "请给出工作流名称或实例 ID。", "scheduler_source": listed["source"],
                                     "links": [{"label": "打开任务调度", "href": "/workspace/scheduler"}]}
        current = scheduler.instance(identifier)
        return "success", {"answer": f"工作流实例 #{identifier} 的实际状态为 {current['state']}。",
                           "links": [scheduler_link(identifier)], "workflow": current}

    def log_step(identifier, task):
        item = scheduler.log(identifier, task["id"])
        memo = ("任务来源检查报告上游未完成，请先核对目标业务日的发布与完成回执。" if task.get("error") and
                re.search(r"missing partition|producer has not completed", task["error"]) else
                "请先定位日志中的实际错误及节点输入。当前证据限于这次隔离工作流。")
        failure = task["state"] in {"FAILURE", "KILL"}
        return "success", {"answer": f"任务 {task['name']}（#{task['id']}）状态 {task['state']}。" + (memo if failure else ""),
                           "links": [scheduler_link(identifier), *(asset_link(table) for table in task["inputs"])],
                           "task": task, "log": item}

    status = "execution_error"
    try:
        if intent in {"quality", "asset", "diagnose"}:
            named = [asset_name(service.catalog, name) for name in ASSET.findall(question)]
            if len(named) > 1 or named and named[0] is None:
                detail = step("workspace_asset", {}, lambda: clarify("请指定一个已登记的资产。"))
                return
            selected = ("ads.user_activity" if service.catalog.snapshot.activity_publication == "scheduled" else "ads.dau")
            requested = selected if intent == "diagnose" else (named[0].name if named else context)
            if not requested:
                detail = step("workspace_asset", {}, lambda: clarify("请指定一个已登记的资产。"))
                return
            asset = service.table(requested)

            def describe():
                partitions = service.publications(asset)
                return "success", {"answer": f"{asset.name} · {asset.grain}。", "links": [asset_link(asset.name)],
                                   "asset": asset.name, "latest_partition": partitions[0] if partitions else None,
                                   "schema": [col.model_dump() for col in asset.columns]}

            detail = step("workspace_asset", {"table": asset.name}, describe)
            if intent == "quality":
                explicit = DAY.search(question)
                latest = detail["latest_partition"]
                if not explicit and "最近" not in question and "最新" not in question and "昨天" not in question:
                    detail = step("workspace_quality", {"table": asset.name}, lambda: clarify("请指定业务日期，或明确检查最新分区。"))
                    return
                if not explicit and not latest and "昨天" not in question:
                    detail = step("workspace_quality", {}, lambda: clarify("该资产暂无可定位的分区。"))
                    return
                day = (date.fromisoformat(explicit.group()) if explicit else
                       (datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)) if "昨天" in question else
                       date.fromisoformat(latest["date"]))

                def check():
                    report = service.quality(asset.name, day, run_id=run_id)
                    counts = next((rule["actual"] for rule in report["rules"] if rule["id"] == "row_count"), None)
                    answer = report.get("message") or f"{asset.name} {day} 的检查状态为 {report['status']}。"
                    if counts is not None:
                        answer += f" 已核对行数 {counts}。"
                    outcome = {"blocked": "blocked", "failed": "check_failed",
                               "execution_error": "execution_error"}.get(report["status"], "success")
                    return outcome, {
                        "answer": answer, "report": report, "links": [asset_link(asset.name), {
                            "label": "打开质量报告", "href": f"/workspace/quality?check_id={report['check_id']}",
                        }]}

                detail = step("workspace_quality", {"table": asset.name, "date": day.isoformat()}, check)
            if intent == "diagnose":
                explicit = DAY.search(question)
                if not explicit and "昨天" not in question:
                    detail = step("workspace_workflow", {}, lambda: clarify("请提供待排查的业务日期。"))
                    return
                day = (date.fromisoformat(explicit.group()) if explicit else
                       datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1))

                def diagnose():
                    date_key = day.isoformat()
                    visible = any(item["date"] == date_key for item in service.publications(asset))
                    if not scheduler or asset.name != "ads.user_activity":
                        return "unsupported", {"answer": "此资产暂无可核对的隔离调度绑定。", "links": [asset_link(asset.name)]}
                    current = scheduler.definition(scheduler.activity_definition)
                    matching = [item for item in current["instances"] if item["business_date"] == date_key]
                    latest = max(matching, key=lambda item: item["id"], default=None)
                    state = (f"工作流实例 #{latest['id']} 状态为 {latest['state']}。" if latest else
                             "已读实例中没有该业务日的运行证据，当前无法确认原因。")
                    return "success", {"answer": f"{asset.name} 在 {day} 的登记发布{'可见' if visible else '缺失'}。"
                                                 f" 日程状态 {current['scheduleReleaseState'] or '未登记'}。{state}",
                                       "instance": latest, "workflow_code": current["code"], "publication_visible": visible,
                                       "links": [asset_link(asset.name), {"label": "相关工作流", "href": f"/workspace/scheduler?workflow={current['code']}"}]}

                detail = step("workspace_workflow", {"asset": asset.name, "business_date": day.isoformat()}, diagnose)
                instance = detail.get("instance")
                if instance and instance["state"] == "FAILURE":
                    details = step("workspace_workflow", {"instance_id": instance["id"]}, lambda: scheduler_step(instance["id"]))
                    for task in details.get("workflow", {}).get("failed_tasks", [])[:1]:
                        detail = step("workspace_log", {"instance_id": instance["id"], "task_id": task["id"]},
                                      lambda: log_step(instance["id"], task))
        else:
            instance_id = WORKFLOW.search(question)
            task_id = TASK.search(question)
            identifier = int(instance_id[1]) if instance_id else None
            if identifier is None and task_id:
                detail = step("workspace_workflow", {}, lambda: clarify("请一起给出工作流实例 ID 与任务实例 ID。"))
                return
            detail = step("workspace_workflow", {"instance_id": identifier}, lambda: scheduler_step(identifier))
            if detail.get("workflow"):
                identifier = detail["workflow"]["id"]
                tasks = detail["workflow"]["tasks"] if task_id else detail["workflow"]["failed_tasks"]
                tasks = [task for task in tasks if not task_id or task["id"] == int(task_id[1])]
                if tasks and re.search(r"失败|日志|原因", question):
                    task = tasks[0]
                    detail = step("workspace_log", {"instance_id": identifier, "task_id": task["id"]},
                                  lambda: log_step(identifier, task))
    except (ValueError, LookupError, RuntimeError, OSError, PermissionError):
        detail = step("workspace_error", {}, lambda: ("execution_error", {"answer": "当前无法核对实际数据或隔离服务。"}))
    finally:
        if "detail" in locals():
            status = detail["outcome"]
        agent.store.finish_run(run_id, status, detail.get("answer", "") if "detail" in locals() else "")
