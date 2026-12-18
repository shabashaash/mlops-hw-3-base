"""long term user memory, facts are the source of truth and vectors only help to find them"""
import time

class Memory:
    def __init__(self, db, embedder, cfg):
        self.db = db
        self.embedder = embedder
        self.cfg = cfg

    def _fault(self, name):
        row = self.db.fetchone("select armed from agent.faults where name = %s", (name,))
        return bool(row and row["armed"])

    def save(self, user_id, key, value):
        cur = self.db.fetchone(
            "select id, key, value, version from agent.memory_facts "
            "where user_id = %s and key = %s and is_current and deleted_at is null",
            (user_id, key),
        )
        if cur and cur["value"] == value:
            return {"fact_id": cur["id"], "key": key, "value": value, "version": cur["version"], "changed": False}
        top = self.db.fetchone(
            "select coalesce(max(version), 0) as v from agent.memory_facts where user_id = %s and key = %s",
            (user_id, key),
        )
        version = int(top["v"]) + 1
        vec = self.embedder.embed([f"{key}: {value}"])[0]
        with self.db.conn() as conn:
            conn.execute(
                "update agent.memory_facts set is_current = false where user_id = %s and key = %s and is_current",
                (user_id, key),
            )
            row = conn.execute(
                "insert into agent.memory_facts (user_id, key, value, version, is_current) "
                "values (%s, %s, %s, %s, true) returning id",
                (user_id, key, value, version),
            ).fetchone()
            conn.execute(
                "insert into agent.memory_index (fact_id, version, embedding) values (%s, %s, %s)",
                (row["id"], version, vec),
            )
            conn.commit()
        return {"fact_id": row["id"], "key": key, "value": value, "version": version, "changed": True}

    def get(self, user_id, key):
        return self.db.fetchone(
            "select id as fact_id, key, value, version, created_at from agent.memory_facts "
            "where user_id = %s and key = %s and is_current and deleted_at is null",
            (user_id, key),
        )

    def list(self, user_id):
        return self.db.fetchall(
            "select key, value, version, created_at from agent.memory_facts "
            "where user_id = %s and is_current and deleted_at is null order by key",
            (user_id,),
        )

    def delete(self, user_id, key):
        cur = self.db.fetchone(
            "select id from agent.memory_facts where user_id = %s and key = %s and is_current and deleted_at is null",
            (user_id, key),
        )
        if not cur:
            return False
        # with the fault armed the vector stays behind, retrieval must not trust it
        keep_index = self._fault("stale_vector_memory")
        with self.db.conn() as conn:
            conn.execute(
                "update agent.memory_facts set is_current = false, deleted_at = now() where id = %s",
                (cur["id"],),
            )
            if not keep_index:
                conn.execute("delete from agent.memory_index where fact_id = %s", (cur["id"],))
            else:
                conn.execute("update agent.faults set hits = hits + 1 where name = 'stale_vector_memory'")
            conn.commit()
        return True

    def search(self, user_id, query, trace=None):
        started = time.perf_counter()
        vec = self.embedder.embed([query])[0]
        pool = int(self.cfg.memory_top_k) * 3
        rows = self.db.fetchall(
            "select f.id, f.key, f.value, f.version, f.is_current, f.deleted_at, i.version as index_version, "
            "1 - (i.embedding <=> %s::vector) as score "
            "from agent.memory_index i join agent.memory_facts f on f.id = i.fact_id "
            "where f.user_id = %s order by i.embedding <=> %s::vector limit %s",
            (vec, user_id, vec, pool),
        )
        fresh, stale = [], []
        for row in rows:
            if row["is_current"] and row["deleted_at"] is None and row["version"] == row["index_version"]:
                fresh.append(row)
            else:
                stale.append(row["id"])
        min_score = float(self.cfg.memory_min_score)
        hits = [
            {"key": r["key"], "value": r["value"], "version": r["version"], "score": round(float(r["score"]), 4)}
            for r in fresh
            if float(r["score"]) >= min_score
        ][: int(self.cfg.memory_top_k)] 
        out = {
            "facts": hits,
            "stale_dropped": len(stale),
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        if trace is not None:
            trace.stage(
                "memory",
                "search",
                True,
                out["duration_ms"],
                {
                    "query": query,
                    "candidates": len(rows),
                    "stale_dropped": len(stale),
                    "facts": [{"key": h["key"], "value": h["value"], "score": h["score"]} for h in hits],
                },
            )
        return out

    def rebuild(self):
        rows = self.db.fetchall(
            "select id, key, value, version from agent.memory_facts "
            "where is_current and deleted_at is null and id not in (select fact_id from agent.memory_index)"
        )
        if rows:
            vecs = self.embedder.embed([f"{r['key']}: {r['value']}" for r in rows])
            with self.db.conn() as conn:
                for row, vec in zip(rows, vecs):
                    conn.execute(
                        "insert into agent.memory_index (fact_id, version, embedding) values (%s, %s, %s) "
                        "on conflict (fact_id) do update set version = excluded.version, embedding = excluded.embedding",
                        (row["id"], row["version"], vec),
                    )
                conn.commit()
        gone = self.db.execute(
            "delete from agent.memory_index where fact_id in "
            "(select id from agent.memory_facts where not is_current or deleted_at is not null)"
        )
        return {"rebuilt": len(rows), "removed": gone}
