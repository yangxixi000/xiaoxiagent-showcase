"""Read verified isolated publications into the existing Catalog, leaving the baseline intact."""

import json
import re

from app.catalog import Catalog
from app.query.activity import ACTIVITY_TABLE


def with_activity_schedule(catalog, runtime):
    source = catalog.get_sql_source("user_activity")
    table = catalog.get_table(ACTIVITY_TABLE)
    if source is None or table is None:
        raise ValueError("baseline activity catalog must exist before the scheduler is enabled")
    records = scheduled_receipts(runtime, source.sha256, catalog.snapshot.data_source_id)
    tables = tuple(item.model_copy(update={"observed_partitions": tuple("dt=" + day for day in sorted(records))})
                   if item.name == ACTIVITY_TABLE else item for item in catalog.snapshot.tables)
    return Catalog(catalog.snapshot.model_copy(update={"tables": tables, "activity_publication": "scheduled"}))


def scheduled_receipts(runtime, sql_sha, source):
    records = {}
    for path in (runtime / "activity-daily" / "verified").glob("????-??-??.json"):
        if (path.parent.parent / "pending" / path.name).exists():
            continue
        receipt = json.loads(path.read_text())
        run_id, day = receipt["run_id"], receipt["day"]
        if (not re.fullmatch(r"[a-f0-9]{32}", run_id) or day != path.stem or
                (receipt["data_source_id"], receipt["sql_sha256"], receipt["table"]) !=
                (source, sql_sha, "spark_release.user_activity_scheduled_v1") or
                receipt["location"] != f"/spark-lab/warehouse/parallel/activity-daily/{run_id}/orc" or
                not receipt["days"] or receipt["days"][-1] != day or
                not receipt["independent_application_id"] or not re.fullmatch(r"[a-f0-9]{64}", receipt["orc_sha256"])):
            raise ValueError("unrecognized verified schedule receipt")
        records[day] = receipt
    return records
