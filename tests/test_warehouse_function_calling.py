import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from fixtures import hive_fixture_catalog
from app.query import QueryService
from app.warehouse.agent import WarehouseAgent
from app.warehouse.llm_agent import FunctionCallingAgent, WarehouseModel
from app.warehouse.run_store import RunStore
from app.warehouse.web_api import create_app

from test_warehouse_workbench import QUESTION, TestConnection, finished_run, run_events, start


def call(name, args, identifier):
    return SimpleNamespace(id=identifier, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def reply(*calls, text=None):
    return SimpleNamespace(finish_reason="tool_calls" if calls else "stop",
                           message=SimpleNamespace(content=text, tool_calls=calls))


def observations(messages):
    return {item["tool_call_id"]: json.loads(item["content"]) for item in messages if item["role"] == "tool"}


def app_for(tmp_path, fake, connection):
    catalog = hive_fixture_catalog()
    store = RunStore(tmp_path / "runs.sqlite3")
    agent = WarehouseAgent(catalog, QueryService(catalog, connection), store)
    completions = SimpleNamespace(create=AsyncMock(side_effect=fake))
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=completions), api_key="placeholder-sdk-key",
                          close=AsyncMock())
    model = WarehouseModel(sdk, "configured-model")
    return TestClient(create_app(store, agent, model=model)), completions


def answer_with(*calls, text=None):
    return SimpleNamespace(choices=[reply(*calls, text=text)])


def grounded(messages, *tool_calls):
    observed = observations(messages)
    refs = [next(iter(observed[key]["answer_facts"])) for key in tool_calls] or ["f0"]
    return answer_with(text=json.dumps({"blocks": [{"ref": ref, "style": "plain"} for ref in refs]}))


def test_sdk_protocol_and_ordered_observations(tmp_path):
    connection = TestConnection()

    def fake(*, messages, tools, tool_choice, model, max_tokens):
        observed = observations(messages)
        assert tool_choice == ("none" if "lineage" in observed else "auto") and model == "configured-model"
        assert {tool["function"]["name"] for tool in tools} >= {
            "execute_query", "prepare_query", "lookup_catalog", "get_metric_definition", "get_lineage",
            "get_run_history", "inspect_result",
        }
        request = json.loads(messages[1]["content"])
        if not observed:
            return answer_with(call("prepare_query", request["allowed_plan"], "prepare"))
        if "query" not in observed:
            assert observed["prepare"]["status"] == "success"
            return answer_with(call("execute_query", {"plan_id": observed["prepare"]["data"]["plan_id"]}, "query"))
        if "result" not in observed:
            assert observed["query"]["data"]["sample_rows"][0][1] == 49.75
            return answer_with(call("inspect_result", {}, "result"),
                               call("get_lineage", {"metric_id": "category_gmv"}, "lineage"))
        assert list(observed) == ["prepare", "query", "result", "lineage"]
        assert observed["lineage"]["source"] == "catalog" and observed["result"]["source"] == "hive"
        assert observed["query"]["answer_facts"] == observed["result"]["answer_facts"]
        assert observed["lineage"]["data"]["lineage"]["tables"]
        return grounded(messages, "query", "lineage")

    with app_for(tmp_path, fake, connection)[0] as client:
        run_id = start(client, QUESTION.removesuffix("。") + "，并解释结果和数据来源")
        run = finished_run(client, run_id)
        events = run_events(client, run_id)
        restored = client.get(f"/api/runs/{run_id}").json()
        assert run == restored and run["status"] == "success"
        tools = [step for step in restored["steps"] if step["detail"].get("provider_requested")]
        assert [step["detail"]["tool_name"] for step in tools] == [
            "prepare_query", "execute_query", "inspect_result", "get_lineage",
        ]
        assert len({step["step_id"] for step in tools}) == 4
        assert {step["step_id"] for step in tools} <= {item["step_id"] for item in events}
        final = restored["steps"][-1]["detail"]
        assert final["interpretation_kind"] == "model_generated" and len(final["evidence_refs"]) == 2
        chat = client.get(f"/api/runs/{run_id}/conversation").json()["turns"]
        assert chat[0]["answer"] == final["answer"]
        query_events = [item["step"]["detail"] for item in events if item["step_id"] == tools[1]["step_id"]]
        assert all(item["tool_name"] == "execute_query" and "rows" not in item for item in query_events)
        assert connection.calls == ["authorize", "partition", "query"]


