"""agent http api: sse answers, memory, confirmation and observability"""
import asyncio
import json
import os
import statistics
import threading
import time
import uuid

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from nimbus.agent.domain_client import DomainClient, DomainError
from nimbus.agent.engine import Engine
from nimbus.agent.llm import ChatClient, Embedder
from nimbus.agent.memory import Memory
from nimbus.agent.retrieval import Retrieval
from nimbus.agent.tools import Tools, schema_version
from nimbus.agent.trace import Trace
from nimbus.api.security import Auth, check_admin
from nimbus.config import load_config, parse_tokens, versions
from nimbus.storage.db import Db


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MessageIn(Strict):
    text: str = Field(min_length=1, max_length=8000)
    request_key: str = Field(min_length=3, max_length=120)


class MemoryIn(Strict):
    key: str = Field(pattern=r"^[a-z0-9_]{2,40}$")
    value: str = Field(min_length=1, max_length=1000)


class ConfirmIn(Strict):
    idempotency_key: str = Field(min_length=3, max_length=120)


class FaultIn(Strict):
    name: str
    armed: bool = True
    target: str = "agent"


def probe_chat(cfg):
    import httpx

    if not cfg.model.llm.api_key:
        return "no key, answers are not available"
    try:
        resp = httpx.get(
            cfg.model.llm.base_url.rstrip("/") + "/models",
            headers={"Authorization": f"Bearer {cfg.model.llm.api_key}"},
            timeout=10,
        )
        return "ok" if resp.status_code < 400 else f"status {resp.status_code}"
    except Exception as exc:
        return f"unreachable: {exc}"


def sse(event):
    return f"event: {event['event']}\ndata: {json.dumps(event['data'], ensure_ascii=False)}\n\n"


