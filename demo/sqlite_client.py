"""Read-only adapter for the showcase. All synthetic warehouse data lives in memory."""

import csv
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic

from app.query.hive_client import HiveFailure, HiveRows
from app.query.models import QueryStatus
from app.catalog.models import DEMO_SOURCE
from app.query.sql_templates import CategoryPlan

FIXTURES = Path(__file__).with_name("fixtures")


class DemoClient:
    data_source_id = DEMO_SOURCE

    def __init__(self) -> None:
        with (FIXTURES / "orders.csv").open(encoding="utf-8", newline="") as source:
            self.orders = tuple(
                (row["order_id"], int(row["category_id"]), float(row["order_price"]), row["order_status"], row["dt"])
                for row in csv.DictReader(source)
            )
        self.transformation = (FIXTURES / "category_gmv.sql").read_text(encoding="utf-8")

    def open_read_only(self, timeout: float):
        if timeout <= 0:
            raise HiveFailure(QueryStatus.TIMEOUT)
        return DemoReadSession(self.orders, self.transformation)


class DemoReadSession:
    def __init__(self, orders, transformation: str) -> None:
        self.orders = orders
        self.transformation = transformation

    @contextmanager
    def _database(self, timeout: float):
        deadline = monotonic() + timeout
        with closing(sqlite3.connect(":memory:")) as database:
            database.set_progress_handler(lambda: monotonic() >= deadline, 100)
            try:
                for schema in ("ods", "dwd", "ads"):
                    database.execute(f"ATTACH DATABASE ':memory:' AS {schema}")
                database.execute("""
                    CREATE TABLE ods.order_info (
                        order_id TEXT, category_id INTEGER, order_price REAL, order_status TEXT, dt TEXT
                    )
                """)
                database.executemany("INSERT INTO ods.order_info VALUES (?, ?, ?, ?, ?)", self.orders)
                database.executescript(self.transformation)
                database.execute("PRAGMA query_only = ON")
                yield database
                if monotonic() >= deadline:
                    raise HiveFailure(QueryStatus.TIMEOUT)
            except sqlite3.Error as error:
                status = QueryStatus.TIMEOUT if error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT else QueryStatus.EXECUTION_ERROR
                raise HiveFailure(status) from None

    @staticmethod
    def _require_category_plan(plan: CategoryPlan) -> None:
        if type(plan) is not CategoryPlan or not plan.sqlite_demo or plan.ads_schema != "ads":
            raise HiveFailure(QueryStatus.PERMISSION_DENIED)
        CategoryPlan.model_validate(plan)

    def partition_exists(self, plan: CategoryPlan, timeout: float) -> bool:
        self._require_category_plan(plan)
        with self._database(timeout) as database:
            partitions = database.execute(plan.partition_sql).fetchall()
            return len(partitions) == plan.time_range.day_count

    def select_categories(self, plan: CategoryPlan, timeout: float) -> HiveRows:
        self._require_category_plan(plan)
        with self._database(timeout) as database:
            cursor = database.execute(plan.sql)
            return HiveRows(tuple(item[0] for item in cursor.description), tuple(cursor))

    def select_dau(self, plan, timeout: float) -> HiveRows:
        raise HiveFailure(QueryStatus.PERMISSION_DENIED)

    def select_activity(self, plan, timeout: float) -> HiveRows:
        raise HiveFailure(QueryStatus.PERMISSION_DENIED)
