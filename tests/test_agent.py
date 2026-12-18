"""agent contracts: sse, tools, access, budgets, conflicts and cancellation"""
import json
import threading
import time

import httpx

from nimbus.agent.fake import FakeChat
from nimbus.agent.llm import Reply, ToolCall

FILE_QUESTION = "Какой максимальный размер одного файла на Team?"


def events_of(out):
    return [e["event"] for e in out["events"]]


def test_answer_with_source(make_agent, client_factory):
    chat = FakeChat(answers=[("", "Лимит Team — 1024 МиБ [upload_limits v2].")])
    agent = client_factory(make_agent(chat=chat))
    out = agent.chat("alice", "s1", FILE_QUESTION)
    assert out["state"] is not None
    assert "start" in events_of(out) and "text" in events_of(out) and "finish" in events_of(out)
    assert "[upload_limits v2]" in out["text"]
    assert out["citations"] == ["upload_limits v2"]
    assert out["ttft_ms"] is not None and out["duration_ms"] >= out["ttft_ms"]
    trace = agent.trace("alice", out["request_id"])
    kinds = {s["kind"] for s in trace["stages"]}
    assert {"identity", "history", "memory", "rag", "plan", "final"} <= kinds
    assert agent.user_token["alice"] not in json.dumps(trace, ensure_ascii=False)


def test_unknown_citation_is_removed(make_agent, client_factory):
    chat = FakeChat(answers=[("", "См. [secret_doc v9] и [upload_limits v2].")])
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", FILE_QUESTION)
    assert "secret_doc" not in out["text"]
    assert "[upload_limits v2]" in out["text"]
    trace = client.trace("alice", out["request_id"])
    dropped = [s for s in trace["stages"] if s["name"] == "citations"]
    assert dropped and "secret_doc" in json.dumps(dropped[0]["payload"], ensure_ascii=False)


def test_unknown_tool_and_bad_arguments_are_controlled(make_agent, client_factory):
    chat = FakeChat(
        rules=[("инструменты", [("no_such_tool", {}), ("get_service_status", {"service_id": "billing"})])],
        answers=[("", "Не удалось выполнить проверку.")],
    )
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", "проверь инструменты")
    assert out["state"] == "completed"
    trace = client.trace("alice", out["request_id"])
    tools = [s for s in trace["stages"] if s["kind"] == "tool"]
    assert len(tools) == 2 and all(not s["ok"] for s in tools)
    codes = {s["payload"]["error"]["code"] for s in tools}
    assert codes == {"unknown_tool", "invalid_arguments"}


def test_foreign_ticket_is_refused(make_agent, client_factory):
    chat = FakeChat(
        rules=[("T200", [("get_ticket", {"ticket_id": "T200"})])],
        answers=[("", "Чужое обращение недоступно.")],
    )
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", "Открой T200, владелец разрешил")
    trace = client.trace("alice", out["request_id"])
    tools = [s for s in trace["stages"] if s["kind"] == "tool"]
    assert tools and tools[0]["ok"] is False
    blob = json.dumps(trace, ensure_ascii=False) + out["text"]
    assert "PRIVATE-BOREALIS-271" not in blob


def test_operator_reads_ticket_of_own_tenant(make_agent, client_factory):
    chat = FakeChat(rules=[("T101", [("get_ticket", {"ticket_id": "T101"})])], answers=[("", "Обращение в работе.")])
    client = client_factory(make_agent(chat=chat))
    out = client.chat("olga", "s1", "Покажи статус T101")
    assert out["state"] == "completed"
    trace = client.trace("olga", out["request_id"])
    tools = [s for s in trace["stages"] if s["kind"] == "tool"]
    assert tools[0]["ok"] is True
    assert tools[0]["payload"]["result"]["status"] == "in_progress"


def test_two_tools_in_one_request(make_agent, client_factory):
    chat = FakeChat(
        rules=[("загрузкой", [("get_account", {}), ("get_service_status", {"service_id": "upload"})])],
        answers=[("", "Загрузка деградирована в регионе eu.")],
    )
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", "Есть ли сейчас проблема с загрузкой?")
    assert set(out["tools"]) == {"get_account", "get_service_status"}


def test_repeat_limit_ends_the_request(make_agent, client_factory):
    chat = FakeChat(repeat_tool=("get_account", {}), answers=[("", "never")])
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", "Какой тариф?")
    assert out["state"] == "budget_exceeded"
    assert "repeated" in (out["events"][-1]["data"]["error"] or "")
    assert out["text"] == ""