@pytest.mark.parametrize("unsafe, expected", [
    (call("execute_query", {"sql": "SELECT dangerous"}, "bad"), "invalid_tool_arguments"),
    (call("execute_query", {"plan_id": "a" * 32}, "bad"), "execution_not_admitted"),
    (call("unregistered", {}, "bad"), "unknown_tool"),
    (call("prepare_query", {"metric_ids": ["category_gmv"], "metric_version": "v1",
                            "dimensions": ["category_id"], "category_id": 11,
                            "time_range": {"start_date": "2026-07-03", "end_date": "2026-07-04"}}, "bad"),
     "intent_mismatch"),
])
def test_bad_calls_cannot_reach_hive_or_echo_payload(tmp_path, unsafe, expected):
    connection = TestConnection()

    def fake(**kwargs):
        observed = observations(kwargs["messages"])
        if not observed:
            return answer_with(unsafe)
        assert observed["bad"]["data"]["error"]["code"] == expected
        return grounded(kwargs["messages"], "bad")

    with app_for(tmp_path, fake, connection)[0] as client:
        run = finished_run(client, start(client))
        assert run["status"] == "validation_error" and not connection.calls
        assert "SELECT dangerous" not in json.dumps(run)


def test_two_context_changes_and_starting_over(tmp_path):
    actual = []
    connection = TestConnection()

    def fake(**kwargs):
        observed = observations(kwargs["messages"])
        context = json.loads(kwargs["messages"][1]["content"])
        if not observed:
            actual.append(context)
            if context["allowed_plan"] is None:
                return grounded(kwargs["messages"])
            return answer_with(call("prepare_query", context["allowed_plan"], "prepare"))
        return grounded(kwargs["messages"], "prepare")

    with app_for(tmp_path, fake, connection)[0] as client:
        first = start(client, "只预览查询计划：查询 2026-07-03 各商品分类的成交额。")
        finished_run(client, first)
        second = start(client, "只预览查询计划：改成 2026-07-04", follow_up_to=first)
        finished_run(client, second)
        third = start(client, "只预览查询计划：只看分类 11", follow_up_to=second)
        finished_run(client, third)
        last = start(client, "新问题：各商品分类成交额", follow_up_to=third)
        assert finished_run(client, last)["status"] == "clarification"
        assert len(client.get(f"/api/runs/{last}/conversation").json()["turns"]) == 4
    assert actual[2]["allowed_plan"]["time_range"]["start_date"] == "2026-07-04"
    assert actual[2]["allowed_plan"]["category_id"] == 11
    assert actual[3]["allowed_plan"] is None and not actual[3]["conversation"]
    assert not connection.calls


def test_model_reads_tool_failure_before_answering(tmp_path):
    connection = TestConnection(partition=False)

    def fake(**kwargs):
        observed = observations(kwargs["messages"])
        if not observed:
            return answer_with(call("prepare_query", json.loads(kwargs["messages"][1]["content"])["allowed_plan"], "plan"))
        if "query" not in observed:
            return answer_with(call("execute_query", {"plan_id": observed["plan"]["data"]["plan_id"]}, "query"))
        assert observed["query"]["status"] == "partition_missing"
        return grounded(kwargs["messages"], "query")

    with app_for(tmp_path, fake, connection)[0] as client:
        run = finished_run(client, start(client))
        assert run["status"] == "partition_missing"
        assert run["steps"][-1]["name"] == "llm_answer"
        assert connection.calls == ["authorize", "partition"]


def test_model_round_budget_limits_repeat_metadata_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(FunctionCallingAgent, "MAX_ROUNDS", 2)
    connection = TestConnection()

    def fake(**kwargs):
        first = len(observations(kwargs["messages"]))
        return answer_with(call("get_metric_definition", {"metric_id": "category_gmv"}, f"metric_{first}"))

    with app_for(tmp_path, fake, connection)[0] as client:
        run = finished_run(client, start(client, "商品分类成交额的口径"))
        assert run["status"] == "model_error"
        assert not connection.calls
        assert sum(step["name"] == "metric_definition" for step in run["steps"]) == 2


