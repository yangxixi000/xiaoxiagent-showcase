"""A narrowly scoped HiveServer2 adapter using the existing Beeline JDBC client."""

import math
import re
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from time import monotonic
from typing import Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import Cell, QueryStatus
from .activity import ACTIVITY_COLUMNS, ActivitySQL
from .asset_read import parse_tsv, plan_asset, schema_columns
from .sql_templates import CATEGORY_COLUMNS, DAU_COLUMNS, CategoryPlan, DauPlan


AUTH_SETTINGS = {
    "hive.security.authorization.enabled": ("true",),
    "hive.server2.authentication": ("LDAP", "PAM", "CUSTOM"),
    "hive.security.authorization.manager": (
        "org.apache.hadoop.hive.ql.security.authorization.plugin.sqlstd.SQLStdHiveAuthorizerFactory",
    ),
    "hive.server2.enable.doAs": ("false",),
}


class HiveFailure(Exception):
    """Expose a category, never the driver's message or arguments."""

    def __init__(self, status: QueryStatus):
        super().__init__(status.value)
        self.status = status


@dataclass(frozen=True)
class HiveRows:
    columns: tuple[str, ...]
    rows: tuple[tuple[Cell, ...], ...]
    query_id: str | None = None


class HiveReadSession(Protocol):
    def partition_exists(self, plan: CategoryPlan | DauPlan | ActivitySQL, timeout: float) -> bool: ...
    def select_categories(self, plan: CategoryPlan, timeout: float) -> HiveRows: ...
    def select_dau(self, plan: DauPlan, timeout: float) -> HiveRows: ...
    def select_activity(self, plan: ActivitySQL, timeout: float) -> HiveRows: ...


class HiveClient(Protocol):
    def open_read_only(self, timeout: float) -> HiveReadSession: ...


class BeelineSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    executable: Path
    host: str = Field(pattern=r"^[A-Za-z0-9.-]+$", max_length=253)
    port: int = Field(ge=1, le=65535)
    username: Literal["xiaoxi_ro"] = "xiaoxi_ro"
    password_file: Path = Field(repr=False, exclude=True)
    tls: bool = True
    data_source_id: str | None = Field(default=None, min_length=1)
    grant_review_ref: str = Field(min_length=1, pattern=r"\S")

    @model_validator(mode="after")
    def safe_connection(self):
        if not self.executable.is_absolute() or not self.password_file.is_absolute():
            raise ValueError("Beeline and password file paths must be absolute")
        if not self.tls and self.host not in {"127.0.0.1", "localhost"}:
            raise ValueError("TLS is required outside loopback")
        return self