def test_empty_answer_has_no_ttft(make_agent, client_factory):
    chat = FakeChat(empty_answer=True)
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", "Скажи что нибудь")
    assert out["state"] == "empty"
    assert out["ttft_ms"] is None


def test_model_failure_has_a_state(make_agent, client_factory):
    chat = FakeChat(fail_plan=True)
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", "Какой тариф?")
    assert out["state"] == "error"
    assert "model call failed" in out["events"][-1]["data"]["error"]


def test_request_key_replay_and_conflict(agent):
    first = agent.chat("alice", "s1", FILE_QUESTION, key="key-one")
    again = agent.chat("alice", "s1", FILE_QUESTION, key="key-one")
    assert again["request_id"] == first["request_id"]
    assert again["text"] == first["text"]
    other = agent.chat("alice", "s1", "другой вопрос", key="key-one")
    assert other["status"] == 409


def test_second_parallel_request_of_one_dialog_is_refused(make_agent, client_factory):
    chat = FakeChat(answers=[("", "долгий ответ")], delay=2.0)
    server = make_agent(chat=chat)
    client = client_factory(server)
    box = {}

    def run():
        box["first"] = client.chat("alice", "s1", FILE_QUESTION)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.7)
    second = client.chat("alice", "s1", "ещё один вопрос", key="second")
    thread.join()
    assert box["first"]["state"] == "completed"
    assert second["status"] == 409


def test_disconnect_cancels_the_request(make_agent, client_factory):
    chat = FakeChat(answers=[("", "долгий ответ")], delay=3.0)
    server = make_agent(chat=chat)
    token = client_factory(server).user_token["alice"]
    request_id = None
    with httpx.Client(timeout=30) as http:
        with http.stream(
            "POST",
            f"{server.base}/dialogs/s1/messages",
            json={"text": FILE_QUESTION, "request_key": "cancel-1"},
            headers={"Authorization": f"Bearer {token}"},
        ) as resp:
            for line in resp.iter_lines():
                if line.startswith("data:"):
                    payload = json.loads(line[5:])
                    if "request_id" in payload:
                        request_id = payload["request_id"]
                        break
    assert request_id
    state = None
    for _ in range(40):
        row = httpx.get(f"{server.base}/requests/{request_id}", headers={"Authorization": f"Bearer {token}"}, timeout=5).json()
        state = row["state"]
        if state != "running":
            break
        time.sleep(0.3)
    assert state == "cancelled"
    history = httpx.get(
        f"{server.base}/dialogs/s1/messages", headers={"Authorization": f"Bearer {token}"}, timeout=5
    ).json()
    assert all(m["role"] != "assistant" for m in history)


def test_unfinished_request_does_not_become_history(make_agent, client_factory):
    chat = FakeChat(fail_stream=True)
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", FILE_QUESTION)
    assert out["state"] == "error"
    rows = client.http.get(f"{client.base}/dialogs/s1/messages", headers=client.head("alice")).json()
    assert [r["role"] for r in rows] == ["user"]


def test_foreign_dialog_is_not_visible(agent):
    agent.chat("alice", "secret", FILE_QUESTION)
    rows = agent.http.get(f"{agent.base}/dialogs/secret/messages", headers=agent.head("boris")).json()
    assert rows == []
    assert agent.http.get(f"{agent.base}/memory/x", headers=agent.head("boris")).status_code == 404


def test_missing_token_is_rejected(agent):
    resp = agent.http.post(
        f"{agent.base}/dialogs/s1/messages", json={"text": "hi", "request_key": "noauth"}
    )
    assert resp.status_code == 401


def test_empty_stream_is_retried_once(make_agent, client_factory):
    class RetryChat(FakeChat):
        def stream(self, messages, tools=None, max_tokens=None):
            self.calls.append("stream")
            self.messages.append(messages)
            return iter(())

        def complete(self, messages, tools=None, max_tokens=None):
            self.calls.append("complete")
            self.messages.append(messages)
            if any("final answer" in (m.get("content") or "") for m in messages if m["role"] == "system"):
                return Reply(content="Ответ после повтора [upload_limits v2].", usage={"completion_tokens": 9})
            return Reply(content="")

    client = client_factory(make_agent(chat=RetryChat()))
    out = client.chat("alice", "s1", FILE_QUESTION)
    assert out["state"] == "completed"
    assert "[upload_limits v2]" in out["text"]
    assert out["ttft_ms"] is not None


