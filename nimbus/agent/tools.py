"""tool schemas, argument checking and execution with a trusted context"""
import hashlib
import json
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

SERVICE_IDS = ("upload", "auth", "search")
PRIORITIES = ("P1", "P2", "P3")


class ToolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmptyArgs(Strict):
    pass


class SearchArgs(Strict):
    query: str = Field(min_length=2, max_length=300)
    max_results: int | None = Field(default=None, ge=1, le=8)


class StatusArgs(Strict):
    service_id: Literal["upload", "auth", "search"]


class TicketArgs(Strict):
    ticket_id: str = Field(pattern=r"^T[0-9]{2,8}$")


class ProposeArgs(Strict):
    service_id: Literal["upload", "auth", "search"]
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=5, max_length=2000)
    priority: Literal["P1", "P2", "P3"]


class AccountOut(BaseModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: float
    storage_limit_gib: float


class StatusOut(BaseModel):
    service_id: str
    region: str
    status: str
    incident_id: str | None = None
    description: str


class TicketOut(BaseModel):
    ticket_id: str
    user_id: str
    tenant_id: str
    service_id: str
    subject: str
    description: str
    priority: str
    status: str


class HitOut(BaseModel):
    chunk_id: str
    document_id: str
    version: int
    title: str
    text: str
    citation: str
    score: float


class SearchOut(BaseModel):
    hits: list[HitOut]
    withheld: list[dict]


class ProposalOut(BaseModel):
    kind: Literal["proposal"]
    proposal_id: str
    service_id: str
    subject: str
    description: str
    priority: str
    content_hash: str
    status: str
    note: str


def _schema(model):
    raw = model.model_json_schema()
    raw.pop("title", None)
    for prop in raw.get("properties", {}).values():
        prop.pop("title", None)
    return raw


def tool_schemas():
    specs = [
        ("search_knowledge", "Search the current documents of the knowledge base", SearchArgs),
        ("get_account", "Plan, region and storage of the caller's own organization", EmptyArgs),
        ("get_service_status", "Current status of one service in the region of the caller's organization", StatusArgs),
        ("get_ticket", "Status of one ticket of the caller, foreign tickets are refused", TicketArgs),
        (
            "propose_ticket",
            "Prepare or replace a ticket draft for a separate user confirmation, never creates a ticket. "
            "A call with changed text makes a new proposal and the previous one expires",
            ProposeArgs,
        ),
    ]
    out = []
    for name, description, model in specs:
        out.append(
            {
                "type": "function",
                "function": {"name": name, "description": description, "parameters": _schema(model)},
            }
        )
    return out


def schema_version():
    blob = json.dumps(tool_schemas(), sort_keys=True, ensure_ascii=False)
    return "tools-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def call_signature(name, args):
    blob = json.dumps({"name": name, "args": args}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def proposal_hash(service_id, subject, description, priority):
    blob = json.dumps(
        {"service_id": service_id, "subject": subject, "description": description, "priority": priority},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class Tools:
    def __init__(self, db, retrieval, domain, cfg):
        self.db = db
        self.retrieval = retrieval
        self.domain = domain
        self.cfg = cfg

    def run(self, name, args, ctx, trace, dialog_id):
        if not isinstance(args, dict):
            raise ToolError("invalid_arguments", "arguments must be an object")
        handler = {
            "search_knowledge": (SearchArgs, self._search),
            "get_account": (EmptyArgs, self._account),
            "get_service_status": (StatusArgs, self._status),
            "get_ticket": (TicketArgs, self._ticket),
            "propose_ticket": (ProposeArgs, self._propose),
        }.get(name)
        if handler is None:
            raise ToolError("unknown_tool", f"tool {name!r} does not exist")
        model, func = handler
        try:
            checked = model.model_validate(args)
        except ValidationError as exc:
            raise ToolError("invalid_arguments", _brief(exc)) from exc
        return func(checked, ctx, trace, dialog_id)

    def _search(self, args, ctx, trace, dialog_id):
        found = self.retrieval.search(args.query, ctx, k=args.max_results, trace=trace)
        out = SearchOut(hits=found["hits"], withheld=found["filtered"])
        return out.model_dump()

    def _account(self, args, ctx, trace, dialog_id):
        return AccountOut(**self.domain.account(ctx)).model_dump()

    def _status(self, args, ctx, trace, dialog_id):
        return StatusOut(**self.domain.status(ctx, args.service_id)).model_dump()

    def _ticket(self, args, ctx, trace, dialog_id):
        return TicketOut(**self.domain.ticket(ctx, args.ticket_id)).model_dump()

    def _propose(self, args, ctx, trace, dialog_id):
        chash = proposal_hash(args.service_id, args.subject, args.description, args.priority)
        same = self.db.fetchone(
            "select proposal_id, status from agent.proposals "
            "where dialog_id = %s and user_id = %s and content_hash = %s and status = 'pending'",
            (dialog_id, ctx.user_id, chash),
        )
        if same:
            proposal_id = same["proposal_id"]
        else:
            proposal_id = f"prop-{uuid.uuid4().hex[:12]}"
            with self.db.conn() as conn:
                conn.execute(
                    "update agent.proposals set status = 'superseded', decided_at = now() "
                    "where dialog_id = %s and user_id = %s and status = 'pending'",
                    (dialog_id, ctx.user_id),
                )
                conn.execute(
                    "insert into agent.proposals (proposal_id, dialog_id, user_id, service_id, subject, "
                    "description, priority, content_hash, status) values (%s, %s, %s, %s, %s, %s, %s, %s, 'pending')",
                    (
                        proposal_id,
                        dialog_id,
                        ctx.user_id,
                        args.service_id,
                        args.subject,
                        args.description,
                        args.priority,
                        chash,
                    ),
                )
                conn.commit()
        out = ProposalOut(
            kind="proposal",
            proposal_id=proposal_id,
            service_id=args.service_id,
            subject=args.subject,
            description=args.description,
            priority=args.priority,
            content_hash=chash,
            status="pending",
            note="nothing was created, the user must confirm this exact proposal with a separate command",
        )
        return out.model_dump()


def _brief(exc):
    parts = []
    for err in exc.errors()[:3]:
        loc = ".".join(str(x) for x in err.get("loc", ())) or "arguments"
        parts.append(f"{loc}: {err.get('msg')}")
    return "; ".join(parts)
