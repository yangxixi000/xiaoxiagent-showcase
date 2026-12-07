"""Read the warehouse catalog without opening a Hive or scheduler connection."""

from collections import deque
from datetime import datetime
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Callable, TypeVar
from unicodedata import normalize

from .models import (
    DEMO_SOURCE, CatalogSnapshot, Column, FieldLineage, FieldRef, JoinRelationship, LocatedEvidence, Metric,
    MetricLineage, RelationshipVerification, SqlCheck, SqlSource, Table, TableLineage, VerificationScope,
)


def _key(value: str) -> str:
    return " ".join(normalize("NFKC", value).casefold().split())


def _index(records, key):
    indexed = {}
    for record in records:
        name = key(record)
        if name in indexed:
            raise ValueError(f"Duplicate catalog key: {name}")
        indexed[name] = record
    return indexed


Edge = TypeVar("Edge", TableLineage, FieldLineage)
Node = TypeVar("Node", str, FieldRef)


def _upstream(
    start: Node, relations: tuple[Edge, ...], sources: Callable[[Edge], tuple[Node, ...]],
) -> tuple[Edge, ...]:
    pending = deque([start])
    seen = {start}
    found = []
    while pending:
        target = pending.popleft()
        for relation in relations:
            if relation.target != target:
                continue
            found.append(relation)
            if relation.status != "verified":
                continue
            for source in sources(relation):
                if source not in seen:
                    seen.add(source)
                    pending.append(source)
    return tuple(found)


