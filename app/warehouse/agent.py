"""Orchestrate the supported natural-language query without accepting free-form SQL."""

import re
from datetime import date, timedelta
from pathlib import Path
from time import monotonic
from typing import Callable, Literal
from unicodedata import normalize

from pydantic import BaseModel, field_validator

from app.catalog import Catalog
from app.catalog.models import FieldRef
from app.query import QueryService, StructuredQuery, TimeRange
from app.query.models import QueryError, QueryStatus
from app.query.planner import (
    CATEGORY_DATE_DIMENSION, CATEGORY_DIMENSION, CATEGORY_GRAIN, DAU_DATE_DIMENSION, DAU_GRAIN,
    MetricSelection, PlanningError, QueryFilter,
)
from app.query.activity import ACTIVITY_DATE, ACTIVITY_GRAIN, ActivityOptions, ActivityRequest
from app.query.sql_templates import CATEGORY_MEASURE_COLUMNS, CATEGORY_METRIC, DAU_METRIC

from .run_store import RunStore
from .activity_intent import activity_intent, recognizes
from .tools import (choose_tools, explain_result, historical_result, inspect_catalog, inspect_lineage, lookup_metrics, metadata_details,
                    publication_evidence)


_DATE = re.compile(r"(?<!\d)(\d{4})(?:[-/](\d{1,2})[-/](\d{1,2})|年(\d{1,2})月(\d{1,2})日?)(?!\d)")
_SHORT_DATE = re.compile(r"(?<![年\d])(\d{1,2})月(\d{1,2})日")
_CATEGORY_RANK = re.compile(r"(按(?:商品)?(?:分类|类别|品类|类目))排一下(?=$|[，,。！!？?])")
_RANGE_SEPARATOR = re.compile(r"\s*(?:到|至|~|—)\s*")
_EXCLUSIVE_MARKER = re.compile(r"\s*(?:\(\s*不含(?:结束日)?\s*\)|不含结束日)")
_CATEGORY = re.compile(r"分类|类别|品类|类目|category[_ ]?id")
_CATEGORY_FILTER = re.compile(
    r"(?<![a-z0-9_])(?:只看|只查|仅看|仅查)?\s*"
    r"(?:(?:商品)?(?:分类|类别|品类|类目)|category_id)\s*(?:为|是|=)?\s*"
    r"(?P<value>[+-]?[0-9]+)(?![a-z0-9_]|\.[0-9])(?:\s*的?\s*(?:数据|结果))?"
)
_RELATIVE_DATE = re.compile(r"今天|昨天|前天|本[周月]|上[周月]|(?:最近|过去|近)\s*[0-9一二三四五六七八九十]+天")
_AMOUNT = re.compile(r"成交额|成交金额|\bgmv\b")
_OUTSIDE = re.compile(
    r"\b(?:select\s|insert\s|drop\s|delete\s|update\s|create\s)|"
    r"(?:按|各|每个|分)\s*(?:商品|订单|用户|买家|sku|品牌|地区|城市)(?!\s*(?:的?\s*(?:分类|类别|品类|类目)))|"
    r"退款|实收|支付金额|销量|转化率|跨日期", re.I,
)
_VERSION = re.compile(r"(?<![a-z0-9_])v[0-9]+(?![a-z0-9_])")
CATEGORY_AND_DATE = (CATEGORY_DATE_DIMENSION, CATEGORY_DIMENSION)
_CLEAR_FILTER = re.compile(r"(?:取消|清除|去掉|移除)(?:商品)?分类筛选|(?:不限|所有|全部)(?:商品)?分类")
_DATE_DIMENSION = re.compile(r"按\s*(?:业务日期|日期|天|日)|逐日|每日|每天")
_AMOUNT_COMPACT = re.compile(r"(?:商品)?(?:成交额|成交金额)|gmv")
_QUERY_WORDS = re.compile(
    r"商品分类|商品类别|商品品类|分类|类别|品类|类目|category_id|categoryid|"
    r"请问|请|帮我|查一下|看一下|统计|查询|只查|仅查|查|看|多少|分别|每个|各|按业务日期|按日期|按天|按日|按|列出|展示|"
    r"业务日期|日期|单日|当天|每天|每日|逐日|日期为|版本|版|为|从|到|至|以及|和|与|及|"
    r"改成|换成|改到|换到|改为|换为|同一天|同一日|这天|那天|继续|沿用|再查|改|换|那|"
    r"[。，、？！？?!,.：:“”‘’（）()：:~—]"
)
_STATUS_TEXT = {
    "success": "已取得受控查询结果。",
    "empty": "查询已执行，当前分区返回零行。",
    "partition_missing": "未登记请求范围内的全部日期分区。",
    "validation_error": "查询参数未通过校验。",
    "permission_denied": "未通过只读身份或查询范围检查。",
    "timeout": "查询超过执行时间预算。",
    "execution_error": "查询执行失败，请查看步骤详情。",
}


