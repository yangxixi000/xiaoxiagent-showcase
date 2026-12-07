"""Allowlisted tool routing and evidence formatting for warehouse conversation turns."""

from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
from unicodedata import normalize

from app.catalog import Catalog
from app.query.activity import ACTIVITY_COLUMNS, ACTIVITY_TABLE
from .scheduled_catalog import scheduled_receipts
from app.query.sql_templates import PARALLEL_SOURCE


_LABELS = {
    "catalog": r"数据目录|资产目录|catalog|表结构|字段列表|有哪些表|已登记表",
    "metric_definition": r"口径|指标定义|怎么算|怎么计算",
    "lineage": r"血缘|上游|数据来源|数据(?:从哪来|来自哪里)|spark\s*作业|加工\s*sql|关联校验|关联关系",
    "history": r"运行记录|历史记录|run_id",
    "explain": r"解释(?:一下)?(?:这个|上次|刚才的?)?结果|(?:这个|上次|刚才的?)?结果(?:是什么意思|说明什么|怎么理解)",
}
_PLAN = r"(?:只|先)?(?:生成|查看|展示|看|给出|创建|校验|验证|预览)?(?:一下)?查询计划(?:[，,:：]\s*)?"
_LINK = re.compile(r"(?:并且|并|同时|顺便)(?=\s*(?:查看|看|查询|解释|说明|列出|展示|核对|给出))")
_REF = re.compile(r"(?<![a-f0-9])[a-f0-9]{32}(?![a-f0-9])")
_TABLE = re.compile(r"(?<![a-z0-9_])(?P<table>(?:ods|dim|dwd|dws|ads|spark_ads)\.[a-z_][a-z_0-9]*)(?:\.(?P<field>[a-z_][a-z_0-9]*))?", re.I)
_VERSION = re.compile(r"(?<![a-z0-9_])v[0-9]+(?![a-z0-9_])")
_META_WORDS = re.compile(
    r"之前|上次|上一轮|本次|这次|上一条|这条|当前|它的?|刚才的?|这些|这个|这个指标|指标|"
    r"请问|请|顺便|同时|并且|并|查看|看一下|看看|计算|核对|给出|查询|列出|展示|说明|解释|看看|看|查|"
    r"想知道|是什么|什么|怎么来的|来自哪里|从哪里来|从哪来|从哪里|来自|如何|是|和|以及|及|与|"
    r"对应|用了|参与|加工|产出|生成|这批|有哪些|哪几个|哪些|有|"
    r"[\s的。、，,.?？：:！!()（）]"
)


@dataclass(frozen=True)
class ToolRoute:
    tools: tuple[str, ...]
    query_text: str | None = None


def choose_tools(question: str) -> ToolRoute:
    text = normalize("NFKC", question).casefold().strip()
    if re.search(r"(?:先|只)(?:看|生成|查看|校验|验证|预览)?(?:一下)?(?:查询)?计划|查询计划|校验计划", text):
        subject = re.sub(_PLAN + r"|(?:只|先)(?:看|生成|查看|校验|验证|预览)?计划|校验计划", "", text).strip(" ，,。！!；;：:")
        return ToolRoute(("plan",), subject)
    if split := _LINK.search(text):
        tail = text[split.end():]
        extras = tuple(name for name, pattern in _LABELS.items() if re.search(pattern, tail))
        tail_rest = _META_WORDS.sub("", re.sub("|".join(_LABELS.values()), "", tail))
        if extras and not tail_rest:
            return ToolRoute(("query", *extras), text[:split.start()].strip(" ，,"))
    operations = tuple(name for name, pattern in _LABELS.items() if re.search(pattern, text))
    return ToolRoute(operations) if operations else ToolRoute(("query",), question)


def _compact(value):
    return re.sub(r"\s+|的", "", normalize("NFKC", value).casefold())