def test_model_failure_redacts_error_and_question(tmp_path):
    connection = TestConnection()

    def fake(**kwargs):
        raise RuntimeError("password=demo-only-redaction-example")

    with app_for(tmp_path, fake, connection)[0] as client:
        run = finished_run(client, start(client, "密码：demo-only-redaction-example"))
        assert run["status"] == "model_error" and not connection.calls
        assert "demo-only-redaction-example" not in json.dumps(run)


def test_model_cannot_publish_claims_outside_observation(tmp_path):
    connection = TestConnection()

    def fake(**kwargs):
        messages = kwargs["messages"]
        observed = observations(messages)
        if not observed:
            return answer_with(call("lookup_catalog", {"table": "ads.no_such_table"}, "table"))
        if len(messages) == 4:
            return answer_with(text='{"blocks":[{"ref":"f999","style":"plain"}]}')
        return answer_with(text="不存在的 Spark 作业已写入 9999 行。")

    with app_for(tmp_path, fake, connection)[0] as client:
        run = finished_run(client, start(client, "查看 ads.no_such_table 的表结构。"))
        assert run["status"] == "model_error"
        assert "9999" not in json.dumps(run) and not connection.calls
        assert run["steps"][-1]["name"] == "llm_answer" and run["steps"][-1]["status"] == "model_error"


def test_model_timeout_finishes_without_hive(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(FunctionCallingAgent, "MODEL_TIMEOUT", .05)
    connection = TestConnection()

    async def fake(**kwargs):
        await asyncio.sleep(10)

    with app_for(tmp_path, fake, connection)[0] as client:
        run = finished_run(client, start(client))
        assert run["status"] == "timeout" and not connection.calls
        assert any(step["name"] == "llm_decision" and step["status"] == "timeout" for step in run["steps"])


def test_lineage_chat_prompts_for_table_and_resolves_short_reply(tmp_path):
    connection = TestConnection()
    with app_for(tmp_path, AssertionError("No model call for explicit Catalog lineage"), connection)[0] as client:
        prior = start(client, QUESTION, review_query=True)
        assert finished_run(client, prior)["status"] == "ready_to_execute"

        waiting = start(client, "查看表的血缘关系", follow_up_to=prior, conversational=True)
        prompt = finished_run(client, waiting)
        assert prompt["status"] == "clarification"
        assert "哪张表" in prompt["message"]
        assert [step["name"] for step in prompt["steps"]] == ["parse"]

        selected = start(client, "ads.category_gmv", follow_up_to=waiting, conversational=True)
        run = finished_run(client, selected)
        assert run["status"] == "success" and run["follow_up_to"] == waiting
        lineage = run["steps"][-1]
        assert lineage["detail"]["asset"] == "ads.category_gmv"
        assert lineage["detail"]["lineage"]["tables"]
        assert any(link["type"] == "query.lineage" for link in lineage["resources"])

        again = start(client, "查看刚才那张表的血缘图", follow_up_to=selected, conversational=True)
        assert finished_run(client, again)["steps"][-1]["detail"]["asset"] == "ads.category_gmv"
    assert connection.calls == []


def test_lineage_chat_honors_selected_asset_and_unknown_explicit_name(tmp_path):
    connection = TestConnection()
    with app_for(tmp_path, AssertionError("Lineage uses the configured Catalog"), connection)[0] as client:
        selected = start(client, "查看表的血缘关系", context_table="ads.category_gmv", conversational=True)
        assert finished_run(client, selected)["steps"][-1]["detail"]["asset"] == "ads.category_gmv"

        explicit = start(client, "查看 ads.unknown_asset 的血缘", context_table="ads.category_gmv", conversational=True)
        run = finished_run(client, explicit)
        assert run["status"] == "clarification"
        assert "已登记" in run["message"]
        assert "lineage" not in run["steps"][-1]["detail"]

        metric = start(client, "追溯商品分类成交额的数据血缘图", conversational=True)
        assert finished_run(client, metric)["steps"][-1]["detail"]["metric"]["metric_id"] == "category_gmv"
    assert connection.calls == []