class Catalog:
    def __init__(self, snapshot: CatalogSnapshot, *, artifact_root: Path | None = None):
        snapshot = CatalogSnapshot.model_validate(snapshot)
        self.snapshot = snapshot
        self.version = sha256(snapshot.model_dump_json().encode()).hexdigest()
        self._artifact_root = artifact_root if artifact_root is not None else Path(__file__).resolve().parents[2]
        self._tables = _index(snapshot.tables, lambda table: _key(table.name))
        self._columns = {
            table.name: _index(table.columns, lambda column: _key(column.name))
            for table in snapshot.tables
        }
        self._sources = _index(snapshot.sources, lambda source: source.source_id)
        self._evidence = _index(snapshot.evidence, lambda evidence: evidence.evidence_id)
        self._relations = _index(
            (*snapshot.table_lineage, *snapshot.field_lineage, *snapshot.join_relationships), lambda relation: relation.relation_id,
        )
        _index(snapshot.metrics, lambda metric: (metric.metric_id, metric.version))
        _index(snapshot.relationship_verifications, lambda item: item.verification_id)
        _index(snapshot.relationship_verifications, lambda item: (item.relationship_id, item.scope, item.checked_at))
        self._metrics = {}
        for metric in snapshot.metrics:
            if metric.status == "retired":
                continue
            for label in (metric.metric_id, metric.name, *metric.aliases):
                key = _key(label)
                matches = self._metrics.setdefault(key, [])
                if metric not in matches:
                    matches.append(metric)
        self._validate_references()

    @property
    def verified_sql_kinds(self) -> frozenset[str]:
        if self.snapshot.data_source_id == DEMO_SOURCE:
            return frozenset({"demo_sql"})
        return frozenset({"scheduler_job", "spark_job"})

    def _validate_references(self) -> None:
        for table in self.snapshot.tables:
            if table.name.split(".", 1)[0] != table.layer.lower():
                raise ValueError(f"Incorrect layer for {table.name}")
            if table.observed_partitions and not table.partition_keys:
                raise ValueError(f"Observed partitions without a key: {table.name}")
            for key in table.grain_keys:
                self._require_field(FieldRef(table=table.name, name=key))
            if len(set(table.grain_keys)) != len(table.grain_keys):
                raise ValueError(f"Duplicate grain key on {table.name}")
        for join in self.snapshot.join_relationships:
            for field in (*join.source_keys, *join.target_keys):
                self._require_field(field)
            self._locate_evidence(join.uniqueness_evidence_ids)
        for item in self.snapshot.relationship_verifications:
            relation = self._relations.get(item.relationship_id)
            if not isinstance(relation, JoinRelationship) or (
                item.source_table, item.target_table, item.source_keys, item.target_keys
            ) != (relation.source_table, relation.target_table, relation.source_keys, relation.target_keys):
                raise ValueError(f"Relationship verification does not match registered join: {item.verification_id}")
            evidence = self._locate_evidence(item.evidence_ids)
            if set(item.evidence_ids) != set(relation.evidence_ids) or any(
                source.source.kind != "scheduler_job" for source in evidence
            ):
                raise ValueError(f"Relationship verification must cite the registered predicate: {item.verification_id}")
        for metric in self.snapshot.metrics:
            for field in (metric.output, *metric.dimensions, *metric.filter_fields):
                self._require_field(field)
            self._locate_evidence(metric.evidence_ids)
        for evidence in self._evidence.values():
            if evidence.source_id not in self._sources:
                raise ValueError(f"Unknown SQL source: {evidence.source_id}")
            if evidence.unique_key and (
                len(set(evidence.unique_key)) != len(evidence.unique_key)
                or any(field.table != evidence.unique_key[0].table for field in evidence.unique_key)
            ):
                raise ValueError(f"Invalid unique key evidence: {evidence.evidence_id}")
            for field in evidence.unique_key:
                self._require_field(field)
        for relation in self.snapshot.table_lineage:
            for name in (relation.source, relation.target):
                if name not in self._columns:
                    raise ValueError(f"Unknown lineage table: {name}")
        known_metric_ids = {metric.metric_id for metric in self.snapshot.metrics}
        for relation in self.snapshot.field_lineage:
            if relation.metric_id is not None and relation.metric_id not in known_metric_ids:
                raise ValueError("Field lineage references an unknown metric ID")
            self._require_field(relation.target)
            for field in relation.inputs:
                self._require_field(field.column)
            if relation.status == "verified" and not relation.expression:
                raise ValueError(f"Missing verified field expression: {relation.relation_id}")
        for relation in self._relations.values():
            evidence = self._locate_evidence(relation.evidence_ids)
            if relation.status == "verified" and (
                not evidence or any(item.source.kind not in self.verified_sql_kinds for item in evidence)
            ):
                raise ValueError(f"Verified lineage requires SQL evidence for this data source: {relation.relation_id}")

    def _require_field(self, field: FieldRef) -> None:
        if field.table not in self._columns or field.name not in self._columns[field.table]:
            raise ValueError(f"Unknown lineage or metric field: {field.table}.{field.name}")

    def _locate_evidence(self, ids: tuple[str, ...]) -> tuple[LocatedEvidence, ...]:
        located = []
        for evidence_id in ids:
            evidence = self._evidence.get(evidence_id)
            if evidence is None or evidence.source_id not in self._sources:
                raise ValueError(f"Unresolvable SQL evidence: {evidence_id}")
            located.append(LocatedEvidence(evidence=evidence, source=self._sources[evidence.source_id]))
        return tuple(located)

    def find_metrics(self, name: str) -> tuple[Metric, ...]:
        return tuple(self._metrics.get(_key(name), ()))

    def find_metric(self, name: str, version: str | None = None) -> Metric | None:
        matches = [metric for metric in self.find_metrics(name) if version is None or metric.version == version]
        return matches[0] if len(matches) == 1 else None

    def get_join_relationships(self, source: str | None = None) -> tuple[JoinRelationship, ...]:
        return tuple(join for join in self.snapshot.join_relationships
                     if source is None or join.source_table == source)

    def get_relationship_verifications(self, relation_id: str) -> tuple[RelationshipVerification, ...]:
        return tuple(item for item in self.snapshot.relationship_verifications if item.relationship_id == relation_id)

    def latest_relationship_verification(
        self, relation_id: str, scope: VerificationScope, as_of: datetime,
    ) -> RelationshipVerification | None:
        """An expired or adverse latest result may not be hidden by an earlier pass."""
        return max(
            (item for item in self.get_relationship_verifications(relation_id)
             if item.scope == scope and item.checked_at <= as_of),
            key=lambda item: item.checked_at, default=None,
        )

    def get_join_uniqueness_evidence(self, relation: JoinRelationship) -> tuple[LocatedEvidence, ...]:
        return self._locate_evidence(relation.uniqueness_evidence_ids)

    def get_table(self, name: str) -> Table | None:
        return self._tables.get(_key(name))

    def get_column(self, table: str, name: str) -> Column | None:
        found = self.get_table(table)
        return self._columns[found.name].get(_key(name)) if found else None

    def get_table_lineage(self, table: str) -> tuple[TableLineage, ...]:
        found = self.get_table(table)
        if found is None:
            return ()
        return _upstream(found.name, self.snapshot.table_lineage, lambda edge: (edge.source,))

    def get_field_lineage(self, table: str, name: str, *, metric_id: str | None = None) -> tuple[FieldLineage, ...]:
        found = self.get_table(table)
        column = self.get_column(table, name)
        if found is None or column is None:
            return ()
        start = FieldRef(table=found.name, name=column.name)
        edges = self.snapshot.field_lineage
        if metric_id is not None:
            edges = tuple(edge for edge in edges if edge.metric_id in {None, metric_id})
        return _upstream(start, edges, lambda edge: tuple(item.column for item in edge.inputs))

    def get_metric_lineage(self, name: str, version: str | None = None) -> MetricLineage | None:
        metric = self.find_metric(name, version)
        if metric is None:
            return None
        return MetricLineage(
            tables=self.get_table_lineage(metric.output.table),
            fields=self.get_field_lineage(metric.output.table, metric.output.name, metric_id=metric.metric_id),
        )

    def get_evidence(self, record_id: str, version: str | None = None) -> tuple[LocatedEvidence, ...]:
        """Resolve SQL locations by relation ID or active metric ID."""
        record = self._relations.get(record_id) or self.find_metric(record_id, version)
        return self._locate_evidence(record.evidence_ids) if record else ()

    def get_sql_source(self, source_id: str) -> SqlSource | None:
        return self._sources.get(source_id)

    def replay_artifacts_match(self, verification: RelationshipVerification) -> bool:
        replay = verification.replay_artifacts
        if replay is None:
            return True
        root = self._artifact_root / "data/catalog-snapshots" / replay.manifest_sha256
        # Check inside the hash-addressed directory only. Symlinks cannot redirect a proof to other files.
        return all(
            _check_digest(root, name, digest, follow_symlinks=False).status == "unchanged"
            for name, digest in (("snapshot.json", replay.manifest_sha256),
                                 (Path(replay.statement_path).name, replay.statement_sha256))
        )

    def check_sql_source(self, source_id: str, root: Path) -> SqlCheck:
        """Compare the captured version against the supplied source directory."""
        source = self._sources[source_id]
        return _check_digest(root, source.path, source.sha256)


def _check_digest(root: Path, relative_path: str, expected: str, *, follow_symlinks: bool = True) -> SqlCheck:
    try:
        original = (root / relative_path).absolute()
        path = original.resolve()
        if not path.is_relative_to(root.resolve()) or (not follow_symlinks and path != original):
            return SqlCheck(status="unreadable", expected_sha256=expected)
        if not path.exists():
            return SqlCheck(status="missing", expected_sha256=expected)
        if not path.is_file():
            return SqlCheck(status="unreadable", expected_sha256=expected)
        with path.open("rb") as handle:
            actual = file_digest(handle, "sha256").hexdigest()
    except FileNotFoundError:
        return SqlCheck(status="missing", expected_sha256=expected)
    except (OSError, RuntimeError):
        return SqlCheck(status="unreadable", expected_sha256=expected)
    return SqlCheck(status="unchanged" if actual == expected else "changed",
                    expected_sha256=expected, actual_sha256=actual)


def load_catalog(path: Path | None = None) -> Catalog:
    if path is None:
        path = Path(__file__).with_name("category_gmv.json")
    return Catalog(CatalogSnapshot.model_validate_json(path.read_bytes()))