def lookup_metrics(catalog: Catalog, question: str, previous=None) -> tuple:
    normalized = normalize("NFKC", question).casefold()
    versions = set(_VERSION.findall(normalized))
    text = _compact(_VERSION.sub("", normalized))
    hits = {}
    labels = set()
    for metric in catalog.snapshot.metrics:
        if metric.status == "retired":
            continue
        matched = {label for label in map(_compact, (metric.name, metric.metric_id, *metric.aliases)) if label in text}
        if matched:
            hits.setdefault(metric.metric_id, []).append(metric)
            labels.update(matched)
    if "成交额" in text and not any("成交额" in item for item in labels):
        for item in catalog.find_metrics("category_gmv"):
            hits.setdefault(item.metric_id, []).append(item)
        labels.add("成交额")
    subject = text
    for label in sorted(labels, key=len, reverse=True):
        subject = subject.replace(label, "")
    rest = _META_WORDS.sub("", re.sub("|".join(_LABELS.values()), "", subject))
    # An explicit unknown subject may not fall back to the preceding metric.
    if len(versions) > 1 or rest:
        return ()
    if not hits and previous:
        selectors = [(previous.metric_id, previous.metric_version),
                     *((item.metric_id, item.version) for item in previous.companion_metrics)]
        hits = {identifier: [item] for identifier, version in selectors
                if identifier and (item := catalog.find_metric(identifier, version)) and (not versions or item.version in versions)}
    if versions:
        hits = {identifier: [item for item in candidates if item.version in versions]
                for identifier, candidates in hits.items()}
    if any(len(candidates) != 1 for candidates in hits.values()):
        return ()
    return tuple(candidates[0] for candidates in hits.values())


_BARE_LINEAGE = re.compile(r"(?:请|帮我)?(?:查看|查询|看|查|展示|给我)?(?:表(?:的)?|数据)?(?:血缘|上游)[。！!?？]*")
_REFERRED_LINEAGE = re.compile(r"(?:当前|刚才的?|上轮的?|上次的?|上一轮的?)?(?:这张表|那张表|当前表)(?:的)?(?:血缘|上游)")


def lineage_dialogue_subject(catalog, question, *, awaiting_subject=False, context_table=None, previous_table=None):
    """Resolve a single lineage request. An empty string means the target needs clarification."""
    text = normalize("NFKC", question).casefold().strip()
    text = re.sub(r"追溯|追踪", "查看", text)
    text = re.sub(r"(?:数据)?血缘(?:关系|图)?", "血缘", text)
    if awaiting_subject and (_TABLE.fullmatch(text.rstrip("。.!！?？")) or lookup_metrics(catalog, text)):
        text = f"查看 {text.rstrip('。!！?？')} 的血缘"
    if choose_tools(text).tools != ("lineage",) or re.search(r"关联校验|关联关系|spark\s*作业|加工\s*sql", text):
        return None
    if _TABLE.search(text) or lookup_metrics(catalog, text):
        return text
    compact = re.sub(r"\s+", "", text)
    if _REFERRED_LINEAGE.search(compact):
        table = context_table or previous_table
        return f"查看 {table} 的血缘" if table else ""
    if context_table and _BARE_LINEAGE.fullmatch(compact):
        return f"查看 {context_table} 的血缘"
    return ""


def metadata_details(catalog, metrics):
    evidence = [entry for metric in metrics for entry in catalog.get_evidence(metric.metric_id, metric.version)]
    flows = [catalog.get_metric_lineage(metric.metric_id, metric.version) for metric in metrics]
    return {
        "data_source_id": catalog.snapshot.data_source_id, "catalog_version": catalog.version,
        "metric": metrics[0].model_dump(mode="json"),
        "metrics": [metric.model_dump(mode="json") for metric in metrics],
        "lineage": {kind: [edge.model_dump(mode="json") for edge in dict.fromkeys(
            edge for flow in flows for edge in getattr(flow, kind)
        )] for kind in ("tables", "fields")},
        "evidence": [entry.model_dump(mode="json") for entry in dict.fromkeys(evidence)],
    }


def _logical_table(catalog, name):
    name = name.lower()
    if name.startswith("spark_ads.") and catalog.snapshot.data_source_id == PARALLEL_SOURCE:
        return "ads." + name.split(".", 1)[1]
    return name


