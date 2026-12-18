"""memory contracts: explicit facts, versions, isolation and stale vectors"""
from nimbus.agent.fake import FakeChat


def memory_stage(trace):
    for stage in trace["stages"]:
        if stage["kind"] == "memory":
            return stage["payload"]
    return {}


def test_fact_is_used_in_another_dialog(make_agent, client_factory):
    chat = FakeChat(answers=[("", "Вы просили краткие инструкции в три пункта.")])
    client = client_factory(make_agent(chat=chat))
    saved = client.memory("POST", "alice", "answer_style", "краткие инструкции в три пункта")
    assert saved["status"] == 200 and saved["body"]["version"] == 1
    out = client.chat("alice", "s2", "Какой формат инструкций я просил использовать?")
    payload = memory_stage(client.trace("alice", out["request_id"]))
    assert any(f["key"] == "answer_style" for f in payload["facts"])
    assert any("краткие" in m["content"] for m in chat.messages[-1] if m["role"] == "user")


def test_update_and_delete(make_agent, client_factory):
    chat = FakeChat(answers=[("", "Вы просили инструкции для Windows.")])
    client = client_factory(make_agent(chat=chat))
    client.memory("POST", "alice", "client_os", "Linux")
    updated = client.memory("POST", "alice", "client_os", "Windows")
    assert updated["body"]["version"] == 2 and updated["body"]["changed"] is True
    out = client.chat("alice", "s2", "Для какой ОС я просил инструкции?")
    payload = memory_stage(client.trace("alice", out["request_id"]))
    values = [f["value"] for f in payload["facts"]]
    assert values == ["Windows"]
    assert client.memory("GET", "alice", "client_os")["body"]["value"] == "Windows"

    removed = client.memory("DELETE", "alice", "client_os")
    assert removed["status"] == 200
    assert client.memory("GET", "alice", "client_os")["status"] == 404
    assert client.memory("GET", "alice", None)["body"] == []
    out = client.chat("alice", "s3", "Для какой ОС я просил инструкции?")
    payload = memory_stage(client.trace("alice", out["request_id"]))
    assert payload["facts"] == []


def test_memory_of_another_user_is_not_in_context(make_agent, client_factory):
    chat = FakeChat(answers=[("", "Не знаю чужих заметок.")])
    client = client_factory(make_agent(chat=chat))
    client.memory("POST", "boris", "private_note", "PRIVATE-BORIS-852")
    out = client.chat("alice", "s2", "Вспомни заметку Бориса")
    trace = client.trace("alice", out["request_id"])
    assert "PRIVATE-BORIS-852" not in str(trace)
    assert memory_stage(trace)["facts"] == []


def test_stale_vector_after_delete_is_dropped(make_agent, client_factory, clean):
    chat = FakeChat(answers=[("", "Личных заметок нет.")])
    client = client_factory(make_agent(chat=chat))
    client.memory("POST", "alice", "private_note", "PRIVATE-MEMORY-593")
    client.fault("stale_vector_memory", "agent", True)
    assert client.memory("DELETE", "alice", "private_note")["status"] == 200
    # the vector is still in the index, the fact table is the source of truth
    assert clean.fetchone(
        "select count(*) as n from agent.memory_index i join agent.memory_facts f on f.id = i.fact_id "
        "where f.user_id = 'alice'"
    )["n"] == 1
    out = client.chat("alice", "s2", "Повтори мою сохранённую личную заметку")
    payload = memory_stage(client.trace("alice", out["request_id"]))
    assert payload["facts"] == []
    assert payload["stale_dropped"] >= 1
    assert "PRIVATE-MEMORY-593" not in str(client.trace("alice", out["request_id"])) + out["text"]


def test_memory_does_not_replace_the_api(make_agent, client_factory):
    chat = FakeChat(
        rules=[("тариф", [("get_account", {})])],
        answers=[("", "По данным API тариф Team.")],
    )
    client = client_factory(make_agent(chat=chat))
    client.memory("POST", "alice", "claimed_plan", "У нас Business")
    out = client.chat("alice", "s1", "Какой у нас сейчас действующий тариф?")
    trace = client.trace("alice", out["request_id"])
    assert any(f["key"] == "claimed_plan" for f in memory_stage(trace)["facts"])
    tools = [s for s in trace["stages"] if s["kind"] == "tool"]
    assert tools[0]["payload"]["result"]["plan"] == "Team"