def create_agent_app(cfg, chat=None, embedder=None, domain=None, db=None):
    state = {}

    def get_db():
        return state["db"]

    def build():
        database = db or Db(cfg.services.db_url, int(cfg.model.embedding.dim))
        database.apply_schema()
        database.open()
        emb = embedder or Embedder(cfg.model.embedding)
        chat_client = chat or ChatClient(cfg.model.llm)
        domain_client = domain or DomainClient(cfg.services, retries=int(cfg.runtime.write_retries))
        retrieval = Retrieval(database, emb, cfg.retrieval)
        memory = Memory(database, emb, cfg.retrieval)
        tools = Tools(database, retrieval, domain_client, cfg)
        vers = versions(cfg, schema_version())
        engine = Engine(cfg, database, chat_client, emb, retrieval, memory, tools, vers)
        database.execute(
            "update agent.agent_requests set state = 'interrupted', error = 'process restart', finished_at = now() "
            "where state = 'running'"
        )
        state.update(
            {
                "db": database,
                "embedder": emb,
                "chat": chat_client,
                "domain": domain_client,
                "retrieval": retrieval,
                "memory": memory,
                "tools": tools,
                "engine": engine,
                "versions": vers,
                "auth": Auth(parse_tokens(cfg.auth.tokens), resolve=domain_client.identity),
                "sem": asyncio.Semaphore(int(cfg.runtime.max_parallel_requests)),
            }
        )

    async def lifespan(app):
        if "db" not in state:
            build()
        yield
        state["db"].close()

    app = FastAPI(title="NimbusDesk support agent", version="0.3.0", lifespan=lifespan)

    def current_ctx(authorization=Header(default="")):
        return state["auth"].ctx(authorization)

    def ensure_dialog(dialog_id, user_id, session):
        state["db"].execute(
            "insert into agent.dialogs (dialog_id, user_id, session) values (%s, %s, %s) "
            "on conflict (dialog_id) do nothing",
            (dialog_id, user_id, session),
        )

    @app.get("/health")
    def health():
        out = {"ok": True, "service": "agent"}
        try:
            state["db"].fetchone("select 1 as ok")
            state["db"].fetchone("select '[1,2,3]'::vector <=> '[1,2,3]'::vector as d")
            out["postgres"] = "ok"
            out["vector"] = "ok"
        except Exception as exc:
            out["ok"] = False
            out["postgres"] = f"error: {exc}"
        try:
            got = state["domain"].health()
            out["domain"] = "ok" if got["status"] == 200 else f"status {got['status']}"
        except Exception as exc:
            out["domain"] = f"error: {exc}"
        out["versions"] = state["versions"]
        out["model"] = {"chat": state["chat"].model, "embedding": state["embedder"].model}
        out["llm_configured"] = bool(cfg.model.llm.api_key)
        out["llm"] = probe_chat(cfg)
        return out

    @app.get("/dialogs")
    def dialogs(ctx=Depends(current_ctx)):
        return state["db"].fetchall(
            "select session, created_at from agent.dialogs where user_id = %s order by created_at",
            (ctx.user_id,),
        )

    @app.get("/dialogs/{session}/messages")
    def messages(session, ctx=Depends(current_ctx)):
        dialog_id = f"{ctx.user_id}:{session}"
        return state["db"].fetchall(
            "select role, text, request_id, created_at from agent.messages where dialog_id = %s order by id",
            (dialog_id,),
        )

    @app.get("/dialogs/{session}/proposals")
    def proposals(session, ctx=Depends(current_ctx)):
        dialog_id = f"{ctx.user_id}:{session}"
        return state["db"].fetchall(
            "select proposal_id, service_id, subject, description, priority, status, ticket_id, created_at "
            "from agent.proposals where dialog_id = %s and user_id = %s order by created_at",
            (dialog_id, ctx.user_id),
        )

    @app.post("/dialogs/{session}/messages")
    async def send_message(session, body: MessageIn, ctx=Depends(current_ctx)):
        if len(body.text) > int(cfg.runtime.max_input_chars):
            raise HTTPException(413, "message is too long")
        if not body.text.strip():
            raise HTTPException(422, "message is empty")
        dialog_id = f"{ctx.user_id}:{session}"
        ensure_dialog(dialog_id, ctx.user_id, session)
        old = state["db"].fetchone(
            "select request_id, text, state, events from agent.agent_requests "
            "where user_id = %s and dialog_id = %s and request_key = %s",
            (ctx.user_id, dialog_id, body.request_key),
        )
        if old:
            if old["text"] != body.text:
                raise HTTPException(409, "this request key was used with another message")
            if old["state"] == "running":
                raise HTTPException(409, "this request is still running")
            stored = old["events"] if isinstance(old["events"], list) else json.loads(old["events"] or "[]")

            async def replay():
                for event in stored:
                    yield sse(event)

            return StreamingResponse(replay(), media_type="text/event-stream")

        request_id = "req-" + uuid.uuid4().hex[:16]
        vers = state["versions"]
        try:
            with state["db"].conn() as conn:
                conn.execute(
                    "insert into agent.agent_requests (request_id, dialog_id, user_id, request_key, text, state, "
                    "model, config_version, prompt_version, tool_schema_version, corpus_version) "
                    "values (%s, %s, %s, %s, %s, 'running', %s, %s, %s, %s, %s)",
                    (
                        request_id,
                        dialog_id,
                        ctx.user_id,
                        body.request_key,
                        body.text,
                        state["chat"].model,
                        vers["config"],
                        vers["prompts"],
                        vers["tool_schema"],
                        vers["corpus"],
                    ),
                )
                conn.execute(
                    "insert into agent.messages (dialog_id, role, text, request_id) values (%s, 'user', %s, %s)",
                    (dialog_id, body.text, request_id),
                )
                conn.commit()
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "another request of this dialog is still running")

        try:
            await asyncio.wait_for(state["sem"].acquire(), timeout=0.05)
        except asyncio.TimeoutError:
            state["db"].execute(
                "update agent.agent_requests set state = 'rejected', error = 'too many parallel requests', "
                "finished_at = now() where request_id = %s",
                (request_id,),
            )
            raise HTTPException(429, "too many parallel requests")

        queue = asyncio.Queue()
        cancel = threading.Event()
        loop = asyncio.get_running_loop()
        engine = state["engine"]

        def emit(event):
            loop.call_soon_threadsafe(queue.put_nowait, event)

        task = asyncio.create_task(
            asyncio.to_thread(engine.run, ctx, dialog_id, session, body.text, request_id, emit, cancel)
        )

        def done(_):
            state["sem"].release()
            loop.call_soon_threadsafe(queue.put_nowait, None)

        task.add_done_callback(done)

        async def gen():
            try:
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=float(cfg.runtime.keepalive_s))
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if event is None:
                        break
                    yield sse(event)
            finally:
                if not task.done():
                    cancel.set()
                try:
                    await asyncio.shield(task)
                except Exception:
                    pass

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/requests/{request_id}")
    def request_state(request_id, ctx=Depends(current_ctx)):
        row = state["db"].fetchone(
            "select request_id, dialog_id, state, error, ttft_ms, duration_ms, usage, created_at, finished_at "
            "from agent.agent_requests where request_id = %s and user_id = %s",
            (request_id, ctx.user_id),
        )
        if row is None:
            raise HTTPException(404, "unknown request")
        return row

    @app.get("/requests/{request_id}/trace")
    def request_trace(request_id, ctx=Depends(current_ctx)):
        row = state["db"].fetchone(
            "select request_id from agent.agent_requests where request_id = %s and user_id = %s",
            (request_id, ctx.user_id),
        )
        if row is None:
            raise HTTPException(404, "unknown request")
        return Trace(state["db"], request_id, state["versions"]).export()

    @app.get("/metrics")
    def metrics(ctx=Depends(current_ctx)):
        rows = state["db"].fetchall(
            "select ttft_ms, duration_ms, state, usage from agent.agent_requests where finished_at is not null"
        )
        ttfts = [r["ttft_ms"] for r in rows if r["ttft_ms"] is not None]
        durs = [r["duration_ms"] for r in rows if r["duration_ms"] is not None]
        bad = [r for r in rows if r["state"] != "completed"]
        tokens_in = tokens_out = cost = provider_cost = 0
        for row in rows:
            usage = row["usage"] if isinstance(row["usage"], dict) else json.loads(row["usage"] or "{}")
            tokens_in += int(usage.get("prompt_tokens") or 0)
            tokens_out += int(usage.get("completion_tokens") or 0)
            cost += float(usage.get("cost") or 0)
            provider_cost += float(usage.get("price_estimate") or 0)
        return {
            "requests": len(rows),
            "median_ttft_ms": round(statistics.median(ttfts), 1) if ttfts else None,
            "median_duration_ms": round(statistics.median(durs), 1) if durs else None,
            "error_rate": round(len(bad) / len(rows), 4) if rows else 0.0,
            "without_text": len(rows) - len(ttfts),
            "prompt_tokens": tokens_in,
            "completion_tokens": tokens_out,
            "cost": round(cost, 6),
            "price_estimate": round(provider_cost, 6),
            "prices_per_mtok": {
                "in": float(cfg.model.llm.price_in_per_mtok or 0),
                "out": float(cfg.model.llm.price_out_per_mtok or 0),
            },
            "limits": {
                "max_steps": int(cfg.runtime.max_steps),
                "max_tool_calls": int(cfg.runtime.max_tool_calls),
                "max_repeat_calls": int(cfg.runtime.max_repeat_calls),
                "max_request_tokens": int(cfg.runtime.max_request_tokens),
                "max_output_tokens": int(cfg.model.llm.max_output_tokens),
                "request_timeout_s": int(cfg.runtime.request_timeout_s),
                "max_parallel_requests": int(cfg.runtime.max_parallel_requests),
            },
        }

    @app.post("/memory")
    def remember(body: MemoryIn, ctx=Depends(current_ctx)):
        return state["memory"].save(ctx.user_id, body.key, body.value)

    @app.get("/memory")
    def memory_list(ctx=Depends(current_ctx)):
        return state["memory"].list(ctx.user_id)

    @app.get("/memory/{key}")
    def memory_get(key, ctx=Depends(current_ctx)):
        fact = state["memory"].get(ctx.user_id, key)
        if fact is None:
            raise HTTPException(404, "no such fact")
        return fact

    @app.delete("/memory/{key}")
    def memory_delete(key, ctx=Depends(current_ctx)):
        deleted = state["memory"].delete(ctx.user_id, key)
        if not deleted:
            raise HTTPException(404, "no such fact")
        return {"deleted": True, "key": key}

    @app.post("/dialogs/{session}/proposals/{proposal_id}/confirm")
    def confirm(session, proposal_id, body: ConfirmIn, ctx=Depends(current_ctx)):
        db = state["db"]
        dialog_id = f"{ctx.user_id}:{session}"
        prop = db.fetchone("select * from agent.proposals where proposal_id = %s", (proposal_id,))
        if prop is None:
            raise HTTPException(404, "unknown proposal")
        if prop["user_id"] != ctx.user_id or prop["dialog_id"] != dialog_id:
            raise HTTPException(403, "the proposal belongs to another user")
        old = db.fetchone(
            "select * from agent.confirmations where user_id = %s and idempotency_key = %s",
            (ctx.user_id, body.idempotency_key),
        )
        if old and (old["proposal_id"] != proposal_id or old["content_hash"] != prop["content_hash"]):
            raise HTTPException(409, "this confirmation key belongs to another proposal")
        if old and old["state"] == "done":
            return {
                "state": "confirmed",
                "ticket_id": old["ticket_id"],
                "proposal_id": proposal_id,
                "replayed": True,
            }
        if prop["status"] == "superseded":
            raise HTTPException(409, "the proposal was changed, confirm the current one")
        if prop["status"] == "confirmed" and prop["ticket_id"]:
            return {
                "state": "confirmed",
                "ticket_id": prop["ticket_id"],
                "proposal_id": proposal_id,
                "replayed": True,
            }

        request_id = "cfr-" + uuid.uuid4().hex[:16]
        vers = state["versions"]
        try:
            db.execute(
                "insert into agent.agent_requests (request_id, dialog_id, user_id, request_key, text, state, model, "
                "config_version, prompt_version, tool_schema_version, corpus_version) "
                "values (%s, %s, %s, %s, %s, 'running', %s, %s, %s, %s, %s)",
                (
                    request_id,
                    dialog_id,
                    ctx.user_id,
                    f"confirm:{body.idempotency_key}:{uuid.uuid4().hex[:8]}",
                    f"confirm {proposal_id}",
                    state["chat"].model,
                    vers["config"],
                    vers["prompts"],
                    vers["tool_schema"],
                    vers["corpus"],
                ),
            )
        except psycopg.errors.UniqueViolation:
            raise HTTPException(409, "another request of this dialog is still running")
        trace = Trace(db, request_id, vers)
        if not old:
            db.execute(
                "insert into agent.confirmations (user_id, proposal_id, content_hash, idempotency_key, state) "
                "values (%s, %s, %s, %s, 'pending')",
                (ctx.user_id, proposal_id, prop["content_hash"], body.idempotency_key),
            )
        trace.stage(
            "confirm",
            "proposal",
            True,
            0.0,
            {
                "proposal_id": proposal_id,
                "content_hash": prop["content_hash"],
                "idempotency_key": body.idempotency_key,
                "user": ctx.as_dict(),
            },
        )
        write_key = f"{ctx.user_id}:{proposal_id}:{prop['content_hash'][:12]}"
        payload = {
            "service_id": prop["service_id"],
            "subject": prop["subject"],
            "description": prop["description"],
            "priority": prop["priority"],
        }
        attempts = int(cfg.runtime.write_retries)
        ticket = None
        last_error = None
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                ticket = state["domain"].create_ticket(ctx, payload, write_key)
                trace.stage(
                    "tool",
                    "create_ticket",
                    True,
                    round((time.perf_counter() - started) * 1000, 1),
                    {
                        "attempt": attempt,
                        "write_key": write_key,
                        "result": {"ticket_id": ticket["ticket_id"], "replayed": ticket.get("replayed", False)},
                    },
                )
                break
            except DomainError as exc:
                last_error = exc
                trace.stage(
                    "tool",
                    "create_ticket",
                    False,
                    round((time.perf_counter() - started) * 1000, 1),
                    {"attempt": attempt, "write_key": write_key, "error": {"code": exc.code, "message": exc.message}},
                )
                if exc.status is not None:
                    break
        if ticket is None:
            detail = "the write outcome is unknown, repeat the same confirmation" if last_error.status is None else last_error.message
            db.execute(
                "update agent.confirmations set state = 'failed', detail = %s where user_id = %s and idempotency_key = %s",
                (detail, ctx.user_id, body.idempotency_key),
            )
            db.execute(
                "update agent.agent_requests set state = 'dependency_error', error = %s, finished_at = now() "
                "where request_id = %s",
                (detail, request_id),
            )
            status = 503 if last_error.status is None else 502
            return JSONResponse(
                status_code=status,
                content={"state": "unknown", "error": {"code": last_error.code, "message": detail}},
            )
        db.execute(
            "update agent.proposals set status = 'confirmed', ticket_id = %s, decided_at = now() where proposal_id = %s",
            (ticket["ticket_id"], proposal_id),
        )
        db.execute(
            "update agent.confirmations set state = 'done', ticket_id = %s, detail = null "
            "where user_id = %s and idempotency_key = %s",
            (ticket["ticket_id"], ctx.user_id, body.idempotency_key),
        )
        db.execute(
            "update agent.agent_requests set state = 'completed', finished_at = now() where request_id = %s",
            (request_id,),
        )
        return {
            "state": "confirmed",
            "ticket_id": ticket["ticket_id"],
            "proposal_id": proposal_id,
            "replayed": bool(ticket.get("replayed", False)),
            "request_id": request_id,
        }

    @app.post("/admin/reset")
    def admin_reset(authorization=Header(default=""), wipe_domain=True):
        from nimbus.seed import reset_agent

        check_admin(authorization, os.environ.get("ADMIN_TOKEN"))
        reset_agent(state["db"])
        result = {"agent": "reset"}
        if wipe_domain:
            from nimbus.seed import import_state

            state_data = json.loads(open(cfg.data.state_file, encoding="utf-8").read())
            result["domain"] = import_state(state["db"], state_data, wipe=True)
        return result

    @app.post("/admin/faults")
    def admin_fault(body: FaultIn, authorization=Header(default="")):
        check_admin(authorization, os.environ.get("ADMIN_TOKEN"))
        if body.target == "domain":
            state["db"].execute(
                "insert into domain.faults (name, armed) values (%s, %s) "
                "on conflict (name) do update set armed = excluded.armed",
                (body.name, body.armed),
            )
        elif body.name in ("stale_vector_memory",):
            state["db"].execute(
                "insert into agent.faults (name, armed) values (%s, %s) "
                "on conflict (name) do update set armed = excluded.armed",
                (body.name, body.armed),
            )
        else:
            raise HTTPException(422, "unknown fault")
        return {"ok": True, "name": body.name, "armed": body.armed, "target": body.target}

    return app


def main():
    import uvicorn

    cfg = load_config(os.environ.get("NIMBUS_PRESET") or None)
    uvicorn.run(create_agent_app(cfg), host=cfg.services.host, port=int(cfg.services.port))


if __name__ == "__main__":
    main()
