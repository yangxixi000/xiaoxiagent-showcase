"""SQLite journal for warehouse runs. State and corresponding SSE events commit together."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .execution_view import step_view


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    question TEXT NOT NULL,
    follow_up_to TEXT REFERENCES runs(run_id),
    data_source_id TEXT,
    status TEXT NOT NULL,
    message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS steps (
    step_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    elapsed_ms REAL,
    detail TEXT,
    parent_step_id TEXT REFERENCES steps(step_id)
);
CREATE INDEX IF NOT EXISTS steps_by_run ON steps(run_id);
CREATE TABLE IF NOT EXISTS run_events (
    event_id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    step_id TEXT REFERENCES steps(step_id),
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    start_detail TEXT
);
CREATE INDEX IF NOT EXISTS events_by_run ON run_events(run_id, event_id);
CREATE TABLE IF NOT EXISTS quality_checks (
    check_id TEXT PRIMARY KEY,
    data_source_id TEXT NOT NULL,
    asset TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quality_checks_by_asset ON quality_checks(data_source_id, asset, checked_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RunStore:
    def __init__(self, path: Path, *, read_only: bool = False):
        self.path = path
        self.read_only = read_only

    @contextmanager
    def _connect(self):
        if self.read_only:
            db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        else:
            db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if "parent_step_id" not in {column["name"] for column in db.execute("PRAGMA table_info(steps)")}:
                db.execute("ALTER TABLE steps ADD COLUMN parent_step_id TEXT REFERENCES steps(step_id)")
            if "start_detail" not in {column["name"] for column in db.execute("PRAGMA table_info(run_events)")}:
                db.execute("ALTER TABLE run_events ADD COLUMN start_detail TEXT")
            if "data_source_id" not in {column["name"] for column in db.execute("PRAGMA table_info(runs)")}:
                db.execute("ALTER TABLE runs ADD COLUMN data_source_id TEXT")

    def save_quality_check(self, source: str, asset: str, detail: dict) -> dict:
        result = {**detail, "check_id": uuid4().hex, "checked_at": _now()}
        with self._connect() as db:
            db.execute("INSERT INTO quality_checks VALUES (?, ?, ?, ?, ?)",
                       (result["check_id"], source, asset, result["checked_at"],
                        json.dumps(result, ensure_ascii=False, allow_nan=False)))
        return result

    def quality_checks(self, source: str, asset: str | None = None, *, check_id: str | None = None) -> list[dict]:
        sql, args = "SELECT detail FROM quality_checks WHERE data_source_id=?", [source]
        if asset is not None:
            sql += " AND asset=?"
            args.append(asset)
        if check_id is not None:
            sql += " AND check_id=?"
            args.append(check_id)
        with self._connect() as db:
            return [json.loads(row[0]) for row in db.execute(sql + " ORDER BY checked_at DESC LIMIT 30", args)]

    @staticmethod
    def _append(db, run_id, kind, status, step_id=None, start_detail=None):
        db.execute(
            "INSERT INTO run_events (run_id, step_id, kind, status, start_detail) VALUES (?, ?, ?, ?, ?)",
            (run_id, step_id, kind, status, start_detail),
        )

    def start_run(self, question: str, follow_up_to: str | None = None, *, data_source_id: str | None = None) -> str:
        run_id = uuid4().hex
        with self._connect() as db:
            db.execute(
                """INSERT INTO runs (run_id, question, follow_up_to, status, started_at, data_source_id)
                   VALUES (?, ?, ?, 'running', ?, ?)""",
                (run_id, question, follow_up_to, _now(), data_source_id),
            )
            self._append(db, run_id, "run_started", "running")
        return run_id

    def start_step(
        self, run_id: str, name: str, parent_step_id: str | None = None, *, detail: dict | None = None,
    ) -> str:
        step_id = uuid4().hex
        encoded = json.dumps(detail, ensure_ascii=False, allow_nan=False) if detail is not None else None
        with self._connect() as db:
            db.execute(
                """INSERT INTO steps (step_id, run_id, name, status, started_at, parent_step_id, detail)
                   VALUES (?, ?, ?, 'running', ?, ?, ?)""",
                (step_id, run_id, name, _now(), parent_step_id, encoded),
            )
            kind = "phase_started" if parent_step_id else "step_started"
            self._append(db, run_id, kind, "running", step_id, start_detail=encoded)
        return step_id

    def finish_step(self, run_id: str, step_id: str, status: str, elapsed_ms: float, detail: dict) -> None:
        with self._connect() as db:
            updated = db.execute(
                """UPDATE steps SET status=?, finished_at=?, elapsed_ms=?, detail=?
                   WHERE run_id=? AND step_id=? AND status='running'""",
                (status, _now(), elapsed_ms, json.dumps(detail, ensure_ascii=False, allow_nan=False),
                 run_id, step_id),
            )
            if updated.rowcount != 1:
                raise ValueError("Step is not running")
            parent = db.execute("SELECT parent_step_id FROM steps WHERE step_id=?", (step_id,)).fetchone()
            self._append(db, run_id, "phase_finished" if parent[0] else "step_finished", status, step_id)

    def finish_run(self, run_id: str, status: str, message: str) -> None:
        with self._connect() as db:
            updated = db.execute(
                """UPDATE runs SET status=?, message=?, finished_at=?
                   WHERE run_id=? AND status='running'""",
                (status, message, _now(), run_id),
            )
            if updated.rowcount:
                self._append(db, run_id, "run_finished", status)

    def get(self, run_id: str) -> dict | None:
        with self._connect() as db:
            db.execute("BEGIN")
            run = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if run is None:
                return None
            steps = db.execute(
                "SELECT * FROM steps WHERE run_id=? ORDER BY rowid", (run_id,),
            ).fetchall()
        top_level = []
        indexed = {}
        for row in steps:
            step = {**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else None}
            step.update(step_view(step))
            step["phases"] = []
            indexed[step["step_id"]] = step
            if row["parent_step_id"]:
                indexed[row["parent_step_id"]]["phases"].append(step)
            else:
                top_level.append(step)
        return {**dict(run), "steps": top_level}

    def conversation(self, run_id: str) -> list[dict]:
        """Return up to forty turns on the selected branch without loading Hive results."""
        with self._connect() as db:
            rows = db.execute(
                """WITH RECURSIVE parents(run_id, depth) AS (
                       SELECT run_id, 1 FROM runs WHERE run_id=?
                       UNION ALL
                       SELECT r.follow_up_to, p.depth + 1
                       FROM parents p JOIN runs r ON r.run_id=p.run_id
                       WHERE r.follow_up_to IS NOT NULL AND p.depth < 40
                   )
                   SELECT r.*, (SELECT json_extract(s.detail, '$.answer')
                       FROM steps s WHERE s.run_id = r.run_id AND s.name = 'llm_answer' AND s.status = 'success'
                       ORDER BY s.rowid DESC LIMIT 1) AS answer
                   FROM parents p JOIN runs r ON r.run_id=p.run_id ORDER BY p.depth DESC""",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def event_page(self, run_id: str, after: int) -> tuple[list[dict], bool]:
        with self._connect() as db:
            db.execute("BEGIN")
            rows = db.execute(
                """SELECT e.*, s.parent_step_id, s.name AS step_name, s.started_at,
                          s.finished_at, s.elapsed_ms, s.detail
                   FROM run_events e LEFT JOIN steps s ON s.step_id=e.step_id
                   WHERE e.run_id=? AND e.event_id>? ORDER BY e.event_id""",
                (run_id, after),
            ).fetchall()
            run = db.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
        events = []
        for row in rows:
            event = dict(row)
            step = None
            if row["step_id"] is not None:
                running = row["status"] == "running"
                detail = row["start_detail"] if running else row["detail"]
                payload = json.loads(detail) if detail else None
                original = payload
                if row["step_name"] == "query" and not row["parent_step_id"]:
                    # Keep model tool progress in SSE. Result rows are served by the run detail endpoint.
                    payload = ({key: payload[key] for key in (
                        "tool_name", "provider_requested", "tool_call_id", "arguments", "observation_summary", "next_action", "error",
                        "decision_id", "backend", "schema_status", "error_code",
                    ) if key in payload} if payload and payload.get("provider_requested") else None)
                step = {
                    "run_id": run_id, "step_id": row["step_id"], "name": row["step_name"], "status": row["status"],
                    "parent_step_id": row["parent_step_id"], "started_at": row["started_at"],
                    "finished_at": None if running else row["finished_at"],
                    "elapsed_ms": None if running else row["elapsed_ms"],
                    "detail": payload,
                }
                step.update(step_view(step, original or {}))
            for key in ("started_at", "finished_at", "elapsed_ms", "detail", "start_detail"):
                event.pop(key)
            event["step"] = step
            events.append(event)
        return events, run is not None and run["status"] != "running"