class BeelineHiveClient:
    def __init__(self, settings: BeelineSettings):
        self.settings = BeelineSettings.model_validate(settings)

    @property
    def data_source_id(self) -> str:
        return self.settings.data_source_id or f"hiveserver2:{self.settings.host}:{self.settings.port}"

    def _read(self, sql: str, timeout: float) -> str:
        # Callers supply constant probes or a CategoryPlan generated from a validated date.
        settings = self.settings
        url = f"jdbc:hive2://{settings.host}:{settings.port}/default"
        if settings.tls:
            url += ";ssl=true"
        args = [
            str(settings.executable), "-u", url, "-n", settings.username,
            "-w", str(settings.password_file),
            "--silent=true", "--showHeader=true", "--outputformat=tsv2",
            "--nullemptystring=false", "--force=false", "-e", sql,
        ]
        try:
            result = subprocess.run(
                args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            raise HiveFailure(QueryStatus.TIMEOUT) from None
        except (OSError, UnicodeError):
            raise HiveFailure(QueryStatus.EXECUTION_ERROR) from None
        if result.returncode:
            details = result.stderr.casefold()
            if any(text in details for text in (
                "permission denied", "not authorized", "hiveaccesscontrolexception",
                "insufficient privileges", "sqlstate=42501", "state=42501", "state=28000",
                "error validating the login", "authentication failed", "password file",
            )):
                raise HiveFailure(QueryStatus.PERMISSION_DENIED)
            if any(text in details for text in ("timed out", "time limit exceeded", "timeout")):
                raise HiveFailure(QueryStatus.TIMEOUT)
            raise HiveFailure(QueryStatus.EXECUTION_ERROR)
        return result.stdout

    def open_read_only(self, timeout: float) -> HiveReadSession:
        """Check the SQL authorization mode and identity as well as the approved grant review."""
        deadline = monotonic() + timeout
        for key, allowed in AUTH_SETTINGS.items():
            output = self._read(f"SET {key}", remaining_timeout(deadline))
            setting = next(
                (line.partition("=")[2] for line in output.splitlines() if line.startswith(key + "=")),
                None,
            )
            if setting not in allowed:
                raise HiveFailure(QueryStatus.PERMISSION_DENIED)
        user = self._read("SELECT current_user() AS query_identity", remaining_timeout(deadline))
        if user.splitlines() != ["query_identity", self.settings.username]:
            raise HiveFailure(QueryStatus.PERMISSION_DENIED)
        return _BeelineReadSession(self._read, self.settings.username)


CATEGORY_CONVERTERS = (int, float, int, int, str)


class _BeelineReadSession:
    def __init__(self, read: Callable[[str, float], str], verified_user: str):
        self._read = read
        self.verified_user = verified_user

    def inspect_asset(self, catalog, name, day, limit, timeout, *, quality=False):
        plan = plan_asset(catalog, name, day, limit)
        deadline = monotonic() + timeout
        def read(sql):
            return self._read(sql, remaining_timeout(deadline))

        if not quality:
            columns, rows = parse_tsv(read(plan.preview))
            if columns != plan.columns or len(rows) > limit + 1:
                raise ValueError("unexpected asset preview")
            return {"sql": [plan.preview], "columns": columns, "rows": rows[:limit],
                    "truncated": len(rows) > limit, "query_identity": self.verified_user}

        live = schema_columns(read(plan.describe))
        expected = dict(plan.types)
        differences = [{"field": field, "expected": expected.get(field), "observed": live.get(field, {}).get("type")}
                       for field in sorted(set(expected) | live.keys())
                       if expected.get(field) != live.get(field, {}).get("type")]
        statements = [plan.describe]
        rules = [{"id": "schema", "status": "failed" if differences else "passed", "actual": differences}]
        if differences:
            rules += [{"id": rule, "status": "unchecked"} for rule in ("row_count", "partition", "null_keys", "duplicate_rows")]
            return {"sql": statements, "rules": rules, "query_identity": self.verified_user}
        _, rows = parse_tsv(read(plan.counts))
        statements.append(plan.counts)
        if len(rows) != 1 or len(rows[0]) != (3 if plan.key else 1):
            raise ValueError("unexpected asset quality result")
        row_count, *issues = [int(item) for item in rows[0]]
        rules += [{"id": "row_count", "status": "observed", "actual": row_count},
                  {"id": "partition", "status": "passed" if row_count else "no_rows", "actual": row_count}]
        for i, rule in enumerate(("null_keys", "duplicate_rows")):
            rules.append({"id": rule, "status": ("failed" if issues[i] else "passed") if plan.key else "unchecked",
                          "actual": issues[i] if plan.key else None, "fields": plan.key})
        outcome = {"sql": statements, "rules": rules, "query_identity": self.verified_user}
        if any(issues):
            columns, samples = parse_tsv(read(plan.sample))
            statements.append(plan.sample)
            outcome.update(sample_columns=columns, samples=samples[:10])
        return outcome

    def partition_exists(self, plan: CategoryPlan | DauPlan | ActivitySQL, timeout: float) -> bool:
        if isinstance(plan, (ActivitySQL, DauPlan)):
            plan = type(plan).model_validate(plan)
        else:
            plan = CategoryPlan.model_validate(plan)
            if plan.sqlite_demo:
                raise HiveFailure(QueryStatus.PERMISSION_DENIED)
        output = self._read(plan.partition_sql, timeout).splitlines()
        if not output:
            return False
        if output[0] != "partition":
            raise HiveFailure(QueryStatus.EXECUTION_ERROR)
        days = set()
        window = plan.time_range
        for partition in output[1:]:
            if not partition.startswith("dt="):
                raise HiveFailure(QueryStatus.EXECUTION_ERROR)
            try:
                day = date.fromisoformat(partition[3:])
            except ValueError:
                raise HiveFailure(QueryStatus.EXECUTION_ERROR) from None
            if day.isoformat() != partition[3:]:
                raise HiveFailure(QueryStatus.EXECUTION_ERROR)
            if window.start_date <= day < window.end_date:
                days.add(day)
            elif window.day_count == 1:
                raise HiveFailure(QueryStatus.EXECUTION_ERROR)
        return len(days) == window.day_count

    def select_categories(self, plan: CategoryPlan, timeout: float) -> HiveRows:
        plan = CategoryPlan.model_validate(plan)
        if plan.sqlite_demo:
            raise HiveFailure(QueryStatus.PERMISSION_DENIED)
        output = self._read(plan.sql, timeout).splitlines()
        if not output:
            return HiveRows(CATEGORY_COLUMNS, ())
        columns = tuple(output[0].split("\t"))
        if columns != CATEGORY_COLUMNS or len(output) - 1 > plan.max_rows + 1:
            raise HiveFailure(QueryStatus.EXECUTION_ERROR)
        rows = []
        for line in output[1:]:
            fields = line.split("\t")
            if len(fields) != len(columns):
                raise HiveFailure(QueryStatus.EXECUTION_ERROR)
            try:
                day = date.fromisoformat(fields[4])
                if fields[4] != day.isoformat() or not plan.time_range.start_date <= day < plan.time_range.end_date:
                    raise ValueError("Out-of-window Hive result")
                row = tuple(
                    None if value == "NULL" else convert(value)
                    for convert, value in zip(CATEGORY_CONVERTERS, fields, strict=True)
                )
            except ValueError:
                raise HiveFailure(QueryStatus.EXECUTION_ERROR) from None
            if plan.category_id is not None and row[0] != plan.category_id:
                raise HiveFailure(QueryStatus.EXECUTION_ERROR)
            if isinstance(row[1], float) and not math.isfinite(row[1]):
                raise HiveFailure(QueryStatus.EXECUTION_ERROR)
            rows.append(row)
        return HiveRows(columns, tuple(rows))


    def select_dau(self, plan: DauPlan, timeout: float) -> HiveRows:
        plan = DauPlan.model_validate(plan)
        lines = self._read(plan.sql, timeout).splitlines()
        if not lines:
            return HiveRows(DAU_COLUMNS, ())
        if tuple(lines[0].split("\t")) != DAU_COLUMNS or len(lines) > 2:
            raise HiveFailure(QueryStatus.EXECUTION_ERROR)
        if len(lines) == 1:
            return HiveRows(DAU_COLUMNS, ())
        try:
            count, day = lines[1].split("\t")
            if not re.fullmatch(r"[0-9]{1,10}", count) or int(count) >= 2**31 or day != plan.time_range.start_date.isoformat():
                raise ValueError("Invalid DAU result")
        except ValueError:
            raise HiveFailure(QueryStatus.EXECUTION_ERROR) from None
        return HiveRows(DAU_COLUMNS, ((int(count), day),))


    def select_activity(self, plan: ActivitySQL, timeout: float) -> HiveRows:
        plan = ActivitySQL.model_validate(plan)
        raw = self._read(plan.sql, timeout).splitlines()
        if not raw:
            return HiveRows(ACTIVITY_COLUMNS, ())
        if tuple(raw[0].split("\t")) != ACTIVITY_COLUMNS or len(raw) - 1 > plan.max_rows + 1:
            raise HiveFailure(QueryStatus.EXECUTION_ERROR)
        rows, seen = [], set()
        types = (str, str, int, str, int, int, int, float, int, float, str)
        try:
            for line in raw[1:]:
                row = tuple(None if value == "NULL" else converter(value)
                            for value, converter in zip(line.split("\t"), types, strict=True))
                plan.validate_row(row)
                key = (row[0], row[1], row[2], row[-1])
                if key in seen:
                    raise ValueError("Duplicate activity grain")
                seen.add(key)
                rows.append(row)
        except (ValueError, TypeError, ArithmeticError):
            raise HiveFailure(QueryStatus.EXECUTION_ERROR) from None
        return HiveRows(ACTIVITY_COLUMNS, tuple(rows))


def remaining_timeout(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise HiveFailure(QueryStatus.TIMEOUT)
    return remaining
