import json
import sqlite3
from threading import Event
import time
from datetime import date, datetime, timezone
from functools import partial

import pytest
from fastapi.testclient import TestClient

from app.catalog import Catalog
from fixtures import hive_fixture_catalog
from app.catalog.models import VerificationScope
from app.query import QueryService, QueryStatus, plan_query
from app.query.hive_client import HiveFailure, HiveRows
from app.query.sql_templates import CATEGORY_COLUMNS
from app.warehouse.agent import WarehouseAgent, parse_intent
from app.warehouse.run_store import RunStore
from app.warehouse.web_api import catalog_overview, create_app


QUESTION = "查询 2026-07-03 各商品分类的成交额。"
FIXTURE_ROWS = ((11, 49.75, 2, 1, "2026-07-03"), (22, 12.75, 1, 2, "2026-07-03"))


class TestConnection:
    __test__ = False

    def __init__(self, *, partition=True, rows=FIXTURE_ROWS, failure=None):
        self.partition = partition
        self.rows = rows
        self.failure = failure
        self.calls = []

    def open_read_only(self, timeout):
        self.calls.append("authorize")
        if self.failure:
            raise HiveFailure(self.failure)
        return self

    def partition_exists(self, plan, timeout):
        self.calls.append("partition")
        return self.partition

    def select_categories(self, plan, timeout):
        self.calls.append("query")
        return HiveRows(CATEGORY_COLUMNS, self.rows)


def client_for(path, connection):
    catalog = hive_fixture_catalog()
    store = RunStore(path)
    agent = WarehouseAgent(catalog, QueryService(catalog, connection), store)
    return TestClient(create_app(store, agent))


