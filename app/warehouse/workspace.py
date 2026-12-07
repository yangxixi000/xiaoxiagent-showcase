"""Product-facing projections of Catalog, read-only Hive and local execution evidence."""

from datetime import date
import json
from pathlib import Path
from time import monotonic

from app.catalog.models import DEMO_SOURCE
from app.query.asset_read import VIEWS, plan_asset
from app.query.hive_client import HiveFailure, remaining_timeout
from app.query.sql_templates import PARALLEL_SOURCE
from .scheduled_catalog import scheduled_receipts

LAYERS = ("ODS", "DIM", "DWD", "DWS", "ADS")
ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = {"ods.log": "ods", "dwd.page_log": "dwd", "dws.user_action_1d": "dws", "ads.dau": "ads"}
RULES = {"row_count": "当前分区行数", "partition": "目标日期覆盖", "null_keys": "登记粒度键空值",
         "duplicate_rows": "同一粒度的额外重复行", "schema": "查询视图与已登记字段和类型一致"}
DESCRIPTIONS = {
    "ods.log": "按业务日归档的原始用户行为日志。",
    "dwd.page_log": "从原始行为日志解析并展开的用户行为事件。",
    "dws.user_action_1d": "按用户和业务日汇总的行为次数及事件时间。",
    "ads.user_activity": "按发布日登记的匿名用户活跃、留存、访问量和转化汇总。",
}


def read_json(path):
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def asset_name(catalog, name):
    if not name:
        return None
    requested = name.lower().strip()
    canonical = requested
    if requested.startswith("spark_ads."):
        canonical = requested.replace("spark_ads.", "ads.", 1).removesuffix("_scheduled")
    return catalog.get_table(canonical) or next(
        (table for table in catalog.snapshot.tables if table.name.replace(".", "_") == requested), None)


