"""Typed contract for precomputed, anonymous activity aggregates."""

from datetime import date, timedelta
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.catalog.models import FieldRef

from .models import RowLimit, TimeRange


ACTIVITY_TABLE = "ads.user_activity"
ACTIVITY_VIEW = "spark_ads.user_activity"
ACTIVITY_SCHEDULED_VIEW = "spark_ads.user_activity_scheduled"
ACTIVITY_SCHEMA = (
    ("metric_id", "string"), ("start_dt", "string"), ("bucket", "int"), ("stage", "string"),
    ("value", "bigint"), ("cohort_size", "bigint"), ("previous_count", "bigint"), ("rate", "double"),
    ("lost", "bigint"), ("loss_rate", "double"), ("dt", "string"),
)
ACTIVITY_COLUMNS = tuple(name for name, _ in ACTIVITY_SCHEMA)
ACTIVITY_GRAIN = ("dt", "metric_id", "start_dt", "bucket")
ACTIVITY_DATE = FieldRef(table=ACTIVITY_TABLE, name="dt")
ActivityMetric = Literal[
    "dau", "pv_1d", "active_users_consecutive_nd", "active_users_rolling_nd", "active_users_cumulative_td",
    "cohort_retention", "cohort_consecutive", "browse_order_funnel",
]
WINDOW_METRICS = frozenset(("active_users_consecutive_nd", "active_users_rolling_nd"))
COHORT_METRICS = frozenset(("cohort_retention", "cohort_consecutive"))
DAILY = frozenset(("dau", "pv_1d", "browse_order_funnel"))
FunnelName = Literal["same_day_sku_browse_cart_order"]
CohortName = Literal["first_observed_active"]


class FunnelDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    definition_id: FunnelName = "same_day_sku_browse_cart_order"
    stages: tuple[Literal["browse"], Literal["cart_add"], Literal["order"]] = ("browse", "cart_add", "order")
    uid_key: Literal["uid"] = "uid"
    product_key: Literal["sku_id"] = "sku_id"
    event_order_key: Literal["event_ts"] = "event_ts"
    boundary: Literal["same_business_partition"] = "same_business_partition"


class ActivityOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, revalidate_instances="always")
    window_size: Annotated[int, Field(ge=1, le=31)] | None = None
    cohort_definition: CohortName | None = None
    funnel_definition: FunnelName | None = None


class ActivityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")
    metric_ids: tuple[ActivityMetric, ...] = Field(min_length=1, max_length=8)
    metric_version: Literal["v1"] = "v1"
    time_range: TimeRange
    activity: ActivityOptions = ActivityOptions()
    dimensions: tuple[FieldRef, ...] = (ACTIVITY_DATE,)
    filters: tuple[()] = ()
    requested_grain: tuple[str, ...] = ACTIVITY_GRAIN

    @model_validator(mode="after")
    def validate_scope(self):
        metrics = set(self.metric_ids)
        if len(metrics) != len(self.metric_ids) or self.time_range.day_count > 31:
            raise ValueError("指标不可重复，单次最多查询 31 个日期")
        if self.dimensions != (ACTIVITY_DATE,) or self.requested_grain != ACTIVITY_GRAIN:
            raise ValueError("只允许已登记的汇总资产与查询粒度")
        expected = (bool(metrics & WINDOW_METRICS), bool(metrics & COHORT_METRICS), "browse_order_funnel" in metrics)
        provided = (self.activity.window_size is not None, self.activity.cohort_definition is not None,
                    self.activity.funnel_definition is not None)
        if expected != provided:
            raise ValueError("窗口、cohort 或漏斗定义与所选指标不完整或不匹配")
        if ("active_users_cumulative_td" in metrics or metrics & COHORT_METRICS) and self.time_range.day_count < 2:
            raise ValueError("累计起点或 cohort 观察区间需要明确的两个日期")
        if self.activity.window_size and self.time_range.last_day.toordinal() < self.activity.window_size:
            raise ValueError("连续窗口起点超出支持的日期范围")
        return self

    @property
    def metric_id(self):
        return self.metric_ids[0]

    @property
    def window_type(self):
        return {metric: ("daily" if metric in DAILY and metric != "browse_order_funnel" else
                         "observed_cohort" if metric in COHORT_METRICS else
                         "ordered_funnel" if metric == "browse_order_funnel" else
                         "consecutive" if metric == "active_users_consecutive_nd" else
                         "rolling" if metric == "active_users_rolling_nd" else "cumulative")
                for metric in self.metric_ids}