def _compact(value: str) -> str:
    return re.sub(r"\s+|的", "", normalize("NFKC", value).casefold())


class Intent(BaseModel):
    status: Literal["ready", "clarification", "unsupported"]
    metric_id: str | None = None
    metric_version: str | None = None
    business_date: date | None = None
    dimension: Literal["category_id", "dt"] | None = None
    dimensions: tuple[FieldRef, ...] = ()
    time_range: TimeRange | None = None
    range_requested: bool = False
    filters: tuple[QueryFilter, ...] = ()
    companion_metrics: tuple[MetricSelection, ...] = ()
    requested_metric_ids: tuple[str, ...] = ()
    unresolved_qualifier: bool = False
    requested_grain: tuple[str, ...] = ()
    amount_requested: bool = False
    message: str | None = None
    clarification_prompt: str | None = None
    activity_request: ActivityRequest | None = None
    activity_metric_ids: tuple[str, ...] = ()
    activity_options: ActivityOptions | None = None

    @field_validator("time_range", mode="before")
    @classmethod
    def restore_legacy_day(cls, value):
        if isinstance(value, dict) and value.get("start_date") is not None and value.get("start_date") == value.get("end_date"):
            return TimeRange.single_day(date.fromisoformat(value["start_date"]))
        return value

    def to_query(self) -> StructuredQuery | ActivityRequest:
        if self.status != "ready":
            raise ValueError("The query needs clarification")
        if self.activity_request is not None:
            return self.activity_request
        return StructuredQuery(
            metric_id=self.metric_id, metric_version=self.metric_version, dimensions=self.dimensions,
            time_range=self.time_range, filters=self.filters, requested_grain=self.requested_grain,
            companion_metrics=self.companion_metrics,
        )


def _expand_follow_up_date(text: str, catalog: Catalog) -> str:
    # Ignore the month/day inside an already complete Chinese date.
    years = {match[1] for table in catalog.snapshot.tables for partition in table.observed_partitions
             if (match := re.fullmatch(r"dt=([0-9]{4})-[0-9]{2}-[0-9]{2}", partition))}
    if len(years) == 1:
        year = next(iter(years))
        return _SHORT_DATE.sub(lambda match: f"{year}-{match[1]}-{match[2]}", text)
    return text


def _business_window(text: str, previous: Intent | None) -> TimeRange | None:
    if _RELATIVE_DATE.search(text):
        return None
    matches = list(_DATE.finditer(text))
    if not matches and previous and (previous.business_date or previous.range_requested):
        return previous.time_range or TimeRange.single_day(previous.business_date)
    try:
        days = []
        for match in matches:
            year, month_a, day_a, month_b, day_b = match.groups()
            days.append(date(int(year), int(month_a or month_b), int(day_a or day_b)))
        if len(days) == 1:
            return TimeRange.single_day(days[0])
        if len(days) == 2 and _RANGE_SEPARATOR.fullmatch(text[matches[0].end():matches[1].start()]):
            if days[1] < days[0]:
                return None
            exclusive = _EXCLUSIVE_MARKER.match(text, matches[1].end())
            end = days[1] if exclusive else days[1] + timedelta(days=1)
            return TimeRange(start_date=days[0], end_date=end)
    except (ValueError, OverflowError):
        return None
    return None


