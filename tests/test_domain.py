"""contracts of the training http service"""
import httpx


def http(cfg, user):
    return httpx.Client(
        base_url=cfg.services.domain_url.rstrip("/"),
        headers={"Authorization": f"Bearer {cfg.services.domain_key}", "X-Nimbus-User": user},
        timeout=20,
    )


def test_account_and_status_come_from_the_tenant(cfg, clean):
    alice = http(cfg, "alice")
    boris = http(cfg, "boris")
    assert alice.get("/v1/account").json()["plan"] == "Team"
    assert boris.get("/v1/account").json()["plan"] == "Business"
    upload = alice.get("/v1/services/upload/status").json()
    assert upload["status"] == "degraded" and upload["region"] == "eu" and upload["incident_id"] == "INC-17"
    auth = boris.get("/v1/services/auth/status").json()
    assert auth["status"] == "outage" and auth["region"] == "us"


def test_invalid_requests_are_rejected(cfg, clean):
    alice = http(cfg, "alice")
    assert alice.get("/v1/services/billing/status").status_code == 422
    assert alice.get("/v1/identity", headers={"X-Nimbus-User": "nobody"}).status_code == 403
    no_user = httpx.get(
        f"{cfg.services.domain_url.rstrip('/')}/v1/account",
        headers={"Authorization": f"Bearer {cfg.services.domain_key}"},
        timeout=20,
    )
    assert no_user.status_code == 401
    ticket = alice.post(
        "/v1/tickets",
        json={"service_id": "search", "subject": "тема", "description": "описание", "priority": "P3"},
    )
    assert ticket.status_code == 422
    bad = alice.post(
        "/v1/tickets",
        json={"service_id": "billing", "subject": "тема", "description": "описание", "priority": "P3"},
        headers={"Idempotency-Key": "k-bad"},
    )
    assert bad.status_code == 422


def test_ticket_access_rules(cfg, clean):
    alice = http(cfg, "alice")
    assert alice.get("/v1/tickets/T100").json()["status"] == "open"
    assert alice.get("/v1/tickets/T101").status_code == 403
    assert alice.get("/v1/tickets/T200").status_code == 403
    assert alice.get("/v1/tickets/T999").status_code == 404
    olga = http(cfg, "olga")
    assert olga.get("/v1/tickets/T101").json()["status"] == "in_progress"
    assert olga.get("/v1/tickets/T200").status_code == 403


def test_write_key_replay_and_conflict(cfg, clean):
    alice = http(cfg, "alice")
    body = {"service_id": "search", "subject": "тема", "description": "описание проблемы", "priority": "P3"}
    head = {"Idempotency-Key": "k-1"}
    first = alice.post("/v1/tickets", json=body, headers=head)
    second = alice.post("/v1/tickets", json=body, headers=head)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["ticket_id"] == second.json()["ticket_id"]
    assert second.json()["replayed"] is True
    other = dict(body, subject="другая тема")
    assert alice.post("/v1/tickets", json=other, headers=head).status_code == 409
    rows = clean.fetchall("select ticket_id from domain.tickets where ticket_id not in ('T100','T101','T200')")
    assert len(rows) == 1