class ActivitySQL(BaseModel):
    """Bounded SQL IR. Fields, table, metric identifiers and joins cannot come from text."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, revalidate_instances="always")
    request: ActivityRequest
    observation_start: date
    max_rows: RowLimit
    scheduled: bool = False
    verified_days: tuple[date, ...] = ()

    @property
    def table(self):
        return ACTIVITY_SCHEDULED_VIEW if self.scheduled else ACTIVITY_VIEW

    @property
    def columns(self):
        return ACTIVITY_COLUMNS

    @property
    def time_range(self):
        window = self.request.time_range
        if self.scheduled:
            if set(self.request.metric_ids) <= WINDOW_METRICS | {"active_users_cumulative_td"}:
                return TimeRange.single_day(window.last_day)
            return window
        start = window.start_date
        if self.request.activity.window_size:
            start = min(start, window.last_day - timedelta(days=self.request.activity.window_size - 1))
        if self.request.activity.cohort_definition:
            start = min(start, self.observation_start)
        return TimeRange(start_date=start, end_date=window.end_date)

    @property
    def partition_sql(self):
        window = self.time_range
        allowed = ""
        if self.scheduled:
            days = ", ".join(f"'{day}'" for day in self.verified_days if window.start_date <= day < window.end_date)
            allowed = f" AND dt IN ({days})" if days else " AND 1 = 0"
        return (f"SELECT DISTINCT concat('dt=', dt) AS `partition` FROM {self.table} "
                f"WHERE dt >= '{window.start_date}' AND dt < '{window.end_date}'{allowed}")

    @property
    def sql(self):
        request, predicates = self.request, []
        start, end = request.time_range.start_date, request.time_range.last_day
        for metric in request.metric_ids:
            if metric in DAILY:
                window = f"dt >= '{start}' AND dt <= '{end}'"
            elif metric in WINDOW_METRICS:
                first = end - timedelta(days=request.activity.window_size - 1)
                window = f"dt = '{end}' AND start_dt = '{first}'"
            elif metric in COHORT_METRICS:
                window = f"start_dt = '{start}' AND dt >= '{start}' AND dt <= '{end}'"
            else:
                window = f"dt = '{end}' AND start_dt = '{start}'"
            predicates.append(f"(metric_id = '{metric}' AND {window})")
        return (f"SELECT {', '.join(self.columns)} FROM {self.table} WHERE {' OR '.join(predicates)} "
                f"ORDER BY dt, metric_id, start_dt, bucket LIMIT {self.max_rows + 1}")

    def validate_row(self, row):
        metric, start, bucket, stage, value, base, previous, rate, lost, loss_rate, day = row
        start, day = date.fromisoformat(start), date.fromisoformat(day)
        request = self.request
        first, last = request.time_range.start_date, request.time_range.last_day
        if metric not in request.metric_ids or not first <= day <= last or start > day or value < 0:
            raise ValueError("Out-of-scope activity result")
        if metric in DAILY and start != day or metric in COHORT_METRICS and (start != first or bucket != (day-start).days):
            raise ValueError("Unexpected activity grain")
        if metric in WINDOW_METRICS and (day != last or (day-start).days+1 != request.activity.window_size):
            raise ValueError("Wrong activity window")
        if metric == "active_users_cumulative_td" and (start != first or day != last):
            raise ValueError("Wrong cumulative window")
        if metric == "browse_order_funnel" and (bucket, stage) not in {(1,"browse"),(2,"cart_add"),(3,"order")}:
            raise ValueError("Unknown funnel stage")
        if any(n is not None and n < 0 for n in (base, previous, lost)) or any(
            n is not None and (not math.isfinite(n) or not 0 <= n <= 1) for n in (rate, loss_rate)
        ):
            raise ValueError("Invalid metric measures")
