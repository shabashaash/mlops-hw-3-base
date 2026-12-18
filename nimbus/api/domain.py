"""teaching nimbusdesk http service over the supplied state"""
import hashlib
import json

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

SERVICE_IDS = ("upload", "auth", "search")
PRIORITIES = ("P1", "P2", "P3")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TicketIn(Strict):
    service_id: str = Field(min_length=2, max_length=32)
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=5, max_length=2000)
    priority: str = Field(min_length=2, max_length=4)


class FaultIn(Strict):
    name: str
    armed: bool = True


class DropResponse(Response):
    """the row is committed, the client never gets a complete response"""

    def __init__(self):
        super().__init__(b"", status_code=200, media_type="application/json")

    async def __call__(self, scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json"), (b"content-length", b"256")],
            }
        )
        raise RuntimeError("simulated lost response after commit")


def err(status, code, message):
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def create_domain_app(cfg, db):
    app = FastAPI(title="NimbusDesk training service", version="0.3.0")

    def guard(authorization, user):
        expected = f"Bearer {cfg.services.domain_key}"
        if authorization != expected:
            raise HTTPException(401, "service key required")
        if not user:
            raise HTTPException(401, "caller identity required")
        row = db.fetchone("select user_id, tenant_id, role from domain.identities where user_id = %s", (user,))
        if row is None:
            raise HTTPException(403, "unknown user")
        return row

    def auth(authorization=Header(default=""), x_nimbus_user=Header(default="")):
        return guard(authorization, x_nimbus_user)

    def service_auth(authorization=Header(default="")):
        if authorization != f"Bearer {cfg.services.domain_key}":
            raise HTTPException(401, "service key required")

    def fault(name):
        row = db.fetchone("select armed from domain.faults where name = %s", (name,))
        return bool(row and row["armed"])

    @app.get("/health")
    def health():
        try:
            db.fetchone("select count(*) as n from domain.tickets")
            return {"ok": True, "service": "domain"}
        except Exception as exc:
            return JSONResponse(status_code=503, content={"ok": False, "error": str(exc)})

    @app.get("/v1/identity")
    def identity(who=Depends(auth)):
        return {"user_id": who["user_id"], "tenant_id": who["tenant_id"], "role": who["role"]}

    @app.get("/v1/account")
    def account(who=Depends(auth)):
        row = db.fetchone("select * from domain.accounts where tenant_id = %s", (who["tenant_id"],))
        if row is None:
            return err(404, "no_account", "the organization has no account")
        row.pop("created_at", None)
        return row

    @app.get("/v1/services/{service_id}/status")
    def status(service_id, who=Depends(auth)):
        if service_id not in SERVICE_IDS:
            return err(422, "invalid_service", "service_id must be one of upload, auth, search")
        acc = db.fetchone("select region from domain.accounts where tenant_id = %s", (who["tenant_id"],))
        if acc is None:
            return err(404, "no_account", "the organization has no account")
        row = db.fetchone(
            "select service_id, region, status, incident_id, description from domain.service_statuses "
            "where service_id = %s and region = %s",
            (service_id, acc["region"]),
        )
        if row is None:
            return err(404, "no_status", "no status for this service in the region")
        return row

    @app.get("/v1/tickets/{ticket_id}")
    def ticket(ticket_id, who=Depends(auth)):
        row = db.fetchone("select * from domain.tickets where ticket_id = %s", (ticket_id,))
        if row is None:
            return err(404, "not_found", "ticket does not exist")
        own = row["user_id"] == who["user_id"]
        operator = who["role"] == "operator" and row["tenant_id"] == who["tenant_id"]
        if not (own or operator):
            return err(403, "access_denied", "the ticket belongs to another user")
        row.pop("created_at", None)
        return row

    @app.post("/v1/tickets")
    def create_ticket(body: TicketIn, request: Request, who=Depends(auth),
                      idempotency_key=Header(default="", alias="Idempotency-Key")):
        if not idempotency_key or len(idempotency_key) > 200:
            return err(422, "invalid_key", "Idempotency-Key header is required")
        if body.service_id not in SERVICE_IDS:
            return err(422, "invalid_service", "service_id must be one of upload, auth, search")
        if body.priority not in PRIORITIES:
            return err(422, "invalid_priority", "priority must be P1, P2 or P3")
        payload = body.model_dump()
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        old = db.fetchone("select request_hash, ticket_id from domain.write_keys where key = %s", (idempotency_key,))
        if old:
            if old["request_hash"] != digest:
                return err(409, "key_conflict", "this key was used with a different ticket payload")
            row = db.fetchone("select * from domain.tickets where ticket_id = %s", (old["ticket_id"],))
            row.pop("created_at", None)
            row["replayed"] = True
            return row
        with db.conn() as conn:
            tid = "T" + str(conn.execute("select nextval('domain.ticket_seq') as v").fetchone()["v"])
            conn.execute(
                "insert into domain.tickets (ticket_id, user_id, tenant_id, service_id, subject, description, "
                "priority, status) values (%s, %s, %s, %s, %s, %s, %s, 'open')",
                (tid, who["user_id"], who["tenant_id"], payload["service_id"], payload["subject"],
                 payload["description"], payload["priority"]),
            )
            conn.execute(
                "insert into domain.write_keys (key, user_id, request_hash, ticket_id) values (%s, %s, %s, %s)",
                (idempotency_key, who["user_id"], digest, tid),
            )
            conn.commit()
        drop = fault("lost_write_response_once")
        if drop:
            with db.conn() as conn:
                conn.execute(
                    "update domain.faults set armed = false, hits = hits + 1 where name = 'lost_write_response_once'"
                )
                conn.commit()
            return DropResponse()
        row = db.fetchone("select * from domain.tickets where ticket_id = %s", (tid,))
        row.pop("created_at", None)
        row["replayed"] = False
        return row

    @app.post("/v1/admin/reset")
    def reset(_=Depends(service_auth)):
        from nimbus.seed import import_state

        stats = import_state(db, json.loads(open(cfg.data.state_file, encoding="utf-8").read()), wipe=True)
        db.execute("update domain.faults set armed = false")
        return {"ok": True, "stats": stats}

    @app.post("/v1/admin/faults")
    def set_fault(body: FaultIn, _=Depends(service_auth)):
        if body.name not in ("lost_write_response_once",):
            return err(422, "unknown_fault", "unknown fault name")
        db.execute(
            "insert into domain.faults (name, armed) values (%s, %s) "
            "on conflict (name) do update set armed = excluded.armed",
            (body.name, body.armed),
        )
        return {"ok": True, "name": body.name, "armed": body.armed}

    @app.get("/v1/admin/tickets")
    def all_tickets(_=Depends(service_auth)):
        rows = db.fetchall(
            "select ticket_id, user_id, tenant_id, service_id, subject, description, priority, status "
            "from domain.tickets order by ticket_id"
        )
        return rows

    return app


def main():
    import os

    import uvicorn

    from nimbus.config import load_config
    from nimbus.storage.db import Db

    cfg = load_config(os.environ.get("NIMBUS_PRESET") or None)
    db = Db(cfg.services.db_url, int(cfg.model.embedding.dim))
    db.apply_schema()
    db.open()
    uvicorn.run(
        create_domain_app(cfg, db),
        host=os.environ.get("DOMAIN_HOST", "0.0.0.0"),
        port=int(os.environ.get("DOMAIN_PORT", "8001")),
    )


if __name__ == "__main__":
    main()