def _take_category_filter(text: str) -> tuple[str, tuple[QueryFilter, ...]]:
    day_tokens = list(_DATE.finditer(text))
    matches = [
        match for match in _CATEGORY_FILTER.finditer(text)
        if not any(match.start("value") < day.end() and match.end("value") > day.start() for day in day_tokens)
    ]
    if not matches:
        return text, ()
    if len(matches) != 1:
        raise ValueError("multiple category IDs")
    match = matches[0]
    condition = QueryFilter(field=CATEGORY_DIMENSION, value=int(match["value"]))
    remaining = text[:match.start()] + " " + text[match.end():]
    return remaining, (condition,)


def _parse_dau(text, catalog, previous, recognized, unsupported_filter) -> Intent:
    window = _business_window(text, previous)
    candidates = catalog.find_metrics(DAU_METRIC)
    versions = set(_VERSION.findall(text))
    candidates = [metric for metric in candidates if not versions or metric.version.casefold() in versions]
    metric = candidates[0] if len(candidates) == 1 and len(versions) <= 1 else None
    unused = _compact(_VERSION.sub("", _RELATIVE_DATE.sub("", _DATE.sub("", text))))
    for label in sorted(recognized, key=len, reverse=True):
        unused = unused.replace(label, "")
    unresolved = unsupported_filter or bool(_QUERY_WORDS.sub("", unused))
    missing = []
    if metric is None:
        missing.append("Catalog 已登记的唯一 DAU 版本")
    day = window.start_date if window and window.day_count == 1 else None
    if day is None:
        missing.append("一个业务日期（YYYY-MM-DD）")
    if unresolved:
        missing.append("DAU 只支持单日全站查询，请移除其他筛选、维度或指标")
    return Intent(
        status="clarification" if missing else "ready", metric_id=DAU_METRIC if metric else None,
        metric_version=metric.version if metric else None, business_date=day,
        time_range=window, dimension="dt", dimensions=(DAU_DATE_DIMENSION,), requested_grain=DAU_GRAIN,
        requested_metric_ids=(DAU_METRIC,), unresolved_qualifier=unresolved,
        message="请确认：" + "、".join(missing) + "。" if missing else None,
        clarification_prompt=("你想查哪一天的日活？请给出完整日期，例如「2026-07-06」。"
                              if day is None and metric is not None and not unresolved else None),
    )