class Workspace:
    def __init__(self, agent, store, runtime=None):
        self.catalog, self.client, self.store = agent.catalog, agent.query_service.client, store
        self.runtime = runtime
        self.source_id = (self.catalog.snapshot.data_source_id or
                          getattr(self.client, "data_source_id", None) or "registered-hive")

    def readable(self, table):
        return bool(self.client and self.source_id == PARALLEL_SOURCE and table.name in VIEWS
                    and getattr(self.client, "data_source_id", None) == self.source_id)

    def table(self, name):
        table = asset_name(self.catalog, name)
        if table is None:
            raise LookupError("当前 Catalog 没有登记该表。")
        return table

    def index(self):
        tables = self.catalog.snapshot.tables
        engines = {DEMO_SOURCE: ("SQLite", "synthetic"), PARALLEL_SOURCE: ("Spark SQL / HiveServer2", "isolated_spark")}
        engine, environment = engines.get(self.source_id, ("HiveServer2", "catalog"))
        return {"source": {"id": self.source_id, "engine": engine, "environment": environment,
                           "catalog_version": self.catalog.version},
                "layers": [{"id": layer, "schemas": sorted({table.name.split(".")[0] for table in tables if table.layer == layer}),
                            "tables": [self.summary(table) for table in tables if table.layer == layer]} for layer in LAYERS]}

    def summary(self, table):
        return {"name": table.name, "layer": table.layer, "grain": table.grain, "columns": len(table.columns),
                "partition_count": len(table.observed_partitions), "preview_enabled": self.readable(table)}

    def publications(self, table):
        days = {p[3:]: {"date": p[3:], "evidence": "catalog_observed", "published_at": None}
                for p in table.observed_partitions if p.startswith("dt=")}
        if not self.runtime or self.source_id != PARALLEL_SOURCE:
            return sorted(days.values(), key=lambda item: item["date"], reverse=True)
        activity = self.runtime / "activity-daily"
        if table.name == "ads.user_activity" and self.catalog.snapshot.activity_publication == "scheduled":
            source = self.catalog.get_sql_source("user_activity")
            for day, record in scheduled_receipts(self.runtime, source.sha256, self.source_id).items():
                days[day] = {"date": day, "evidence": "verified_publication", "published_at": record.get("prepared_at"),
                             "run_id": record["run_id"]}
        elif self.readable(table):
            for day in days:
                receipt = read_json(self.runtime / "parallel" / "active" / f"{day}.json")
                if (receipt and receipt.get("data_source_id") == self.source_id and receipt.get("status") == "committed"
                        and receipt.get("date") == day and any(item["table"] == table.name for item in receipt["outputs"])):
                    days[day].update(evidence="committed_publication", published_at=receipt.get("prepared_at"),
                                     run_id=receipt.get("run_id"))
        elif table.name in UPSTREAM:
            for path in (activity / "upstream").glob(f"????-??-??/{UPSTREAM[table.name]}.json"):
                value = read_json(path)
                if value and value.get("day") == path.parent.name:
                    run = read_json(self.runtime / f'{value["run_id"]}.json')
                    if run and run.get("status") == "success":
                        days[value["day"]] = {"date": value["day"], "evidence": "spark_materialized",
                                              "published_at": run.get("finished_at"), "run_id": value["run_id"]}
        return sorted(days.values(), key=lambda item: item["date"], reverse=True)

    def relations(self, table):
        return [edge for edge in self.catalog.snapshot.table_lineage if table.name in (edge.source, edge.target)]

    def metrics(self, table):
        return [metric for metric in self.catalog.snapshot.metrics if metric.output.table == table.name or
                any(edge.source == table.name for edge in self.catalog.get_table_lineage(metric.output.table))]

    def detail(self, name):
        table = self.table(name)
        edges, metrics = self.relations(table), self.metrics(table)
        inputs = [edge for edge in edges if edge.target == table.name]
        entries = dict.fromkeys(item for edge in inputs for item in self.catalog.get_evidence(edge.relation_id))
        sources = []
        for item in entries:
            source, location = item.source, item.evidence
            excerpt = None
            if source.kind in {"spark_job", "demo_sql"} and self.catalog.check_sql_source(source.source_id, ROOT).status == "unchanged":
                excerpt = "\n".join((ROOT / source.path).read_text().splitlines()[location.start_line-1:location.end_line])
            sources.append({"path": source.path, "kind": source.kind, "sha256": source.sha256,
                            "start": location.start_line, "end": location.end_line, "sql": excerpt})
        return {**self.summary(table), "description": ("合成订单展示资产" if self.source_id == DEMO_SOURCE else DESCRIPTIONS.get(table.name)),
                "fields": [column.model_dump() for column in table.columns],
                "partition_fields": table.partition_keys, "grain_status": table.grain_status,
                "grain_keys": table.grain_keys, "primary_key": None, "constraints": {"status": "unregistered"},
                "partitions": self.publications(table), "lineage": [edge.model_dump() for edge in edges],
                "metrics": [{"id": metric.metric_id, "name": metric.name, "version": metric.version, "status": metric.status,
                             "table": metric.output.table} for metric in metrics], "sql_sources": sources}

    def read(self, asset, day: date, limit, *, quality=False):
        if not self.readable(asset):
            raise PermissionError("该资产的源数据没有开放给 xiaoxi_ro。")
        plan_asset(self.catalog, asset.name, day, limit)
        start = monotonic()
        deadline = start + 90
        scheduled = asset.name == "ads.user_activity" and self.catalog.snapshot.activity_publication == "scheduled"

        def release():
            sql = self.catalog.get_sql_source("user_activity")
            if not self.runtime or sql is None:
                return None
            record = scheduled_receipts(self.runtime, sql.sha256, self.source_id).get(day.isoformat())
            return record["run_id"] if record else None

        initial = release() if scheduled else None
        if scheduled and not initial:
            raise LookupError("该分区还没有可见的发布回执。")
        session = self.client.open_read_only(remaining_timeout(deadline))
        if session.verified_user != "xiaoxi_ro":
            raise PermissionError("未验证小犀的只读身份。")
        data = session.inspect_asset(self.catalog, asset.name, day, limit, remaining_timeout(deadline), quality=quality)
        if scheduled and release() != initial:
            raise LookupError("分区发布回执已变更，请重新读取。")
        return {**data, "asset": asset.name, "date": day.isoformat(), "elapsed_ms": round((monotonic() - start) * 1000)}

    def quality(self, name, day, *, run_id=None):
        asset = self.table(name)
        if self.readable(asset):
            try:
                result = {"origin": "live_hive", **self.read(asset, day, 10, quality=True)}
            except LookupError as error:
                result = {"origin": "catalog", "rules": [{"id": "partition", "status": "missing"}], "message": str(error)}
            except (HiveFailure, PermissionError, ValueError) as error:
                result = {"origin": "unchecked", "rules": [], "message": "Hive 检查未完成。",
                          "error": error.status.value if isinstance(error, HiveFailure) else
                          "permission_denied" if isinstance(error, PermissionError) else "inspection_failed"}
        else:
            result = self.upstream_quality(asset, day.isoformat())
        if not self.readable(asset):
            result["error"] = "permission_denied"
        status = ("blocked" if result.get("error") == "permission_denied" else
                  "execution_error" if result.get("error") else
                  "failed" if any(rule["status"] in {"failed", "missing"} for rule in result["rules"]) else
                  "partial" if not result["rules"] or any(rule["status"] in {"unchecked", "no_rows"}
                                                         for rule in result["rules"]) else "passed")
        return self.store.save_quality_check(self.source_id, asset.name, {
            **result, "status": status, "asset": asset.name, "date": day.isoformat(), "run_id": run_id,
            "data_source_id": self.source_id, "related_metrics": [m.metric_id for m in self.metrics(asset)],
            "related_assets": sorted({edge.target for edge in self.relations(asset) if edge.source == asset.name}),
        })

    def upstream_quality(self, asset, day):
        if self.runtime and self.source_id == PARALLEL_SOURCE and asset.name in UPSTREAM:
            stage = UPSTREAM[asset.name]
            proof = read_json(self.runtime / "activity-daily" / "upstream" / day / f"{stage}.json")
            if proof and proof.get("day") == day and proof.get("stage") == stage:
                record = read_json(self.runtime / f'{proof["run_id"]}.json')
                if record and record.get("status") == "success" and any(
                    output["table"] == asset.name and output["rows_by_day"].get(day) == proof["rows"]
                    for output in record.get("outputs", [])
                ):
                    return {"origin": "recorded_spark", "evidence_run_id": proof["run_id"],
                            "processing_sql": next(output["sql"] for output in record["outputs"] if output["table"] == asset.name),
                            "rules": [
                        {"id": "row_count", "status": "observed", "actual": proof["rows"]},
                        {"id": "partition", "status": "observed", "actual": proof["output_sha256"]},
                        *({"id": rule, "status": "unchecked"} for rule in ("schema", "null_keys", "duplicate_rows")),
                    ], "message": "展示对应日期的 Spark 成功回执。表行读取与额外检查需要已有授权。"}
        return {"origin": "unchecked", "rules": [], "message": "此表或日期暂无已核验的质量记录与在线读取权限。"}
