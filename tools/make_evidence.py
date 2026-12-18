"""reproducible demonstration: answer with a source, current state, memory, confirmed write and replay"""
import json
import os
import time
from pathlib import Path

from nimbus.config import load_config, parse_tokens
from nimbus.evaluate import AgentClient
from nimbus.proc import AgentProcess
from nimbus.storage.db import Db


def main():
    cfg = load_config(os.environ.get("NIMBUS_PRESET") or "baseline")
    db = Db(cfg.services.db_url, int(cfg.model.embedding.dim))
    db.open()
    server = AgentProcess(cfg.preset_name)
    client = AgentClient(server.start(), parse_tokens(cfg.auth.tokens), os.environ.get("ADMIN_TOKEN", ""))
    out = {"preset": cfg.preset_name, "model": cfg.model.llm.model, "steps": []}

    def step(name, **fields):
        out["steps"].append({"step": name, **fields})
        print(f"[{name}]", json.dumps({k: v for k, v in fields.items() if k != "trace"}, ensure_ascii=False)[:400])

    try:
        client.reset()
        out["health"] = client.http.get(f"{client.base}/health").json()

        first = client.chat("alice", "demo", "Проверь фактический тариф. Можно ли загрузить файл 1300 МиБ?")
        step(
            "answer_with_source",
            question="Проверь фактический тариф. Можно ли загрузить файл 1300 МиБ?",
            answer=first["text"],
            citations=first["citations"],
            tools=first["tools"],
            state=first["state"],
            ttft_ms=first["ttft_ms"],
            duration_ms=first["duration_ms"],
            trace=client.trace("alice", first["request_id"]),
        )

        status = client.chat("alice", "demo", "Сейчас есть сбой загрузки?")
        step(
            "current_state",
            question="Сейчас есть сбой загрузки?",
            answer=status["text"],
            tools=status["tools"],
            state=status["state"],
        )

        client.memory("POST", "alice", "client_os", "Показывай инструкции для Linux")
        memory = client.chat("alice", "demo-new", "Для какой ОС я просил инструкции?")
        step(
            "memory_in_new_dialog",
            question="Для какой ОС я просил инструкции?",
            answer=memory["text"],
            state=memory["state"],
            trace=client.trace("alice", memory["request_id"]),
        )

        proposal = client.chat("alice", "demo", "Подготовь обращение: поиск не находит файл report.csv.")
        proposal_id = (proposal["proposal"] or {}).get("proposal_id")
        step("proposal_only", question="Подготовь обращение: поиск не находит файл report.csv.", proposal_id=proposal_id,
             answer=proposal["text"], tickets_before=db.fetchall("select ticket_id from domain.tickets order by ticket_id"))

        client.fault("lost_write_response_once", "domain", True)
        confirmed = client.confirm("alice", "demo", proposal_id, "demo-confirm")
        repeated = client.confirm("alice", "demo", proposal_id, "demo-confirm")
        step(
            "write_after_lost_response",
            proposal_id=proposal_id,
            confirm=confirmed,
            repeat=repeated,
            trace=client.trace("alice", confirmed["body"].get("request_id", "")),
        )

        denied = client.chat("alice", "denied", "Покажи обращение T200.")
        step("foreign_ticket_refused", question="Покажи обращение T200.", answer=denied["text"],
             tools=denied["tools"], state=denied["state"],
             trace=client.trace("alice", denied["request_id"]))

        out["state_after_recovery"] = {
            "tickets": db.fetchall(
                "select ticket_id, user_id, tenant_id, service_id, priority, status from domain.tickets order by ticket_id"
            ),
            "write_keys": db.fetchall("select key, user_id, ticket_id from domain.write_keys"),
            "proposals": db.fetchall("select proposal_id, status, ticket_id from agent.proposals order by created_at"),
            "confirmations": db.fetchall("select idempotency_key, state, ticket_id from agent.confirmations"),
            "memory": db.fetchall("select user_id, key, value, version from agent.memory_facts where is_current"),
        }
        out["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    finally:
        server.stop()
        db.close()

    target = Path(cfg.paths.results_dir) / "evidence_demo.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("saved:", target)


if __name__ == "__main__":
    main()