def parse_intent(question: str, catalog: Catalog, previous: Intent | None = None) -> Intent:
    text = normalize("NFKC", question).casefold()
    if _OUTSIDE.search(text):
        base = previous or Intent(status="unsupported")
        return base.model_copy(update={"status": "unsupported", "unresolved_qualifier": True,
                                       "message": "当前查询范围是已登记指标、业务日期和商品分类。"})

    if previous:
        text = _expand_follow_up_date(text, catalog)
    if _SHORT_DATE.search(text):
        return (previous or Intent(status="clarification")).model_copy(update={
            "status": "clarification", "time_range": None, "business_date": None, "activity_request": None,
            "clarification_prompt": "你说的是哪一年的日期？请补上年份，例如「2026-07-03」。",
            "message": "请给出含年份的完整业务日期。",
        })
    text = re.sub(r"(?<=日)吧(?=$|[，,。！!？?])|(?<=\d)吧(?=$|[，,。！!？?])", "", text)

    if catalog.get_table("ads.user_activity") and recognizes(text, previous):
        return activity_intent(text, catalog, previous, _DATE, _business_window, Intent, MetricSelection)

    if _AMOUNT.search(text) or previous and previous.amount_requested and all(
            metric == CATEGORY_METRIC for metric in previous.requested_metric_ids):
        # The existing category SQL already orders each date by GMV rank.
        text = _CATEGORY_RANK.sub(r"\1", text)
    clear_filter = bool(_CLEAR_FILTER.search(text))
    text = _CLEAR_FILTER.sub("", text)
    try:
        text, explicit_filters = _take_category_filter(text)
        if clear_filter and explicit_filters:
            raise ValueError("conflicting category changes")
    except ValueError:
        base = previous or Intent(status="clarification")
        return base.model_copy(update={"status": "clarification", "unresolved_qualifier": True,
                                       "message": "请指定一个有效的商品分类整数编号，或说明取消分类筛选。"})
    filters = () if clear_filter else explicit_filters or (previous.filters if previous else ())
    compact = _compact(text)
    found = []
    recognized = set()
    for metric in catalog.snapshot.metrics:
        if metric.status == "retired":
            continue
        labels = {_compact(label) for label in (metric.metric_id, metric.name, *metric.aliases)}
        hits = {label for label in labels if label and label in compact}
        if hits:
            found.append(metric)
            recognized.update(hits)

    explicit_dau = any(metric.metric_id == DAU_METRIC for metric in found)
    if explicit_dau or (not found and previous and previous.metric_id == DAU_METRIC and not _AMOUNT.search(text)):
        unresolved_previous = (previous and previous.metric_id == DAU_METRIC and previous.unresolved_qualifier
                               and not (explicit_dau or clear_filter))
        unsupported_filter = (explicit_filters or _CATEGORY.search(text) or len(found) > 1 or _AMOUNT.search(text)
                              or unresolved_previous)
        result = _parse_dau(text, catalog, previous, recognized, bool(unsupported_filter))
        if catalog.snapshot.activity_publication == "scheduled" and result.status == "ready":
            activity = ActivityRequest(metric_ids=(DAU_METRIC,), metric_version=result.metric_version,
                                       time_range=result.time_range)
            return result.model_copy(update={"activity_request": activity, "activity_metric_ids": activity.metric_ids,
                                             "activity_options": activity.activity, "dimensions": (ACTIVITY_DATE,),
                                             "requested_grain": ACTIVITY_GRAIN})
        return result
    if previous and previous.metric_id == DAU_METRIC:
        # A new category metric should default to the category dimension.
        previous = previous.model_copy(update={"dimensions": (), "dimension": None})

    if _AMOUNT.search(text) and not any(metric.metric_id == CATEGORY_METRIC for metric in found):
        gmv_metrics = catalog.find_metrics(CATEGORY_METRIC)
        if explicit_filters or _CATEGORY.search(text) or found or previous and previous.dimension:
            found = list(gmv_metrics) + found
    category_mentioned = bool(explicit_filters or _CATEGORY.search(text)) or any(
        metric.metric_id in CATEGORY_MEASURE_COLUMNS for metric in found
    )
    dimension = "category_id" if category_mentioned or filters else previous.dimension if previous else None
    dimensions = ((CATEGORY_AND_DATE if _DATE_DIMENSION.search(text) else
                   (previous.dimensions if previous and previous.dimensions else (CATEGORY_DIMENSION,)))
                  if dimension else ())
    amount = bool(found or _AMOUNT.search(text) or (previous and previous.amount_requested))
    ids = tuple(dict.fromkeys(metric.metric_id for metric in found))
    explicit_measures = bool(ids)
    if not ids and previous:
        ids = previous.requested_metric_ids or tuple(item for item in (previous.metric_id,) if item)
    if not ids and amount and dimension:
        ids = (CATEGORY_METRIC,)
    versions = set(_VERSION.findall(text))
    prior_versions = ({previous.metric_id: previous.metric_version,
                       **{item.metric_id: item.version for item in previous.companion_metrics}} if previous else {})
    choices = []
    for identifier in ids:
        candidates = catalog.find_metrics(identifier)
        choice = [item for item in candidates if item.version.casefold() in versions] if versions else [
            item for item in candidates if identifier not in prior_versions or not prior_versions[identifier]
            or item.version == prior_versions[identifier]
        ]
        choices.append(choice)
    ambiguous = (len(versions) > 1 or any(len(choice) != 1 for choice in choices)
                 or len(ids) > 2 or len(ids) > 1 and explicit_measures and not re.search(r"以及|和|与|及|、", text))
    selected = [choice[0] for choice in choices] if choices and not ambiguous else []
    metric = selected[0] if selected else None

    # Only understood terms may reach a runnable plan. Unknown qualifiers must not
    # disappear as a side effect of extracting a metric name and date.
    window_text = text
    date_tokens = list(_DATE.finditer(text))
    if len(date_tokens) == 2 and _RANGE_SEPARATOR.fullmatch(text[date_tokens[0].end():date_tokens[1].start()]):
        end = date_tokens[1].end()
        if marker := _EXCLUSIVE_MARKER.match(text, end):
            window_text = text[:end] + text[marker.end():]
    remainder = _compact(_VERSION.sub("", _RELATIVE_DATE.sub("", _DATE.sub("", window_text))))
    for label in sorted(recognized, key=len, reverse=True):
        remainder = remainder.replace(label, "")
    remainder = _QUERY_WORDS.sub("", _AMOUNT_COMPACT.sub("", remainder))
    date_range = _business_window(text, previous)
    day = date_range.start_date if date_range and date_range.day_count == 1 else None

    corrected = explicit_filters or clear_filter or explicit_measures and category_mentioned and date_tokens
    unresolved = bool(remainder or (previous and previous.unresolved_qualifier and not corrected))
    if remainder:
        filters = previous.filters if previous else ()

    missing = []
    if not amount:
        missing.append("指标，例如成交额")
    if not dimension:
        missing.append("维度，例如按商品分类")
    if date_range is None:
        missing.append("一个业务日期，或连续范围，例如 2026-07-03 到 2026-07-05")
    if ambiguous:
        options = " / ".join(f"{item.name} {item.version}" for group in choices for item in group)
        missing.append(f"唯一指标和版本（{options}）" if options else "唯一指标和版本")
    if unresolved:
        missing.append("可识别的维度、分类条件或粒度。可以说「只看分类 11」或「取消分类筛选」")

    if metric is None and not missing:
        return Intent(status="unsupported", message="当前目录没有登记商品分类成交额指标。")
    if any(item.metric_id not in CATEGORY_MEASURE_COLUMNS for item in selected) and not missing:
        return Intent(status="unsupported", message="当前没有该指标的可执行模板。")
    prompt = None
    if amount and not ambiguous and not unresolved:
        if date_range is None:
            prompt = "你想看哪一天，或哪段时间？请给出业务日期，例如「2026-07-03」或「2026-07-03 到 2026-07-05」。"
        elif not dimension:
            prompt = "这个成交额查询按商品分类展示。要看各分类的结果吗？可以回复「按商品分类」。"
    return Intent(
        status="clarification" if missing else "ready", metric_id=metric.metric_id if metric else None,
        metric_version=metric.version if metric else None, business_date=day, dimension=dimension,
        dimensions=dimensions, time_range=date_range, filters=filters, requested_metric_ids=ids,
        companion_metrics=tuple(MetricSelection(metric_id=item.metric_id, version=item.version) for item in selected[1:]),
        unresolved_qualifier=unresolved,
        range_requested=bool(date_range and date_range.day_count > 1),
        requested_grain=CATEGORY_GRAIN if dimension else (), amount_requested=amount,
        message="请补充：" + "、".join(missing) + "。" if missing else None, clarification_prompt=prompt,
    )