def inspect_catalog(catalog, question):
    if reference := _TABLE.search(question):
        name = _logical_table(catalog, reference["table"])
        table = catalog.get_table(name)
        if table is None:
            return "clarification", {"answer": f"当前目录未登记 {name}，请指定已登记的表。"}
        tables = [table]
        answer = f"{table.name} 已登记 {len(table.columns)} 个字段。"
    else:
        tables = list(catalog.snapshot.tables)
        answer = f"当前数据源登记了 {len(tables)} 张表。"
    return "success", {"answer": answer, "data_source_id": catalog.snapshot.data_source_id,
                       "tables": [{"name": table.name, "layer": table.layer, "grain": table.grain,
                                   "columns": [field.model_dump(mode="json") for field in table.columns]}
                                  for table in tables]}


def inspect_lineage(catalog, question):
    references = list(_TABLE.finditer(question))
    if not references:
        return None
    scope = {"data_source_id": catalog.snapshot.data_source_id, "catalog_version": catalog.version}
    names = tuple(_logical_table(catalog, ref["table"]) for ref in references)
    if any(catalog.get_table(name) is None for name in names):
        return "clarification", {"answer": "请指定当前数据源中已登记的表。", **scope}
    if re.search(r"关联校验|关联关系", question):
        if len(set(names)) != 2 or len(references) != 2 or any(ref["field"] for ref in references):
            return "clarification", {"answer": "请指定要检查的两张已登记表。", **scope}
        joins = [item for item in catalog.get_join_relationships() if set(names) == {item.source_table, item.target_table}]
        answer = f"这两张表有 {len(joins)} 条已登记关联。当前查询仅开放单表 ADS，关联证据供审查。"
        return "success", {"answer": answer, **scope, "relationships": [
            {"relationship": item.model_dump(mode="json"), "scoped_observations": [
                {"conclusion": verification.conclusion, "scope": verification.scope.model_dump(mode="json"),
                 "valid_until": verification.valid_until.isoformat()}
                for verification in catalog.get_relationship_verifications(item.relation_id)
                if verification.scope.data_source == catalog.snapshot.data_source_id
            ]} for item in joins
        ]}
    if len(references) != 1:
        return "clarification", {"answer": "请指定一张表或一个字段查看血缘。", **scope}
    table, field = names[0], references[0]["field"]
    if field and catalog.get_column(table, field) is None:
        return "clarification", {"answer": f"当前目录未登记 {table}.{field}。", **scope}
    tables = catalog.get_table_lineage(table)
    fields = catalog.get_field_lineage(table, field) if field else ()
    evidence = dict.fromkeys(entry for relation in (*tables, *fields) for entry in catalog.get_evidence(relation.relation_id))
    return "success", {"answer": f"{table}{'.' + field if field else ''} 的目录血缘。", "asset": table, **scope,
                       "lineage": {"tables": [item.model_dump(mode="json") for item in tables],
                                   "fields": [item.model_dump(mode="json") for item in fields]},
                       "evidence": [entry.model_dump(mode="json") for entry in evidence]}


