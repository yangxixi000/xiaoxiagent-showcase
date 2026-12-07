"""Typed fields for the task-one catalog snapshot and SQL evidence."""

from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator


Verification = Literal["verified", "inferred", "unknown"]
RELATIONSHIP_EVIDENCE_MAX_AGE = timedelta(days=30)
ODS_REPLAY_SOURCE = "hive-dw-ods-key-replay"


DEMO_SOURCE = "xiaoxi-demo-sqlite"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Column(Record):
    name: str
    hive_type: str
    partition_key: bool = False


class Table(Record):
    name: str
    layer: Literal["ODS", "DIM", "DWD", "DWS", "ADS"]
    grain: str
    grain_status: Verification
    columns: tuple[Column, ...]
    observed_partitions: tuple[str, ...]
    grain_keys: tuple[str, ...] = ()

    @property
    def partition_keys(self) -> tuple[str, ...]:
        return tuple(column.name for column in self.columns if column.partition_key)


class FieldRef(Record, revalidate_instances="always"):
    table: str
    name: str


class Metric(Record):
    metric_id: str
    name: str
    aliases: tuple[str, ...]
    version: str
    status: Literal["candidate", "approved", "retired"]
    output: FieldRef
    dimensions: tuple[FieldRef, ...]
    grain: str
    definition: str
    expression: str
    filters: tuple[str, ...]
    limitations: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    filter_fields: tuple[FieldRef, ...] = ()
    family: str | None = None
    window_type: str | None = None


class SqlSource(Record):
    source_id: str
    kind: Literal["scheduler_job", "spark_job", "dbeaver_draft", "demo_sql"]
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    note: str

    @field_validator("path")
    @classmethod
    def relative_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or not path.parts or ".." in path.parts or "\\" in value:
            raise ValueError("SQL source path must be relative to its configured root")
        return value


class Evidence(Record):
    evidence_id: str
    source_id: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    note: str
    # Only register a globally unique key here if the cited SQL guarantees it.
    unique_key: tuple[FieldRef, ...] = ()

    @model_validator(mode="after")
    def ordered_lines(self):
        if self.end_line < self.start_line:
            raise ValueError("SQL evidence line range is reversed")
        return self


class LocatedEvidence(Record):
    evidence: Evidence
    source: SqlSource


class Relation(Record):
    relation_id: str
    status: Verification
    origin: Literal["manual"] | None = None
    evidence_ids: tuple[str, ...]
    note: str


class JoinRelationship(Relation):
    """A directional, catalogued join predicate and its separate cardinality evidence."""

    source_keys: tuple[FieldRef, ...] = Field(min_length=1)
    target_keys: tuple[FieldRef, ...] = Field(min_length=1)
    cardinality: Literal["one_to_one", "many_to_one", "one_to_many", "many_to_many", "unknown"]
    uniqueness_evidence_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def compatible_keys(self):
        if (len(self.source_keys) != len(self.target_keys)
                or len(set(self.source_keys)) != len(self.source_keys)
                or len(set(self.target_keys)) != len(self.target_keys)
                or any(field.table != self.source_keys[0].table for field in self.source_keys)
                or any(field.table != self.target_keys[0].table for field in self.target_keys)):
            raise ValueError("Join keys must be paired and belong to one table on each side")
        return self

    @property
    def source_table(self) -> str:
        return self.source_keys[0].table

    @property
    def target_table(self) -> str:
        return self.target_keys[0].table


class VerificationScope(Record, revalidate_instances="always"):
    data_source: str = Field(min_length=1)
    snapshot_id: str | None = Field(default=None, min_length=1)
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def ordered_dates(self):
        if self.start_date > self.end_date:
            raise ValueError("Verification start date must not follow its end date")
        return self


RowCount = Annotated[int, Field(strict=True, ge=0)]


class RelationshipCounts(Record, revalidate_instances="always"):
    source_rows: RowCount
    target_rows: RowCount
    source_null_keys: RowCount
    target_null_keys: RowCount
    target_duplicate_keys: RowCount
    orphan_source_rows: RowCount
    joined_rows: RowCount
    fanout_source_rows: RowCount
    completed_fanout_source_rows: RowCount

    @model_validator(mode="after")
    def consistent_counts(self):
        if (
            self.source_null_keys + self.orphan_source_rows + self.fanout_source_rows > self.source_rows
            or 2 * self.target_duplicate_keys + self.target_null_keys > self.target_rows
            or not self.completed_fanout_source_rows <= self.fanout_source_rows <= self.joined_rows - self.source_rows
        ):
            raise ValueError("Counts are inconsistent for a left join")
        return self

    @property
    def safe_many_to_one(self) -> bool:
        return (
            self.source_rows > 0 and self.target_rows > 0 and self.joined_rows == self.source_rows
            and not any((self.source_null_keys, self.target_null_keys, self.target_duplicate_keys,
                         self.orphan_source_rows, self.fanout_source_rows))
        )


