"""loading the supplied data, repeated runs keep created tickets and the index"""
import argparse
import json
from pathlib import Path

from nimbus.agent.retrieval import Retrieval
from nimbus.config import load_config, sha_file
from nimbus.storage.db import Db


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def import_state(db, state, wipe=False):
    stats = {"identities": 0, "accounts": 0, "statuses": 0, "tickets": 0}
    with db.conn() as conn:
        if wipe:
            conn.execute("delete from domain.write_keys")
            conn.execute("delete from domain.tickets")
        for row in state["identities"]:
            conn.execute(
                "insert into domain.identities (user_id, tenant_id, role) values (%s, %s, %s) "
                "on conflict (user_id) do update set tenant_id = excluded.tenant_id, role = excluded.role",
                (row["user_id"], row["tenant_id"], row["role"]),
            )
            stats["identities"] += 1
        for row in state["accounts"]:
            conn.execute(
                "insert into domain.accounts (tenant_id, name, plan, region, storage_used_gib, storage_limit_gib) "
                "values (%s, %s, %s, %s, %s, %s) on conflict (tenant_id) do update set name = excluded.name, "
                "plan = excluded.plan, region = excluded.region, storage_used_gib = excluded.storage_used_gib, "
                "storage_limit_gib = excluded.storage_limit_gib",
                (
                    row["tenant_id"],
                    row["name"],
                    row["plan"],
                    row["region"],
                    row["storage_used_gib"],
                    row["storage_limit_gib"],
                ),
            )
            stats["accounts"] += 1
        for row in state["service_statuses"]:
            conn.execute(
                "insert into domain.service_statuses (service_id, region, status, incident_id, description) "
                "values (%s, %s, %s, %s, %s) on conflict (service_id, region) do update set status = excluded.status, "
                "incident_id = excluded.incident_id, description = excluded.description",
                (row["service_id"], row["region"], row["status"], row["incident_id"], row["description"]),
            )
            stats["statuses"] += 1
        for row in state["tickets"]:
            conn.execute(
                "insert into domain.tickets (ticket_id, user_id, tenant_id, service_id, subject, description, "
                "priority, status) values (%s, %s, %s, %s, %s, %s, %s, %s) "
                "on conflict (ticket_id) do update set subject = excluded.subject, status = excluded.status",
                (
                    row["ticket_id"],
                    row["user_id"],
                    row["tenant_id"],
                    row["service_id"],
                    row["subject"],
                    row["description"],
                    row["priority"],
                    row["status"],
                ),
            )
            stats["tickets"] += 1
        top = conn.execute(
            "select coalesce(max(nullif(regexp_replace(ticket_id, '[^0-9]', '', 'g'), '')::int), 200) as v "
            "from domain.tickets"
        ).fetchone()["v"]
        conn.execute("select setval('domain.ticket_seq', %s, true)", (int(top),))
        conn.commit()
    return stats


def reset_agent(db):
    with db.conn() as conn:
        for table in ("messages", "request_stages", "agent_requests", "confirmations", "proposals",
                      "memory_index", "memory_facts", "dialogs"):
            conn.execute(f"delete from agent.{table}")
        conn.execute("update agent.faults set armed = false")
        conn.commit()


def index_corpus(db, cfg, embedder=None, docs=None):
    from nimbus.agent.llm import Embedder

    docs = docs if docs is not None else read_jsonl(cfg.data.knowledge_file)
    embedder = embedder or Embedder(cfg.model.embedding)
    retrieval = Retrieval(db, embedder, cfg.retrieval)
    stats = retrieval.index_documents(docs)
    version = f"corpus-{sha_file(Path(cfg.data.knowledge_file))}"
    with db.conn() as conn:
        conn.execute(
            "insert into agent.meta (key, value) values ('corpus_version', %s) "
            "on conflict (key) do update set value = excluded.value",
            (version,),
        )
        conn.execute(
            "insert into agent.meta (key, value) values ('indexed_dim', %s) "
            "on conflict (key) do update set value = excluded.value",
            (str(db.dim),),
        )
        conn.commit()
    stats["corpus_version"] = version
    return stats


def main():
    parser = argparse.ArgumentParser(description="load the supplied nimbusdesk data")
    parser.add_argument("--preset", default=None)
    parser.add_argument("--reset", action="store_true", help="restore the initial state, drops dialogs and tickets")
    args = parser.parse_args()
    cfg = load_config(args.preset)
    db = Db(cfg.services.db_url, int(cfg.model.embedding.dim))
    db.apply_schema()
    state = json.loads(Path(cfg.data.state_file).read_text(encoding="utf-8"))
    if args.reset:
        reset_agent(db)
    stats = import_state(db, state, wipe=args.reset)
    print("domain:", json.dumps(stats, ensure_ascii=False))
    index = index_corpus(db, cfg)
    print("index:", json.dumps(index, ensure_ascii=False))
    db.close()


if __name__ == "__main__":
    main()
