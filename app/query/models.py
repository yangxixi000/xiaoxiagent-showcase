"""Public request, result and policy for the category GMV query."""

import re
from datetime import date, timedelta
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


MAX_RESULT_ROWS = 1000
RowLimit = Annotated[int, Field(strict=True, ge=1, le=MAX_RESULT_ROWS)]
HiveInt = Annotated[int, Field(strict=True, ge=-(2**31), le=2**31 - 1)]
Cell = int | float | str | None


class QueryStatus(StrEnum):
    SUCCESS = "success"
    PARTITION_MISSING = "partition_missing"
    EMPTY = "empty"
    PERMISSION_DENIED = "permission_denied"
    VALIDATION_ERROR = "validation_error"
    TIMEOUT = "timeout"
    EXECUTION_ERROR = "execution_error"


def calendar_date(value: object) -> date:
    if type(value) is date:
        return value
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("Expected a calendar date in YYYY-MM-DD format")
    return date.fromisoformat(value)


class TimeRange(BaseModel):
    """A calendar date window with an exclusive end."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")
    start_date: date
    end_date: date

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def valid_date(cls, value: object) -> date:
        return calendar_date(value)

    @model_validator(mode="after")
    def ordered_dates(self):
        if self.start_date >= self.end_date:
            raise ValueError("Time range must start before its exclusive end")
        return self

    @classmethod
    def single_day(cls, day: date):
        if day == date.max:
            raise ValueError("Single-day query must have a representable exclusive end")
        return cls(start_date=day, end_date=day + timedelta(days=1))

    @property
    def day_count(self) -> int:
        return (self.end_date - self.start_date).days

    @property
    def last_day(self) -> date:
        return self.end_date - timedelta(days=1)


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    metric: str = Field(default="category_gmv", min_length=1, max_length=80)
    business_date: date | None = None
    time_range: TimeRange | None = None

    @field_validator("business_date", mode="before")
    @classmethod
    def valid_date(cls, value: object) -> date | None:
        return calendar_date(value) if value is not None else None

    @model_validator(mode="after")
    def one_date_selector(self):
        if (self.business_date is None) == (self.time_range is None) or self.business_date == date.max:
            raise ValueError("Provide either a business date or a half-open date range")
        return self

    @property
    def window(self) -> TimeRange:
        return self.time_range if self.time_range else TimeRange.single_day(self.business_date)


class ExecutionContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    data_source_id: str | None
    time_range: TimeRange
    snapshot_id: str | None = None
    catalog_version: str


class QueryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_rows: RowLimit = 100
    timeout_seconds: int = Field(default=30, strict=True, ge=1, le=300)


class QueryError(BaseModel):
    code: str
    message: str


class QueryResult(BaseModel):
    status: QueryStatus
    metric_id: str | None = None
    metric_version: str | None = None
    metric_status: Literal["candidate", "approved"] | None = None
    business_date: date | None = None
    time_range: TimeRange | None = None
    sql: str | None = None
    partition_sql: str | None = None
    columns: tuple[str, ...] = ()
    rows: tuple[tuple[Cell, ...], ...] = ()
    truncated: bool = False
    elapsed_ms: float
    query_id: str | None = None
    error: QueryError | None = None
