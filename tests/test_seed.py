"""data loading contracts: repeated seed keeps new tickets, restart keeps dialogs"""
import httpx

from nimbus.agent.fake import FakeChat
from nimbus.seed import import_state


def create_ticket(cfg, key):
    resp = httpx.post(
        f"{cfg.services.domain_url.rstrip('/')}/v1/tickets",
        json={"service_id": "search", "subject": "тема", "description": "описание проблемы", "priority": "P3"},
        headers={
            "Authorization": f"Bearer {cfg.services.domain_key}",
            "X-Nimbus-User": "alice",
            "Idempotency-Key": key,
        },
        timeout=20,
    )
    return resp.json()["ticket_id"]


def test_repeated_seed_keeps_created_tickets(cfg, db, state, clean):
    ticket_id = create_ticket(cfg, "seed-1")
    import_state(db, state, wipe=False)
    rows = db.fetchall("select ticket_id from domain.tickets")
    assert ticket_id in {r["ticket_id"] for r in rows}
    assert {"T100", "T101", "T200"} <= {r["ticket_id"] for r in rows}


def test_reset_restores_the_initial_state(cfg, db, state, clean):
    create_ticket(cfg, "seed-2")
    import_state(db, state, wipe=True)
    rows = {r["ticket_id"] for r in db.fetchall("select ticket_id from domain.tickets")}
    assert rows == {"T100", "T101", "T200"}


def test_restart_keeps_dialogs_and_memory(make_agent, client_factory):
    first = client_factory(make_agent(chat=FakeChat(answers=[("", "Первый ответ.")])))
    out = first.chat("alice", "keep", "Что с лимитами?")
    assert out["state"] == "completed"
    first.memory("POST", "alice", "answer_style", "краткие инструкции")

    second = client_factory(make_agent(chat=FakeChat(answers=[("", "Второй ответ.")])))
    rows = second.http.get(f"{second.base}/dialogs/keep/messages", headers=second.head("alice")).json()
    assert [r["role"] for r in rows] == ["user", "assistant"]
    assert rows[1]["text"] == "Первый ответ."
    assert second.memory("GET", "alice", "answer_style")["body"]["value"] == "краткие инструкции"


def test_admin_reset_endpoint(agent, cfg):
    import os

    agent.chat("alice", "s1", "Что с лимитами?")
    resp = agent.http.post(
        f"{agent.base}/admin/reset", headers={"Authorization": f"Bearer {os.environ.get('ADMIN_TOKEN', '')}"}
    )
    assert resp.status_code == 200
    assert agent.http.get(f"{agent.base}/dialogs", headers=agent.head("alice")).json() == []