class WarehouseAgent:
    def __init__(self, catalog: Catalog, query_service: QueryService, store: RunStore, *, publication_dir: Path | None = None):
        self.catalog = catalog
        self.query_service = query_service
        self.store = store
        self.publication_dir = publication_dir

    def _step(
        self, run_id: str, name: str, action: Callable[[str], tuple[str, dict]], *, inputs: dict | None = None,
    ) -> dict:
        step_id = self.store.start_step(run_id, name, detail=inputs)
        started = monotonic()
        try:
            status, detail = action(step_id)
        except Exception:
            detail = {"error": "当前步骤执行失败。"}
            self.store.finish_step(
                run_id, step_id, "execution_error", round((monotonic() - started) * 1000, 3), detail,
            )
            raise
        detail = {**(inputs or {}), **detail}
        self.store.finish_step(run_id, step_id, status, round((monotonic() - started) * 1000, 3), detail)
        return detail

    def _catalog_details(self, intent: Intent) -> dict:
        selectors = [(intent.metric_id, intent.metric_version), *((x.metric_id, x.version) for x in intent.companion_metrics)]
        metrics = tuple(self.catalog.find_metric(identifier, version) for identifier, version in selectors)
        if any(metric is None for metric in metrics):
            raise ValueError("Metric is no longer available")
        details = metadata_details(self.catalog, metrics)
        if details["data_source_id"] is None:
            details["data_source_id"] = getattr(self.query_service.client, "data_source_id", None)
        return details

    def _preview(self, intent: Intent, *, on_planned=None) -> tuple[str, dict]:
        request = intent.to_query()
        context = self.query_service.execution_context(request)
        try:
            plan, compiled = self.query_service.prepare(request, context, on_planned=on_planned)
        except PlanningError as error:
            return error.status.value, {"answer": str(error), "error": error.code}
        return "success", {"answer": "查询计划已通过应用侧校验。预览无需连接数据源。",
                           "plan": plan.model_dump(mode="json"), "execution_context": context.model_dump(mode="json"),
                           "preview_sql": compiled.sql, "execution_table": compiled.table}

    def _execute_query(self, run_id: str, step_id: str, intent: Intent, metadata: dict) -> tuple[str, dict]:
        phases = {}

        def record_phase(name: str, status: str, detail: dict) -> None:
            if status == "running":
                identifier = self.store.start_step(run_id, name, step_id, detail=detail)
                phases[name] = (identifier, monotonic(), detail)
                return
            identifier, started, inputs = phases.pop(name)
            self.store.finish_step(run_id, identifier, status, round((monotonic() - started) * 1000, 3), {**inputs, **detail})

        before = publication_evidence(self.catalog, self.publication_dir, intent.time_range, "user_activity" if intent.activity_request else intent.metric_id)
        try:
            result = self.query_service.query(intent.to_query(), on_phase=record_phase)
        except Exception:
            for name in list(phases):
                record_phase(name, "execution_error", {"error": "当前步骤执行失败。"})
            raise
        detail = result.model_dump(mode="json")
        if result.status.value in {"success", "empty"}:
            after = publication_evidence(self.catalog, self.publication_dir, intent.time_range, "user_activity" if intent.activity_request else intent.metric_id)
            if (intent.activity_request and self.catalog.snapshot.activity_publication == "scheduled"
                    and (not before or before != after)):
                hidden = result.model_copy(update={"status": QueryStatus.PARTITION_MISSING, "rows": (), "columns": (),
                    "error": QueryError(code="publication_in_progress", message="此分区的发布版本正在切换，请稍后重试。")})
                return hidden.status.value, hidden.model_dump(mode="json")
            detail["explanation"] = explain_result(result, metadata, before if before == after else [])
        return result.status.value, detail

    def execute_lineage_dialogue(self, run_id: str, subject: str, previous: Intent | None) -> None:
        try:
            prompt = "你想看哪张表或哪个指标的血缘？例如「ads.category_gmv」或「dwd.order_detail」。"
            intent = previous or Intent(status="clarification")
            parsed = intent.model_dump(mode="json")
            parsed.update(context_only=True, lineage_dialogue=True, resolved_subject=subject or None)
            if not subject:
                parsed.update(status="clarification", clarification_prompt=prompt)
            self._step(run_id, "parse", lambda _: ("success" if subject else "clarification", parsed))
            if not subject:
                self.store.finish_run(run_id, "clarification", prompt)
                return

            def read(_step_id):
                status, detail = self._metric_metadata("lineage", subject, intent)
                return status, {**detail, "outcome": status}

            detail = self._step(run_id, "lineage", read, inputs={"subject": subject})
            self.store.finish_run(run_id, detail["outcome"], detail["answer"])
        except Exception:
            self.store.finish_run(run_id, "execution_error", _STATUS_TEXT["execution_error"])

    def _metric_metadata(self, name, question, intent, metrics=None):
        if name == "lineage" and (asset := inspect_lineage(self.catalog, question)) is not None:
            return asset
        selected = metrics or lookup_metrics(self.catalog, question, intent)
        if not selected:
            labels = "、".join(dict.fromkeys(metric.name for metric in self.catalog.snapshot.metrics if metric.status != "retired"))
            return "clarification", {"answer": "请指定目录中的指标和版本。" + ("可选指标有 " + labels + "。" if labels else "")}
        details = metadata_details(self.catalog, selected)
        if name == "metric_definition":
            details["answer"] = " ".join(f"{metric.name} {metric.version}（{'候选' if metric.status == 'candidate' else '已批准'}）。"
                                           f"{metric.definition} " + " ".join(metric.limitations[:1]) for metric in selected)
        else:
            details["answer"] = "根据 Catalog 中的已核验表级血缘，" + ("可展开查看上游表、字段表达式和 SQL 证据。"
                                 if any(edge["status"] == "verified" for edge in details["lineage"]["tables"])
                                 else "当前指标没有已核验的上游表。")
            details["spark_publications"] = publication_evidence(self.catalog, self.publication_dir, intent.time_range, selected[0].metric_id)
        return "success", details

    @staticmethod
    def _inspect_history(name, question, parent_result, lookup):
        recorded = historical_result(question, parent_result, lookup)
        if recorded is None:
            return "clarification", {"answer": "请提供有效的运行 ID，或追问当前对话中的一次查询。"}
        query = next((step["detail"] for step in recorded["steps"] if step["name"] == "query"), None) or {}
        explanation = query.get("explanation")
        if name == "explain" and not explanation:
            return "clarification", {"answer": "这条历史记录没有已保存的结果解释，可打开原运行查看其状态和执行步骤。",
                                     "history_run_id": recorded["run_id"]}
        return "success", {"answer": (explanation["interpretation"]["text"] if name == "explain"
                                      else f"已读取历史运行记录，状态为 {recorded['status']}。"),
                           "history_run_id": recorded["run_id"], "recorded_source": recorded.get("data_source_id"),
                           "recorded_status": recorded["status"], "row_count": len(query.get("rows", [])),
                           "recorded_explanation": explanation if name == "explain" else None}

    def execute(self, run_id: str, question: str, previous: Intent | None = None, *,
                parent_result: dict | None = None, lookup: Callable[[str], dict | None] | None = None,
                reviewed_intent: Intent | None = None) -> None:
        try:
            unsupported = bool(_OUTSIDE.search(normalize("NFKC", question)))
            route = choose_tools(question if not unsupported else "")
            query_turn = route.query_text is not None
            metric_subject = (lookup_metrics(self.catalog, question, previous)
                              if not query_turn and any(name in {"metric_definition", "lineage"} for name in route.tools) else ())
            if unsupported:
                intent = parse_intent(question, self.catalog, previous)
            elif query_turn:
                intent = reviewed_intent or parse_intent(route.query_text, self.catalog, previous)
            elif previous is not None:
                intent = previous
            elif len(metric_subject) == 1:
                metric = metric_subject[0]
                intent = parse_intent(f"{metric.name} {metric.version}", self.catalog)
            else:
                intent = Intent(status="clarification")

            parsed_status = intent.status if query_turn and intent.status != "ready" else "success"
            self._step(run_id, "parse", lambda _step_id: (parsed_status, {
                **intent.model_dump(mode="json"), "tools": route.tools, "context_only": not query_turn,
            }), inputs={"question": question})
            if query_turn and intent.status != "ready":
                self.store.finish_run(run_id, intent.status, intent.clarification_prompt or intent.message)
                return

            outcomes = []
            metadata = None
            for tool in route.tools:
                if tool == "query":
                    metadata = self._step(run_id, "catalog", lambda _step_id: ("success", self._catalog_details(intent)))
                    detail = self._step(run_id, "query", lambda step_id: self._execute_query(run_id, step_id, intent, metadata))
                    outcomes.append((detail["status"], (detail["error"] or {}).get("message") or _STATUS_TEXT[detail["status"]]))
                    continue

                def invoke(_step_id):
                    if tool == "plan":
                        status, value = self._preview(intent)
                    elif tool == "catalog":
                        status, value = inspect_catalog(self.catalog, question)
                    elif tool in {"metric_definition", "lineage"}:
                        selectors = ((self.catalog.find_metric(intent.metric_id, intent.metric_version),
                                      *(self.catalog.find_metric(item.metric_id, item.version) for item in intent.companion_metrics))
                                     if query_turn else metric_subject)
                        status, value = self._metric_metadata(tool, question, intent, selectors)
                    else:
                        status, value = self._inspect_history(tool, question, parent_result, lookup)
                    return status, {**value, "outcome": status}

                detail = self._step(run_id, "catalog_lookup" if tool == "catalog" else tool, invoke)
                outcomes.append((detail["outcome"], detail["answer"]))
            final, message = next((item for item in outcomes if item[0] != "success"), outcomes[0])
            self.store.finish_run(run_id, final, message)
        except Exception:
            self.store.finish_run(run_id, "execution_error", _STATUS_TEXT["execution_error"])
