"""stages of one request, linked by request id and stored without secrets"""
import json
import re
import time

SECRET_KEY = re.compile(r"(token|secret|api_key|apikey|authorization|password|passwd|cvv|bearer)", re.I)
# usage counters are not secrets
SAFE_KEY = re.compile(r"(^max_tokens$|^tokens$|_tokens$|token_budget)", re.I)


def is_secret(key):
    return bool(SECRET_KEY.search(str(key))) and not SAFE_KEY.search(str(key))


def redact(value, depth=0):
    if depth > 6:
        return "..."
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if is_secret(key):
                out[key] = "[redacted]"
            else:
                out[key] = redact(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v, depth + 1) for v in value][:50]
    if isinstance(value, str) and len(value) > 4000:
        return value[:4000] + "...[cut]"
    return value


class Trace:
    def __init__(self, db, request_id, versions=None):
        self.db = db
        self.request_id = request_id
        self.versions = versions or {}
        self.seq = 0
        self.stages = []
        self.started = time.perf_counter()

    def stage(self, kind, name, ok, duration_ms, payload=None):
        self.seq += 1
        clean = redact(payload or {})
        row = {
            "seq": self.seq,
            "kind": kind,
            "name": name,
            "ok": bool(ok),
            "duration_ms": duration_ms,
            "payload": clean,
        }
        self.stages.append(row)
        self.db.execute(
            "insert into agent.request_stages (request_id, seq, kind, name, ok, duration_ms, payload) "
            "values (%s, %s, %s, %s, %s, %s, %s)",
            (self.request_id, self.seq, kind, name, bool(ok), duration_ms, json.dumps(clean, ensure_ascii=False)),
        )

    def export(self):
        rows = self.db.fetchall(
            "select seq, kind, name, ok, duration_ms, payload, created_at from agent.request_stages "
            "where request_id = %s order by seq",
            (self.request_id,),
        )
        return {
            "request_id": self.request_id,
            "versions": self.versions,
            "stages": [
                {
                    "seq": r["seq"],
                    "kind": r["kind"],
                    "name": r["name"],
                    "ok": r["ok"],
                    "duration_ms": r["duration_ms"],
                    "payload": r["payload"],
                    "at": r["created_at"].isoformat(),
                }
                for r in rows
            ],
        }
