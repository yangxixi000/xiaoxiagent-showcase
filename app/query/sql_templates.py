"""The approved Hive asset and the typed SQL operations the adapter accepts."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from app.catalog import Catalog
from app.catalog.models import Metric

from .models import HiveInt, RowLimit, TimeRange


DAU_METRIC = "dau"
DAU_TABLE = "ads.dau"
DAU_SCHEMA = (("dau", "int"), ("dt", "string"))
DAU_COLUMNS = tuple(name for name, _ in DAU_SCHEMA)
CATEGORY_METRIC = "category_gmv"
CATEGORY_DETAIL_COUNT = "category_completed_detail_count"
CATEGORY_MEASURE_COLUMNS = {CATEGORY_METRIC: "gmv", CATEGORY_DETAIL_COUNT: "order_cnt"}
CATEGORY_TABLE = "ads.category_gmv"
PARALLEL_SOURCE = "xiaoxi-spark-parallel"
LEGACY_SOURCE = "hive-dw-legacy"
# Exact application scope and wire types. These must match the Hive catalog.
CATEGORY_SCHEMA = (
    ("category_id", "int"), ("gmv", "double"), ("order_cnt", "int"),
    ("gmv_rank", "int"), ("dt", "string"),
)
CATEGORY_COLUMNS = tuple(name for name, _ in CATEGORY_SCHEMA)


class DauPlan(BaseModel):
    """The existing Spark publication view, for exactly one approved date."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", revalidate_instances="always")
    time_range: TimeRange
    columns: tuple[Literal["dau"], Literal["dt"]] = DAU_COLUMNS
    max_rows: Literal[1] = 1

    @field_validator("time_range")
    @classmethod
    def single_day(cls, window: TimeRange) -> TimeRange:
        if window.day_count != 1:
            raise ValueError("DAU requires one business date")
        return window

    @property
    def table(self) -> str:
        return "spark_ads.dau"

    @property
    def partition_sql(self) -> str:
        day = self.time_range.start_date.isoformat()
        return f"SELECT concat('dt=', dt) AS `partition` FROM spark_ads.published_dates WHERE dt = '{day}'"

    @property
    def sql(self) -> str:
        day = self.time_range.start_date.isoformat()
        return f"SELECT dau, dt FROM {self.table} WHERE dt = '{day}' LIMIT 2"


def dau_schema_matches(catalog: Catalog, metric: Metric) -> bool:
    table = catalog.get_table(DAU_TABLE)
    return (
        catalog.snapshot.data_source_id == PARALLEL_SOURCE
        and metric.output.table == DAU_TABLE and metric.output.name == DAU_METRIC
        and table is not None and table.partition_keys == ("dt",)
        and tuple((column.name, column.hive_type) for column in table.columns) == DAU_SCHEMA
    )


class CategoryPlan(BaseModel):
    """Read-only SQL IR. The adapter accepts values, never caller-supplied SQL."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", revalidate_instances="always")

    time_range: TimeRange
    columns: tuple[Literal["category_id"], Literal["gmv"], Literal["order_cnt"], Literal["gmv_rank"], Literal["dt"]]
    max_rows: RowLimit
    category_id: HiveInt | None = None
    ads_schema: Literal["ads", "spark_ads"] = "ads"
    sqlite_demo: bool = False

    @property
    def table(self) -> str:
        return f"{self.ads_schema}.category_gmv"

    @property
    def partition_sql(self) -> str:
        if self.sqlite_demo:
            start, end = self.time_range.start_date.isoformat(), self.time_range.end_date.isoformat()
            return f"SELECT DISTINCT dt FROM {self.table} WHERE dt >= '{start}' AND dt < '{end}'"
        if self.ads_schema == "spark_ads":
            start, end = self.time_range.start_date.isoformat(), self.time_range.end_date.isoformat()
            return (
                "SELECT concat('dt=', dt) AS `partition` FROM spark_ads.published_dates "
                f"WHERE dt >= '{start}' AND dt < '{end}'"
            )
        statement = f"SHOW PARTITIONS {self.table}"
        if self.time_range.day_count == 1:
            statement += f" PARTITION (dt='{self.time_range.start_date.isoformat()}')"
        return statement

    @property
    def sql(self) -> str:
        fields = ", ".join(self.columns)
        start, end = self.time_range.start_date.isoformat(), self.time_range.end_date.isoformat()
        category_condition = "" if self.category_id is None else f" AND category_id = {self.category_id:d}"
        return (
            f"SELECT {fields} FROM {self.table} WHERE dt >= '{start}' AND dt < '{end}'"
            f"{category_condition} ORDER BY dt ASC, gmv_rank ASC, category_id ASC LIMIT {self.max_rows + 1}"
        )


def category_schema_matches(catalog: Catalog, metric: Metric) -> bool:
    """Check the approved application scope and wire types against the current catalog."""
    table = catalog.get_table(CATEGORY_TABLE)
    if (
        CATEGORY_MEASURE_COLUMNS.get(metric.metric_id) != metric.output.name or metric.output.table != CATEGORY_TABLE
        or table is None or table.name != CATEGORY_TABLE
        or table.partition_keys != ("dt",)
    ):
        return False
    return all(
        (column := catalog.get_column(table.name, name)) is not None
        and column.name == name and column.hive_type == hive_type
        for name, hive_type in CATEGORY_SCHEMA
    )