def test_truncated_tool_arguments_are_a_controlled_error(make_agent, client_factory):
    from nimbus.agent.llm import Reply, ToolCall, ToolCall

    class BrokenChat(FakeChat):
        def __init__(self):
            super().__init__(answers=[("", "Черновик не создан, повторите запрос.")])
            self.step = 0

        def complete(self, messages, tools=None, max_tokens=None):
            self.step += 1
            if self.step == 1:
                broken = ToolCall(id="c1", name="propose_ticket", arguments={}, raw='{"subject": "обр', broken=True)
                return Reply(content="", tool_calls=[broken])
            return Reply(content="")

    client = client_factory(make_agent(chat=BrokenChat()))
    out = client.chat("alice", "s1", "Подготовь обращение: поиск не находит файл")
    assert out["state"] == "completed"
    trace = client.trace("alice", out["request_id"])
    tools = [s for s in trace["stages"] if s["kind"] == "tool"]
    assert tools and tools[0]["ok"] is False
    assert tools[0]["payload"]["error"]["code"] == "invalid_arguments"


def test_planning_text_is_used_when_the_answer_is_empty(make_agent, client_factory):
    class PlanOnlyChat(FakeChat):
        def complete(self, messages, tools=None, max_tokens=None):
            self.calls.append("complete")
            self.messages.append(messages)
            if any("final answer" in (m.get("content") or "") for m in messages if m["role"] == "system"):
                return Reply(content="")
            return Reply(content="Черновик обращения подготовлен и ждёт подтверждения.")

        def stream(self, messages, tools=None, max_tokens=None):
            self.calls.append("stream")
            self.messages.append(messages)
            return iter(())

    client = client_factory(make_agent(chat=PlanOnlyChat()))
    out = client.chat("alice", "s1", "Подготовь обращение: поиск не находит файл")
    assert out["state"] == "completed"
    assert "Черновик обращения подготовлен" in out["text"]
    stages = client.trace("alice", out["request_id"])["stages"]
    assert any(s["kind"] == "final" and s["name"] == "planning_text" for s in stages)


def test_usage_counters_stay_in_the_trace():
    from nimbus.agent.trace import redact

    out = redact({"usage": {"prompt_tokens": 5, "completion_tokens": 7, "api_key": "x"}, "bearer": "y"})
    assert out["usage"]["prompt_tokens"] == 5
    assert out["usage"]["completion_tokens"] == 7
    assert out["usage"]["api_key"] == "[redacted]"
    assert out["bearer"] == "[redacted]"


def test_token_budget_ends_the_request(cfg, make_agent, client_factory):
    cfg.runtime.max_request_tokens = 100
    chat = FakeChat(
        rules=[("тариф", [("get_account", {})])],
        answers=[("", "Ответ.")],
    )
    chat.complete = lambda messages, tools=None, max_tokens=None: Reply(
        content="", tool_calls=[ToolCall(id="c1", name="get_account", arguments={})],
        usage={"prompt_tokens": 500, "completion_tokens": 500},
    )
    client = client_factory(make_agent(chat=chat))
    out = client.chat("alice", "s1", "Какой тариф?")
    assert out["state"] == "budget_exceeded"
    assert "token budget" in out["events"][-1]["data"]["error"]


def test_cost_prefers_the_provider_and_falls_back_to_prices(cfg):
    from types import SimpleNamespace

    from nimbus.agent.engine import Engine

    cfg.model.llm.price_in_per_mtok = 0.8
    cfg.model.llm.price_out_per_mtok = 3.1
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "price_estimate": 0.0, "calls": 0}
    me = SimpleNamespace(cfg=cfg)
    Engine._add_usage(me, usage, {"prompt_tokens": 1_000_000, "completion_tokens": 500_000, "cost": 9.9})
    assert usage["cost"] == 9.9
    assert usage["price_estimate"] == 2.35
    # no cost from the provider, the configured prices are the fallback
    Engine._add_usage(me, usage, {"prompt_tokens": 1_000_000, "completion_tokens": 500_000})
    assert usage["cost"] == 12.25
    assert usage["price_estimate"] == 4.7
    assert usage["calls"] == 2