def publication_evidence(catalog: Catalog, directory: Path | None, window, metric_id=None) -> list[dict]:
    if directory is None or catalog.snapshot.data_source_id != PARALLEL_SOURCE or window is None:
        return []
    if metric_id == "user_activity" or ((metric := catalog.find_metric(metric_id)) if metric_id else None) and (
        metric.output.table == ACTIVITY_TABLE
    ):
        source = catalog.get_sql_source("user_activity")
        try:
            if source and catalog.snapshot.activity_publication == "scheduled":
                receipts = scheduled_receipts(directory.parent.parent, source.sha256, PARALLEL_SOURCE)
                return [{"business_date": day, "publication_run_id": item["run_id"],
                         "spark_application_id": item["spark_application_id"],
                         "outputs": [{"table": ACTIVITY_TABLE, "sql": source.path + " · SHA-256 " + source.sha256}]}
                        for day, item in sorted(receipts.items()) if window.start_date <= date.fromisoformat(day) <= window.last_day]
            receipt = json.loads((directory.parent.parent / "activity-receipt.json").read_text())
            if source is None or receipt["sql_sha256"] != source.sha256 or receipt["data_source_id"] != PARALLEL_SOURCE:
                return []
            covered = set(receipt["days"])
            if window.start_date.isoformat() not in covered or window.last_day.isoformat() not in covered:
                return []
            return [{"business_date": f"{window.start_date} 至 {window.last_day}",
                     "publication_run_id": receipt["source_fingerprint"], "spark_application_id": receipt["spark_application_id"],
                     "outputs": [{"table": ACTIVITY_TABLE, "sql": source.path + " · SHA-256 " + source.sha256}]}]
        except (OSError, KeyError, ValueError, TypeError):
            return []
    hashes = {item.source_id: item.sha256 for item in catalog.snapshot.sources if item.source_id != "user_activity"}
    evidence = []
    relevant_tables = ({"ads.dau", "dwd.page_log", "ods.log"} if metric_id == "dau" else
                       {"ads.category_gmv", "dws.category_order_1d", "dwd.order_detail"})
    # File names are produced by the publisher and checked as calendar dates before opening.
    for filename in sorted(directory.glob("????-??-??.json")):
        try:
            day = date.fromisoformat(filename.stem)
            if not window.start_date <= day < window.end_date:
                continue
            record = json.loads(filename.read_text())
            if not isinstance(record, dict):
                continue
            if (record.get("date"), record.get("data_source_id"), record.get("status"), record.get("sql_hashes")) != (
                day.isoformat(), PARALLEL_SOURCE, "committed", hashes,
            ):
                continue
            if not _REF.fullmatch(record.get("run_id", "")) or not record.get("spark_application_id"):
                continue
            outputs = [item for item in record["outputs"] if item["table"] in relevant_tables]
            if len(outputs) != len(relevant_tables) or {item["table"] for item in outputs} != relevant_tables:
                continue
            evidence.append({"business_date": day.isoformat(), "publication_run_id": record["run_id"],
                             "spark_application_id": record["spark_application_id"],
                             "outputs": [{"table": item["table"], "sql": item["sql"]} for item in outputs]})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return evidence


def explain_result(result, metadata, publications):
    facts = {"data_source_id": metadata["data_source_id"], "catalog_version": metadata["catalog_version"],
             "metrics": metadata["metrics"], "row_count": len(result.rows), "truncated": result.truncated,
             "sql": result.sql, "time_range": result.time_range.model_dump(mode="json"),
             "verified_upstream": [edge for edge in metadata["lineage"]["tables"] if edge["status"] == "verified"],
             "spark_publications": publications}
    if tuple(result.columns) == ACTIVITY_COLUMNS:
        reading = ("本次为匿名汇总。连续活跃要求每天都有记录，滚动活跃要求窗口内至少一天；"
                   "留存分母固定为同一首次观察 cohort，事件漏斗以真实同 SKU 时间顺序推进。"
                   if result.rows else "在已覆盖分区内未取得所选指标的汇总行。")
    elif result.metric_id == "dau":
        reading = ("每行代表一个已发布业务日，DAU 为该日行为日志中去重的用户数。" if result.rows else
                   "业务日已发布，但 ADS 未返回 DAU 行。")
    else:
        reading = ("每行代表一个业务日期与商品分类。" if result.rows else "分区查询返回零行，该筛选条件下没有返回分类记录。")
    if result.truncated:
        reading += " 当前展示的是受返回上限限制的子集。"
    if any(metric["status"] == "candidate" for metric in facts["metrics"]):
        reading += " 候选口径仍待审批。"
    return {"facts": facts, "interpretation": {"kind": "system_generated", "text": reading}}


def historical_result(question, parent_result, lookup):
    text = question.casefold()
    ids = _REF.findall(text)
    if len(ids) > 1:
        return None
    if ids:
        return lookup(ids[0]) if lookup else None
    if re.search(r"run_id\s*[:=#]\s*\S", text):
        return None
    return parent_result
