from app.query import query_service
from test_warehouse_workbench import QUESTION, TestConnection, client_for, finished_run, run_events, start


def test_missing_date_waits_without_sql_compilation_or_hive(tmp_path, monkeypatch):
    conn = TestConnection()
    def unwanted_compile(*args, **kwargs):
        raise AssertionError("missing parameters must not enter the SQL compiler")
    monkeypatch.setattr(query_service, "compile_query", unwanted_compile)
    with client_for(tmp_path / "runs.sqlite3", conn) as http:
        run_id = start(http, "查询商品分类成交额，只看分类 11", review_query=True)
        run = finished_run(http, run_id)
        assert run["status"] == "waiting_for_input"
        assert [step["name"] for step in run["steps"]] == ["parse"]
        assert run["steps"][0]["detail"]["filters"][0]["value"] == 11
        assert run_events(http, run_id)[-1]["status"] == "waiting_for_input"
    assert conn.calls == []


def test_follow_up_review_keeps_filter_and_confirm_uses_saved_plan(tmp_path):
    db = tmp_path / "runs.sqlite3"
    conn = TestConnection(rows=((11, 49.75, 2, 1, "2026-07-03"),))
    with client_for(db, conn) as http:
        waiting = start(http, "查询商品分类成交额，只看分类 11", review_query=True)
        assert finished_run(http, waiting)["status"] == "waiting_for_input"
        preview = start(http, "改到 2026-07-03", review_query=True, follow_up_to=waiting)
        review = finished_run(http, preview)
        assert review["status"] == "ready_to_execute"
        assert conn.calls == []
        assert [s["name"] for s in review["steps"]] == ["parse", "catalog", "plan"]
        plan = review["steps"][-1]
        assert plan["detail"]["plan"]["request"]["filters"][0]["value"] == 11
        compiler, = plan["phases"]
        assert compiler["name"] == "compile" and compiler["status"] == "success"
        assert compiler["started_at"] and compiler["finished_at"] and compiler["elapsed_ms"] >= 0
        assert run_events(http, preview)[-1]["status"] == "ready_to_execute"

    with client_for(db, conn) as http:
        assert finished_run(http, preview) == review
        run_id = start(http, "这个字段不会替换已审核的查询", confirm_review=True, follow_up_to=preview)
        run = finished_run(http, run_id)
        query = run["steps"][-1]["detail"]
        assert run["status"] == "success" and run["follow_up_to"] == preview
        assert query["rows"] == [[11, 49.75, 2, 1, "2026-07-03"]]
        assert "category_id = 11" in query["sql"]
    assert conn.calls == ["authorize", "partition", "query"]


def test_structured_edits_repreview_and_reject_direct_confirmation_of_waiting_run(tmp_path):
    conn = TestConnection()
    with client_for(tmp_path / "runs.sqlite3", conn) as http:
        waiting = start(http, "查各分类成交额", review_query=True)
        assert finished_run(http, waiting)["status"] == "waiting_for_input"
        denied = http.post("/api/runs", json={
            "question": "确认执行", "follow_up_to": waiting, "confirm_review": True,
        })
        assert denied.status_code == 409
        reviewed = start(http, QUESTION, review_query=True)
        assert finished_run(http, reviewed)["status"] == "ready_to_execute"
        revised = start(http, QUESTION, follow_up_to=reviewed, review_query=True, edits={
            "time_range": {"start_date": "2026-07-04", "end_date": "2026-07-06"}, "category_id": 22,
        })
        second = finished_run(http, revised)
        plan = second["steps"][-1]["detail"]
        assert second["status"] == "ready_to_execute" and "category_id = 22" in plan["preview_sql"]
        assert plan["execution_context"]["time_range"] == {"start_date": "2026-07-04", "end_date": "2026-07-06"}
        invalid = http.post("/api/runs", json={
            "question": QUESTION, "follow_up_to": reviewed, "review_query": True, "edits": {
                "time_range": {"start_date": "2026-07-04", "end_date": "2026-07-04"},
                "category_id": 22,
            },
        })
        assert invalid.status_code == 422
    assert not conn.calls