class ReplayArtifacts(Record, revalidate_instances="always"):
    """References to immutable local artifacts holding the exact input and executed SQL."""

    manifest_path: str
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    statement_path: str
    statement_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("manifest_path", "statement_path")
    @classmethod
    def relative_path(cls, value: str) -> str:
        return SqlSource.relative_path(value)


class RelationshipVerification(Record, revalidate_instances="always"):
    verification_id: str = Field(min_length=1)
    relationship_id: str = Field(min_length=1)
    source_table: str
    target_table: str
    source_keys: tuple[FieldRef, ...] = Field(min_length=1)
    target_keys: tuple[FieldRef, ...] = Field(min_length=1)
    expected_cardinality: Literal["many_to_one"] = "many_to_one"
    checked_at: AwareDatetime
    query_identity: str = Field(min_length=1)
    valid_until: AwareDatetime | None = None
    scope: VerificationScope
    sql: tuple[str, ...] = Field(min_length=1)
    evidence_ids: tuple[str, ...] = Field(min_length=1)
    conclusion: Literal["passed", "failed", "unavailable"]
    reason: str = Field(min_length=1)
    counts: RelationshipCounts | None = None
    replay_artifacts: ReplayArtifacts | None = None

    @model_validator(mode="after")
    def defensible_conclusion(self):
        replay = self.replay_artifacts
        if replay is not None:
            folder = PurePosixPath("data/catalog-snapshots") / replay.manifest_sha256
            statement = PurePosixPath(replay.statement_path)
            if self.scope.snapshot_id != "sha256:" + replay.manifest_sha256:
                raise ValueError("Replay artifact digest must match the verification snapshot")
            if (PurePosixPath(replay.manifest_path) != folder / "snapshot.json"
                    or statement.parent != folder or statement.suffix != ".sql"):
                raise ValueError("Replay artifacts must belong to their content-addressed snapshot directory")
        if self.conclusion == "passed" and self.scope.data_source == ODS_REPLAY_SOURCE and replay is None:
            raise ValueError("Passed ODS replay evidence requires a snapshot and the executed SQL artifacts")
        if self.conclusion == "unavailable":
            if self.counts is not None or self.valid_until is not None:
                raise ValueError("Unavailable evidence must not report measured counts or a validity window")
        elif (self.counts is None or self.scope.snapshot_id is None or self.valid_until is None
              or self.valid_until <= self.checked_at
              or (self.conclusion == "passed") != self.counts.safe_many_to_one):
            raise ValueError("Measured evidence must match its counts, snapshot and validity window")
        if (self.valid_until is not None
                and self.valid_until > self.checked_at.astimezone(timezone.utc) + RELATIONSHIP_EVIDENCE_MAX_AGE):
            raise ValueError("Relationship evidence cannot be valid for more than 30 days")
        return self


class TableLineage(Relation):
    source: str
    target: str


class FieldInput(Record):
    column: FieldRef
    role: Literal["value", "join_key", "row_filter", "group_by", "rank_by"]


class FieldLineage(Relation):
    metric_id: str | None = None
    target: FieldRef
    inputs: tuple[FieldInput, ...]
    expression: str | None


class MetricLineage(Record):
    tables: tuple[TableLineage, ...]
    fields: tuple[FieldLineage, ...]


class SqlCheck(Record):
    status: Literal["unchanged", "changed", "missing", "unreadable"]
    expected_sha256: str
    actual_sha256: str | None = None


class CatalogSnapshot(Record, revalidate_instances="always"):
    activity_publication: Literal["baseline", "scheduled"] = "baseline"
    captured_at: datetime
    data_source_id: str | None = None
    metadata_commands: tuple[str, ...]
    tables: tuple[Table, ...]
    metrics: tuple[Metric, ...]
    sources: tuple[SqlSource, ...]
    evidence: tuple[Evidence, ...]
    table_lineage: tuple[TableLineage, ...]
    field_lineage: tuple[FieldLineage, ...]
    join_relationships: tuple[JoinRelationship, ...] = ()
    relationship_verifications: tuple[RelationshipVerification, ...] = ()