def run_events(client, run_id, *, after=None):
    headers = {} if after is None else {"Last-Event-ID": str(after)}
    response = client.get(f"/api/runs/{run_id}/events", headers=headers)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    return [json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: ")]


def start(client, question=QUESTION, **body):
    response = client.post("/api/runs", json={"question": question, **body})
    assert response.status_code == 202
    return response.json()["run_id"]


def finished_run(client, run_id):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        run = response.json()
        if run["status"] != "running":
            return run
        time.sleep(.01)
    pytest.fail("Run did not finish")


@pytest.mark.parametrize("question", [
    QUESTION, "查2026年7月3日的商品分类 GMV", "2026/7/3 按品类看成交金额",
])
def test_parser_resolves_known_metric_and_day(question):
    intent = parse_intent(question, hive_fixture_catalog())
    assert intent.status == "ready"
    assert (intent.metric_id, intent.dimension) == ("category_gmv", "category_id")
    assert intent.business_date == date(2026, 7, 3)


@pytest.mark.parametrize("question", [
    "各分类成交额", "查 2026-07-03 成交额", "查 2026-02-30 各分类成交额",
    "查 2026-07-03 和 2026-07-04 各分类成交额",
    "查今天各分类成交额",
])
def test_parser_clarifies_ambiguous_or_incomplete_input(question):
    assert parse_intent(question, hive_fixture_catalog()).status == "clarification"


@pytest.mark.parametrize("question", [
    "看 2026-07-03 各店铺退款", "查询 2026-07-03 按品牌的成交额",
    "SELECT * FROM ads.category_gmv WHERE dt='2026-07-03'",
])
def test_parser_refuses_out_of_scope_and_free_form_sql(question):
    assert parse_intent(question, hive_fixture_catalog()).status == "unsupported"


def test_catalog_to_query_events_and_reload(tmp_path):
    db = tmp_path / "runs.sqlite3"
    connection = TestConnection()
    with client_for(db, connection) as client:
        run_id = start(client)
        events = run_events(client, run_id)
        coarse = [event["kind"] for event in events if not event["parent_step_id"]]
        assert coarse == [
            "run_started", "step_started", "step_finished", "step_started",
            "step_finished", "step_started", "step_finished", "run_finished",
        ]
        phases = [event for event in events if event["parent_step_id"]]
        assert [(event["kind"], event["step_name"]) for event in phases] == [
            (kind, name) for name in ("validate", "partition", "hive", "format")
            for kind in ("phase_started", "phase_finished")
        ]
        for started, finished in zip(phases[::2], phases[1::2], strict=True):
            assert started["step_id"] == finished["step_id"] and finished["status"] == "success"
        assert len({event["step_id"] for event in phases}) == 4
        assert {event["run_id"] for event in events} == {run_id}
        assert run_events(client, run_id, after=events[3]["event_id"]) == events[4:]
        run = finished_run(client, run_id)

    with client_for(db, TestConnection()) as reopened:
        assert finished_run(reopened, run_id) == run

    assert run["status"] == "success"
    parsed, catalog, query = run["steps"]
    assert len({step["step_id"] for step in run["steps"]}) == 3
    assert all(step["elapsed_ms"] >= 0 for step in run["steps"])
    assert parsed["detail"]["business_date"] == "2026-07-03"
    assert catalog["detail"]["metric"]["status"] == "candidate"
    assert catalog["detail"]["metric"]["version"] == "v1"
    assert catalog["detail"]["evidence"][0]["source"]["path"] == "demo/fixtures/category_gmv.sql"
    assert query["detail"]["rows"] == [list(row) for row in FIXTURE_ROWS]
    assert all(phase["parent_step_id"] == query["step_id"] for phase in query["phases"])
    validation, partition, hive, formatted = [phase["detail"] for phase in query["phases"]]
    assert validation["table"] == "ads.category_gmv"
    assert validation["columns"] == list(CATEGORY_COLUMNS)
    assert validation["read_only_verified"] is True
    plan = validation["plan"]
    assert plan["request"]["metric_version"] == "v1"
    assert plan["request"]["time_range"] == {"start_date": "2026-07-03", "end_date": "2026-07-04"}
    assert plan["fact_grain"] == ["dt", "category_id"]
    assert plan["joins"] == [] and "尚未审批" in plan["warnings"][0]
    assert partition["partition_exists"] is True and partition["partition_sql"] == query["detail"]["partition_sql"]
    assert hive["sql"] == query["detail"]["sql"] and "query_id" not in hive
    assert formatted == {"columns": list(CATEGORY_COLUMNS), "row_count": 2, "truncated": False}
    assert any(relation["status"] == "verified" for relation in catalog["detail"]["lineage"]["tables"])
    assert "FROM ads.category_gmv WHERE dt >= '2026-07-03' AND dt < '2026-07-04'" in query["detail"]["sql"]
    assert connection.calls == ["authorize", "partition", "query"]


def test_clarification_continues_with_only_missing_date(tmp_path):
    hive = TestConnection()
    with client_for(tmp_path / "runs.sqlite3", hive) as client:
        first = start(client, "查各商品分类的成交额")
        pending = finished_run(client, first)
        assert pending["status"] == "clarification"
        assert "业务日期" in pending["message"]
        assert len(pending["steps"]) == 1 and not hive.calls

        follow_up = start(client, "2026年7月3日", follow_up_to=first)
        run = finished_run(client, follow_up)
        assert run["follow_up_to"] == first
        assert run["status"] == "success"
        assert run["steps"][0]["detail"]["dimension"] == "category_id"
        assert finished_run(client, first) == pending


@pytest.mark.parametrize(("connection", "expected", "has_select"), [
    (TestConnection(rows=()), "empty", True),
    (TestConnection(partition=False), "partition_missing", False),
    (TestConnection(failure=QueryStatus.EXECUTION_ERROR), "execution_error", False),
    (TestConnection(failure=QueryStatus.PERMISSION_DENIED), "permission_denied", False),
])
def test_query_terminal_states_remain_distinct(tmp_path, connection, expected, has_select):
    with client_for(tmp_path / "runs.sqlite3", connection) as client:
        run = finished_run(client, start(client))
    assert run["status"] == expected
    detail = run["steps"][-1]["detail"]
    assert detail["status"] == expected
    assert bool(detail["sql"]) is has_select
    assert detail["rows"] == []
    assert bool(detail["error"]) == (expected in {"execution_error", "permission_denied"})
    last_phase = run["steps"][-1]["phases"][-1]
    assert last_phase["name"] == {
        "empty": "format", "partition_missing": "partition",
        "execution_error": "validate", "permission_denied": "validate",
    }[expected]
    assert last_phase["status"] == expected
    if expected == "partition_missing":
        assert last_phase["detail"]["partition_exists"] is False
        assert "partition_sql" in last_phase["detail"]
        assert "sql" not in last_phase["detail"]


def test_identically_named_steps_retain_own_detail_and_events(tmp_path):
    store = RunStore(tmp_path / "runs.sqlite3")
    store.initialize()
    run_id = store.start_run(QUESTION)
    first = store.start_step(run_id, "query")
    second = store.start_step(run_id, "query")
    assert first != second
    store.finish_step(run_id, second, "success", 2, {"value": 22})
    store.finish_step(run_id, first, "success", 5, {"value": 11})
    store.finish_run(run_id, "success", "done")
    steps = RunStore(store.path).get(run_id)["steps"]
    assert [(step["step_id"], step["detail"]["value"]) for step in steps] == [(first, 11), (second, 22)]
    events, closed = store.event_page(run_id, after=0)
    assert closed
    assert [event["step_id"] for event in events if event["kind"] == "step_finished"] == [second, first]


def test_api_rejects_unknown_run_and_raw_sql_parameters(tmp_path):
    with client_for(tmp_path / "runs.sqlite3", TestConnection()) as client:
        assert client.get("/api/runs/" + "f" * 32).status_code == 404
        assert client.post("/api/runs", json={"question": QUESTION, "sql": "SELECT *"}).status_code == 422
        assert client.post("/api/runs", json={"question": QUESTION, "follow_up_to": "bad-id"}).status_code == 422



def test_catalog_overview_uses_snapshot_and_labels_isolated_environment(tmp_path):
    catalog = hive_fixture_catalog()
    store = RunStore(tmp_path / "runs.sqlite3")
    agent = WarehouseAgent(catalog, QueryService(catalog), store)
    with TestClient(create_app(store, agent, isolated_lab=True)) as client:
        response = client.get("/api/catalog/overview")
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == {"engine": "HiveServer2", "environment": "isolated_lab"}
    assert data["table_count"] == len(catalog.snapshot.tables)
    assert data["column_count"] == sum(len(table.columns) for table in catalog.snapshot.tables)
    assert data["metric_count"] == len(catalog.snapshot.metrics)
    assert sum(layer["table_count"] for layer in data["layers"]) == data["table_count"]
    assert data["metrics"][0]["status"] == "candidate"
    assert data["metrics"][0]["output_table"] == "ads.category_gmv"
    assert data["partition_range"]["start"] <= data["partition_range"]["end"]
    partial = Catalog(catalog.snapshot.model_copy(update={
        "tables": tuple(t.model_copy(update={"observed_partitions": ()}) for t in catalog.snapshot.tables),
    }))
    assert catalog_overview(partial, isolated_lab=False)["partition_range"] is None


def test_in_flight_phase_only_exists_after_backend_entered_it(tmp_path):
    started = Event()
    release = Event()

    class WaitingConnection(TestConnection):
        def select_categories(self, plan, timeout):
            started.set()
            assert release.wait(timeout=4)
            return super().select_categories(plan, timeout)

    with client_for(tmp_path / "runs.sqlite3", WaitingConnection()) as client:
        run_id = start(client)
        try:
            assert started.wait(timeout=3)
            live = client.get(f"/api/runs/{run_id}").json()
            assert live["status"] == "running"
            phases = live["steps"][-1]["phases"]
            assert [(phase["name"], phase["status"]) for phase in phases] == [
                ("validate", "success"), ("partition", "success"), ("hive", "running"),
            ]
        finally:
            release.set()
        assert finished_run(client, run_id)["status"] == "success"


def test_pre_phase_sqlite_can_be_opened_without_losing_existing_steps(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    db = sqlite3.connect(path)
    try:
        db.execute("""CREATE TABLE runs (
            run_id TEXT PRIMARY KEY, question TEXT NOT NULL, follow_up_to TEXT REFERENCES runs(run_id),
            status TEXT NOT NULL, message TEXT, started_at TEXT NOT NULL, finished_at TEXT
        )""")
        db.execute("""CREATE TABLE steps (
            step_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
            started_at TEXT NOT NULL, finished_at TEXT, elapsed_ms REAL, detail TEXT
        )""")
        db.execute("""CREATE TABLE run_events (
            event_id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, step_id TEXT, kind TEXT NOT NULL, status TEXT NOT NULL
        )""")
        db.execute("INSERT INTO runs VALUES ('legacy', 'question', NULL, 'success', 'complete', 'start', 'end')")
        db.execute(
            "INSERT INTO steps VALUES ('old-step', 'legacy', 'query', 'success', 'start', 'end', 10, ?)",
            (json.dumps({"sql": "historical"}),),
        )
        db.execute("INSERT INTO run_events VALUES (1, 'legacy', 'old-step', 'step_started', 'running')")
        db.commit()
    finally:
        db.close()

    store = RunStore(path)
    store.initialize()
    store.initialize()
    restored = store.get("legacy")["steps"][0]
    assert restored["step_id"] == "old-step" and restored["detail"]["sql"] == "historical"
    assert restored["phases"] == []
    assert store.event_page("legacy", 0)[0][0]["step"]["detail"] is None


def test_replayed_phase_start_contains_only_recorded_inputs_and_keeps_same_event(tmp_path):
    store = RunStore(tmp_path / "cards.sqlite3")
    store.initialize()
    run_id = store.start_run(QUESTION)
    parent = store.start_step(run_id, "query")
    step_id = store.start_step(run_id, "partition", parent, detail={"business_date": "2026-07-03"})
    start_event = store.event_page(run_id, 0)[0][-1]
    assert start_event["step"]["elapsed_ms"] is None
    assert start_event["step"]["detail"] == {"business_date": "2026-07-03"}
    store.finish_step(run_id, step_id, "success", 12, {"partition_exists": True})
    events, _ = store.event_page(run_id, start_event["event_id"] - 1)
    assert events[0] == start_event
    assert events[1]["step"]["detail"] == {"partition_exists": True}
    assert events[1]["step"]["elapsed_ms"] == 12


def test_join_evidence_rejection_is_visible_in_sse_and_saved_run(tmp_path, monkeypatch):
    # Supply a mismatched trusted context at the internal planning call.
    scope = VerificationScope(
        data_source="test-hive", snapshot_id="another-day",
        start_date=date(2026, 7, 4), end_date=date(2026, 7, 4),
    )
    monkeypatch.setattr(
        "app.query.query_service.plan_query",
        partial(plan_query, scope=scope, as_of=datetime(2026, 12, 5, tzinfo=timezone.utc)),
    )
    connection = TestConnection()
    db = tmp_path / "evidence-denial.sqlite3"
    with client_for(db, connection) as client:
        run_id = start(client)
        events = run_events(client, run_id)
        terminal, = [event for event in events if event["kind"] == "phase_finished"]
        assert (terminal["step_name"], terminal["status"]) == ("validate", "permission_denied")
        live_error = terminal["step"]["detail"]["error"]
        assert live_error["code"] == "join_verification_scope_mismatch"
        assert finished_run(client, run_id)["message"] == live_error["message"]
    with client_for(db, connection) as reopened:
        phase, = finished_run(reopened, run_id)["steps"][-1]["phases"]
        assert phase["detail"]["error"] == live_error
    assert connection.calls == []


def test_multiday_plan_and_results_survive_reopening_same_run(tmp_path):
    db = tmp_path / "multiday.sqlite3"
    rows = (FIXTURE_ROWS[0], (11, 77.0, 1, 1, "2026-07-04"))
    connection = TestConnection(rows=rows)
    with client_for(db, connection) as client:
        run_id = start(client, question="按商品分类查询 2026-07-03 至 2026-07-05（不含结束日）的成交额")
        events = run_events(client, run_id)
        run = finished_run(client, run_id)
        assert run["status"] == "success"
        assert "logical-plan-detail" in client.get("/").text
        query = run["steps"][-1]
        plan = query["phases"][0]["detail"]
        window = {"start_date": "2026-07-03", "end_date": "2026-07-05"}
        assert plan["execution_context"]["time_range"] == window
        assert plan["execution_context"]["snapshot_id"] is None
        assert plan["execution_context"]["catalog_version"] == hive_fixture_catalog().version
        assert plan["plan"]["request"]["time_range"] == window
        assert query["detail"]["rows"] == [list(row) for row in rows]
        assert "WHERE dt >= '2026-07-03' AND dt < '2026-07-05'" in query["detail"]["sql"]
        assert any(event["step_name"] == "validate" and event["status"] == "success" for event in events)
    with client_for(db, TestConnection()) as reopened:
        assert finished_run(reopened, run_id) == run
    assert connection.calls == ["authorize", "partition", "query"]


def test_filtered_plan_sql_and_result_survive_refresh(tmp_path):
    db = tmp_path / "filtered.sqlite3"
    connection = TestConnection(rows=(FIXTURE_ROWS[0],))
    with client_for(db, connection) as client:
        run_id = start(client, question="查询 2026-07-03 到 2026-07-05，商品分类 11 的成交额。")
        events = run_events(client, run_id)
        run = finished_run(client, run_id)
        assert run["status"] == "success"
        event = next(event for event in events if event["step_name"] == "validate" and event["status"] == "success")
        expected_filter = [{"field": {"table": "ads.category_gmv", "name": "category_id"}, "operator": "eq", "value": 11}]
        plan = event["step"]["detail"]["plan"]
        assert plan["request"]["filters"] == expected_filter
        assert plan["request"]["time_range"] == {"start_date": "2026-07-03", "end_date": "2026-07-06"}
        assert run["steps"][0]["detail"]["filters"] == expected_filter
        assert "dt < '2026-07-06' AND category_id = 11" in run["steps"][-1]["detail"]["sql"]
        assert "categoryFilterText" in client.get("/warehouse.js").text
    with client_for(db, TestConnection()) as reopened:
        assert finished_run(reopened, run_id) == run
        assert run_events(reopened, run_id, after=events[0]["event_id"]) == events[1:]


def test_followups_replace_only_the_supplied_condition_and_keep_the_branch(tmp_path):
    hive = TestConnection()
    db = tmp_path / "conversation.sqlite3"
    with client_for(db, hive) as client:
        first = finished_run(client, start(client, "查询 2026-07-03 到 2026-07-04 按日期和商品分类的成交额"))
        second = finished_run(client, start(client, "只看分类 11", follow_up_to=first["run_id"]))
        third = finished_run(client, start(client, "换到 2026-07-04", follow_up_to=second["run_id"]))
        fourth = finished_run(client, start(client, "取消分类筛选", follow_up_to=third["run_id"]))
        def parsed(row):
            return row["steps"][0]["detail"]
        assert parsed(second)["time_range"] == parsed(first)["time_range"]
        assert parsed(third)["filters"] == parsed(second)["filters"]
        assert parsed(third)["business_date"] == "2026-07-04"
        assert parsed(fourth)["filters"] == [] and parsed(fourth)["business_date"] == "2026-07-04"
        assert {field["name"] for field in parsed(fourth)["dimensions"]} == {"dt", "category_id"}
    with client_for(db, TestConnection()) as restored:
        branch = restored.get(f"/api/runs/{fourth['run_id']}/conversation").json()["turns"]
        assert [item["run_id"] for item in branch] == [item["run_id"] for item in (first, second, third, fourth)]
        assert finished_run(restored, third["run_id"]) == third


def test_tools_follow_intent_and_history_does_not_become_query_context(tmp_path):
    hive = TestConnection()
    with client_for(tmp_path / "tool-routing.sqlite3", hive) as client:
        query = finished_run(client, start(client, "查询 2026-07-03 分类 11 的成交额"))
        notes = finished_run(client, start(client, "这个指标的口径和血缘", follow_up_to=query["run_id"]))
        assert [step["name"] for step in notes["steps"]] == ["parse", "metric_definition", "lineage"]
        assert notes["steps"][1]["detail"]["metric"]["status"] == "candidate"
        preview = finished_run(client, start(client, "只生成查询计划", follow_up_to=notes["run_id"]))
        assert preview["steps"][-1]["detail"]["preview_sql"] == query["steps"][-1]["detail"]["sql"]
        explanation = finished_run(client, start(client, "这个结果是什么意思", follow_up_to=preview["run_id"]))
        detail = explanation["steps"][-1]["detail"]
        assert detail["history_run_id"] == query["run_id"]
        assert detail["recorded_explanation"]["interpretation"]["kind"] == "system_generated"
        history = finished_run(client, start(client, f"查看运行记录 {query['run_id']}"))
        assert history["steps"][-1]["detail"]["history_run_id"] == query["run_id"]
        following = finished_run(client, start(client, "只生成查询计划", follow_up_to=history["run_id"]))
        assert following["status"] == "clarification"
        assert hive.calls == ["authorize", "partition", "query"]


def test_unknown_qualifier_cannot_be_dropped_in_a_later_turn():
    catalog = hive_fixture_catalog()
    original = parse_intent("查询 2026-07-03 分类 11 的成交额", catalog)
    tentative = parse_intent("sku_id = 22", catalog, original)
    assert tentative.status == "clarification" and tentative.filters == original.filters
    date_only = parse_intent("换到 2026-07-04", catalog, tentative)
    assert date_only.status == "clarification"
    corrected = parse_intent("只看分类 22", catalog, date_only)
    assert corrected.status == "ready" and corrected.filters[0].value == 22
    assert corrected.business_date.isoformat() == "2026-07-04"


def test_unregistered_metric_subject_does_not_use_the_previous_metric(tmp_path):
    connection = TestConnection()
    with client_for(tmp_path / "metric-ambiguity.sqlite3", connection) as client:
        first = finished_run(client, start(client, "各商品分类的成交额"))
        run = finished_run(client, start(client, "成交额和毛利率的口径", follow_up_to=first["run_id"]))
        assert run["status"] == "clarification"
        assert run["steps"][-1]["name"] == "metric_definition"
        version = finished_run(client, start(client, "查看 category_gmv v1 的指标定义"))
        assert version["steps"][-1]["detail"]["metric"]["version"] == "v1"
    assert not connection.calls






def test_conversation_requests_missing_date_then_executes_ranked_category_gmv(tmp_path):
    connection = TestConnection()
    with client_for(tmp_path / "chat.sqlite3", connection) as client:
        first = start(client, "帮我看看 GMV")
        waiting = finished_run(client, first)
        assert waiting["status"] == "clarification"
        assert "哪一天" in waiting["message"]
        assert [step["name"] for step in waiting["steps"]] == ["parse"]
        assert connection.calls == []

        second = start(client, "7月3日吧，按品类排一下", follow_up_to=first)
        result = finished_run(client, second)
        assert result["status"] == "success"
        query = next(step["detail"] for step in result["steps"] if step["name"] == "query")
        assert "ORDER BY dt ASC, gmv_rank ASC" in query["sql"]
        assert query["rows"] == [list(row) for row in FIXTURE_ROWS]
        assert connection.calls == ["authorize", "partition", "query"]
        assert [turn["run_id"] for turn in client.get(f"/api/runs/{second}/conversation").json()["turns"]] == [first, second]


def test_follow_up_month_and_day_asks_for_year_when_catalog_spans_years():
    catalog = hive_fixture_catalog()
    tables = list(catalog.snapshot.tables)
    tables[0] = tables[0].model_copy(update={"observed_partitions": ("dt=2027-07-03",)})
    catalog = Catalog(catalog.snapshot.model_copy(update={"tables": tuple(tables)}))
    previous = parse_intent("帮我看看 GMV", catalog)
    result = parse_intent("7月3日吧，按品类排一下", catalog, previous)
    assert result.status == "clarification"
    assert result.time_range is None
    assert "哪一年" in result.clarification_prompt
