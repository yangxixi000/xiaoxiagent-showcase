"""Bounded SQL for reviewed, anonymous workspace views only."""

from dataclasses import dataclass
from datetime import date
import re

from app.catalog import Catalog
from .activity import ACTIVITY_VIEW, ACTIVITY_SCHEDULED_VIEW
from .sql_templates import PARALLEL_SOURCE

VIEWS = {
    "ads.dau": ("dau", "dt"),
    "ads.funnel": ("browse_uv", "cart_uv", "order_uv", "browse_to_cart", "cart_to_order", "browse_to_order", "dt"),
    "ads.category_gmv": ("category_id", "gmv", "order_cnt", "gmv_rank", "dt"),
    "ads.kpi_summary": ("dau", "pv", "orders", "gmv", "buyers", "dt"),
    "ads.action_dist": ("action_id", "cnt", "dt"),
    "ads.user_activity": ("metric_id", "start_dt", "bucket", "stage", "value", "cohort_size",
                          "previous_count", "rate", "lost", "loss_rate", "dt"),
}


@dataclass(frozen=True)
class AssetRead:
    name: str
    table: str
    columns: tuple[str, ...]
    types: tuple[tuple[str, str], ...]
    key: tuple[str, ...]
    day: date
    limit: int

    @property
    def where(self):
        return f"FROM {self.table} WHERE dt = '{self.day.isoformat()}'"

    @property
    def preview(self):
        columns = ", ".join(self.columns)
        order = f" ORDER BY {', '.join(self.key)}" if self.key else ""
        return f"SELECT {columns} {self.where}{order} LIMIT {self.limit + 1}"

    @property
    def describe(self):
        return f"DESCRIBE {self.table}"

    @property
    def counts(self):
        if not self.key:
            return f"SELECT COUNT(*) AS row_count {self.where}"
        keys = ", ".join(self.key)
        nulls = " OR ".join(f"{item} IS NULL" for item in self.key)
        return (f"WITH grouped AS (SELECT {keys}, COUNT(*) AS n {self.where} GROUP BY {keys}) "
                f"SELECT COALESCE(SUM(n),0) AS row_count, COALESCE(SUM(IF({nulls},n,0)),0) AS null_keys, "
                "COALESCE(SUM(IF(n>1,n-1,0)),0) AS duplicate_rows FROM grouped")

    @property
    def sample(self):
        keys = ", ".join(self.key)
        nulls = " OR ".join(f"{item} IS NULL" for item in self.key)
        return (f"SELECT {keys}, COUNT(*) AS key_count {self.where} GROUP BY {keys} "
                f"HAVING COUNT(*) > 1 OR {nulls} ORDER BY key_count DESC LIMIT 10")


def plan_asset(catalog: Catalog, name: str, day: date, limit: int) -> AssetRead:
    asset = catalog.get_table(name)
    if (catalog.snapshot.data_source_id != PARALLEL_SOURCE or not asset or asset.name not in VIEWS):
        raise PermissionError("此资产在当前数据源只开放已登记元数据或历史证据。")
    if f"dt={day.isoformat()}" not in asset.observed_partitions:
        raise LookupError("Catalog 尚未登记该日期可查询的发布分区。")
    columns = VIEWS[asset.name]
    types = tuple((col.name, col.hive_type.lower()) for col in asset.columns)
    if set(columns) != {name for name, _ in types} or asset.partition_keys != ("dt",):
        raise PermissionError("目录字段和已审查视图范围不一致。")
    if not 1 <= limit <= 50:
        raise ValueError("预览行数应在 1 到 50 之间。")
    key = asset.grain_keys if asset.grain_status == "verified" else ()
    if not set(key).issubset(columns):
        raise PermissionError("目录粒度包含未授权字段。")
    table = f"spark_ads.{asset.name.split('.')[1]}"
    if asset.name == "ads.user_activity":
        table = ACTIVITY_SCHEDULED_VIEW if catalog.snapshot.activity_publication == "scheduled" else ACTIVITY_VIEW
    return AssetRead(asset.name, table, columns, types, key, day, limit)


def parse_tsv(output):
    lines = output.splitlines()
    if not lines:
        return (), ()
    columns = tuple(lines[0].split("\t"))
    rows = tuple(tuple(None if field == "NULL" else field for field in line.split("\t"))
                 for line in lines[1:] if line)
    if any(len(row) != len(columns) for row in rows):
        raise ValueError("unexpected Hive output shape")
    return columns, rows


def schema_columns(output):
    columns = {}
    for line in output.splitlines()[1:]:
        fields = line.split("\t")
        if len(fields) >= 2 and re.fullmatch(r"[a-z_][a-z0-9_]*", fields[0].strip()):
            columns[fields[0].strip()] = {"type": fields[1].strip().lower(),
                                          "description": (fields[2].strip() or None) if len(fields) > 2 else None}
    if not columns:
        raise ValueError("no schema returned by Hive")
    return columns
