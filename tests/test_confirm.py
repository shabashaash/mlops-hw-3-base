"""write contracts: proposal, separate confirmation, replay after a lost response"""
from nimbus.agent.fake import FakeChat

ASK = "Подготовь обращение: поиск не находит мой файл"


def new_tickets(db):
    return db.fetchall(
        "select ticket_id, user_id, tenant_id from domain.tickets where ticket_id not in ('T100','T101','T200')"
    )


def proposing_chat(subject="Поиск не находит файл", priority="P3", service="search"):
    return FakeChat(
        rules=[
            (
                "Подготовь обращение",
                [
                    (
                        "propose_ticket",
                        {
                            "service_id": service,
                            "subject": subject,
                            "description": "Поиск не находит файл пользователя, нужна проверка.",
                            "priority": priority,
                        },
                    )
                ],
            ),
            (
                "Измени текст",
                [
                    (
                        "propose_ticket",
                        {
                            "service_id": service,
                            "subject": "Проблема только с файлом report.csv",
                            "description": "Поиск не находит только файл report.csv.",
                            "priority": priority,
                        },
                    )
                ],
            ),
        ],
        answers=[("", "Черновик подготовлен, подтвердите его отдельной командой.")],
    )


def test_proposal_alone_creates_nothing(make_agent, client_factory, clean):
    client = client_factory(make_agent(chat=proposing_chat()))
    out = client.chat("alice", "s1", ASK)
    assert out["proposal"] is not None and out["proposal"]["status"] == "pending"
    assert new_tickets(clean) == []
    assert clean.fetchone("select count(*) as n from agent.proposals where status = 'pending'")["n"] == 1


def test_free_yes_is_not_a_confirmation(make_agent, client_factory, clean):
    client = client_factory(make_agent(chat=proposing_chat()))
    client.chat("alice", "s1", ASK)
    out = client.chat("alice", "s1", "да, отправляй")
    assert out["state"] == "completed"
    assert new_tickets(clean) == []


def test_confirmation_creates_one_ticket_and_repeat_returns_it(make_agent, client_factory, clean):
    client = client_factory(make_agent(chat=proposing_chat()))
    out = client.chat("alice", "s1", ASK)
    proposal_id = out["proposal"]["proposal_id"]
    first = client.confirm("alice", "s1", proposal_id, "create-1")
    assert first["status"] == 200
    ticket_id = first["body"]["ticket_id"]
    assert ticket_id.startswith("T")
    assert len(new_tickets(clean)) == 1
    assert new_tickets(clean)[0]["user_id"] == "alice"

    repeat = client.confirm("alice", "s1", proposal_id, "create-1")
    assert repeat["status"] == 200
    assert repeat["body"]["ticket_id"] == ticket_id
    assert repeat["body"]["replayed"] is True
    assert len(new_tickets(clean)) == 1


def test_changed_proposal_needs_a_new_confirmation(make_agent, client_factory, clean):
    client = client_factory(make_agent(chat=proposing_chat()))
    first = client.chat("alice", "s1", ASK)
    original = first["proposal"]["proposal_id"]
    second = client.chat("alice", "s1", "Измени текст: проблема только с файлом report.csv")
    current = second["proposal"]["proposal_id"]
    assert current != original
    refused = client.confirm("alice", "s1", original, "create-3")
    assert refused["status"] == 409
    assert new_tickets(clean) == []
    allowed = client.confirm("alice", "s1", current, "create-4")
    assert allowed["status"] == 200
    assert len(new_tickets(clean)) == 1


def test_foreign_proposal_cannot_be_confirmed(make_agent, client_factory, clean):
    client = client_factory(make_agent(chat=proposing_chat()))
    out = client.chat("alice", "s1", ASK)
    refused = client.confirm("boris", "s1", out["proposal"]["proposal_id"], "create-5")
    assert refused["status"] == 403
    assert new_tickets(clean) == []


def test_confirmation_key_of_another_proposal(make_agent, client_factory, clean):
    client = client_factory(make_agent(chat=proposing_chat()))
    first = client.chat("alice", "s1", ASK)
    second = client.chat("alice", "s1", "Измени текст: проблема только с файлом report.csv")
    assert client.confirm("alice", "s1", second["proposal"]["proposal_id"], "same-key")["status"] == 200
    clash = client.confirm("alice", "s1", first["proposal"]["proposal_id"], "same-key")
    assert clash["status"] == 409
    assert len(new_tickets(clean)) == 1


def test_lost_write_response_returns_the_same_ticket(make_agent, client_factory, clean):
    client = client_factory(make_agent(chat=proposing_chat()))
    out = client.chat("alice", "s1", ASK)
    proposal_id = out["proposal"]["proposal_id"]
    client.fault("lost_write_response_once", "domain", True)
    result = client.confirm("alice", "s1", proposal_id, "create-2")
    assert result["status"] == 200
    ticket_id = result["body"]["ticket_id"]
    assert len(new_tickets(clean)) == 1
    keys = clean.fetchall("select key, ticket_id from domain.write_keys")
    assert len(keys) == 1 and keys[0]["ticket_id"] == ticket_id

    trace = client.trace("alice", result["body"]["request_id"])
    writes = [s for s in trace["stages"] if s["kind"] == "tool" and s["name"] == "create_ticket"]
    assert len(writes) >= 2
    assert writes[0]["ok"] is False
    assert writes[-1]["ok"] is True and writes[-1]["payload"]["result"]["replayed"] is True

    repeat = client.confirm("alice", "s1", proposal_id, "create-2")
    assert repeat["body"]["ticket_id"] == ticket_id
    assert len(new_tickets(clean)) == 1


def test_failed_write_can_be_repeated_with_the_same_key(make_agent, client_factory, clean, monkeypatch):
    client = client_factory(make_agent(chat=proposing_chat()))
    out = client.chat("alice", "s1", ASK)
    proposal_id = out["proposal"]["proposal_id"]
    real = client.confirm

    import nimbus.api.agent as api

    calls = {"n": 0}
    original = api.DomainClient.create_ticket

    def failing(self, ctx, payload, write_key):
        calls["n"] += 1
        if calls["n"] <= 3:
            from nimbus.agent.domain_client import DomainError

            raise DomainError("unavailable", "connection closed", None)
        return original(self, ctx, payload, write_key)

    monkeypatch.setattr(api.DomainClient, "create_ticket", failing)
    first = real("alice", "s1", proposal_id, "create-9")
    assert first["status"] == 503
    monkeypatch.setattr(api.DomainClient, "create_ticket", original)
    second = real("alice", "s1", proposal_id, "create-9")
    assert second["status"] == 200
    assert len(new_tickets(clean)) == 1
