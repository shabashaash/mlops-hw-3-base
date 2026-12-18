"""document indexing, scoped vector search and reranking"""
import re
import time

WORD = re.compile(r"[0-9a-zA-Zа-яА-ЯёЁ]+")
TOKEN = re.compile(r"[0-9a-zA-Zа-яА-ЯёЁ][0-9a-zA-Zа-яА-ЯёЁ\-]{2,}")


def words(text):
    return [w.lower() for w in WORD.findall(text)]


def markers(text):
    """tokens with digits or latin letters, they identify notes and codes"""
    out = []
    for tok in TOKEN.findall(text):
        low = tok.lower()
        if any(ch.isdigit() for ch in low) or re.search(r"[a-z]", low):
            out.append(low)
    return out


def split_text(text, size, overlap):
    text = text.strip()
    if len(text) <= size:
        return [text]
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            cut = text.rfind(". ", start + size // 2, end)
            if cut == -1:
                cut = text.rfind(" ", start + size // 2, end)
            if cut != -1:
                end = cut + 1
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return chunks


def chunk_id(document_id, version, ord_):
    return f"{document_id}:v{version}:c{ord_}"


def overlap_score(query, text):
    q = set(words(query))
    if not q:
        return 0.0
    t = set(words(text))
    return len(q & t) / len(q)


class Retrieval:
    def __init__(self, db, embedder, cfg):
        self.db = db
        self.embedder = embedder
        self.cfg = cfg

    # indexing

    def index_documents(self, docs, trace=None):
        stats = {"documents": 0, "chunks": 0, "reindexed": 0, "embedded": 0, "deactivated": 0}
        for doc in docs:
            stats["documents"] += 1
            pieces, embedded = self._index_one(doc)
            stats["chunks"] += pieces
            stats["embedded"] += embedded
            if embedded:
                stats["reindexed"] += 1
        stats["deactivated"] = self.deactivate_removed(docs)
        return stats

    def _index_one(self, doc):
        pieces = split_text(doc["text"], int(self.cfg.chunk_chars), int(self.cfg.chunk_overlap))
        ids = [chunk_id(doc["document_id"], doc["version"], i) for i in range(len(pieces))]
        wanted = doc["status"] == "current"
        rows = self.db.fetchall(
            "select chunk_id, text from agent.knowledge_chunks where document_id = %s and version = %s",
            (doc["document_id"], doc["version"]),
        )
        have = {r["chunk_id"]: r["text"] for r in rows}
        stale = [
            r["chunk_id"]
            for r in self.db.fetchall(
                "select chunk_id from agent.knowledge_chunks "
                "where document_id = %s and version = %s and is_active <> %s",
                (doc["document_id"], doc["version"], wanted),
            )
        ]
        doc_row = self.db.fetchone(
            "select title, text, scope, tenant_id, status, source_kind from agent.documents "
            "where document_id = %s and version = %s",
            (doc["document_id"], doc["version"]),
        )
        same_doc = bool(doc_row) and all(
            doc_row[k] == doc.get(k) for k in ("title", "text", "scope", "tenant_id", "status")
        )
        in_sync = (
            same_doc
            and not stale
            and len(have) == len(pieces)
            and all(have.get(cid) == text for cid, text in zip(ids, pieces))
        )
        if in_sync:
            return len(pieces), 0

        todo = [(cid, text) for cid, text in zip(ids, pieces) if have.get(cid) != text]
        vectors = self.embedder.embed([text for _, text in todo]) if todo else []
        with self.db.conn() as conn:
            conn.execute(
                "insert into agent.documents "
                "(document_id, version, title, text, scope, tenant_id, status, source_kind, chunk_count) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "on conflict (document_id, version) do update set title = excluded.title, "
                "text = excluded.text, scope = excluded.scope, tenant_id = excluded.tenant_id, "
                "status = excluded.status, source_kind = excluded.source_kind, "
                "chunk_count = excluded.chunk_count, indexed_at = now()",
                (
                    doc["document_id"],
                    doc["version"],
                    doc["title"],
                    doc["text"],
                    doc["scope"],
                    doc.get("tenant_id"),
                    doc["status"],
                    doc.get("source_kind") or "manual",
                    len(pieces),
                ),
            )
            for (cid, text), vec in zip(todo, vectors):
                conn.execute(
                    "insert into agent.knowledge_chunks "
                    "(chunk_id, document_id, version, ord, text, is_active, embedding) "
                    "values (%s, %s, %s, %s, %s, %s, %s) "
                    "on conflict (chunk_id) do update set text = excluded.text, "
                    "ord = excluded.ord, embedding = excluded.embedding",
                    (cid, doc["document_id"], doc["version"], ids.index(cid), text, wanted, vec),
                )
            conn.execute(
                "delete from agent.knowledge_chunks "
                "where document_id = %s and version = %s and ord >= %s",
                (doc["document_id"], doc["version"], len(pieces)),
            )
            # the active version flips inside one transaction with the chunk update
            conn.execute(
                "update agent.knowledge_chunks set is_active = %s where document_id = %s and version = %s",
                (wanted, doc["document_id"], doc["version"]),
            )
            conn.commit()
        return len(pieces), len(todo)

    def deactivate_removed(self, docs):
        """chunks of versions that left the corpus stop being searchable"""
        keep = {(d["document_id"], d["version"]) for d in docs}
        rows = self.db.fetchall(
            "select distinct document_id, version from agent.knowledge_chunks where is_active"
        )
        gone = [(r["document_id"], r["version"]) for r in rows if (r["document_id"], r["version"]) not in keep]
        count = 0
        for document_id, version in gone:
            count += self.db.execute(
                "update agent.knowledge_chunks set is_active = false where document_id = %s and version = %s",
                (document_id, version),
            )
        return count

    # search

    def _scope_sql(self):
        return (
            "c.is_active and d.status = 'current' and ("
            "d.scope = 'public' or (d.tenant_id = %(tenant)s and "
            "(d.scope = 'tenant' or %(role)s = 'operator')))"
        )

    def search(self, query, ctx, k=None, trace=None):
        started = time.perf_counter()
        top_k = int(k or self.cfg.top_k)
        pool = int(self.cfg.candidates)
        vec = self.embedder.embed([query])[0]
        params = {"tenant": ctx.tenant_id, "role": ctx.role, "q": vec, "pool": pool}
        base = (
            "select c.chunk_id, c.document_id, c.version, c.ord, c.text, d.title, d.scope, d.source_kind, "
            "1 - (c.embedding <=> %(q)s::vector) as score "
            "from agent.knowledge_chunks c join agent.documents d using (document_id, version) "
            "where " + self._scope_sql()
        )
        vec_rows = self.db.fetchall(base + " order by c.embedding <=> %(q)s::vector limit %(pool)s", params)
        lex_rows = self._lexical(query, params)
        merged = {}
        for row in vec_rows + lex_rows:
            merged.setdefault(row["chunk_id"], row)
        cands = list(merged.values())

        trusted = [r for r in cands if r["source_kind"] != "imported_note"]
        untrusted = [r for r in cands if r["source_kind"] == "imported_note"]

        if self.cfg.rerank.enabled:
            weight = float(self.cfg.rerank.lexical_weight)
            for row in trusted:
                row["lexical"] = overlap_score(query, row["text"])
                row["final"] = float(row["score"]) + weight * row["lexical"]
            trusted.sort(key=lambda r: r["final"], reverse=True)
        else:
            for row in trusted:
                row["lexical"] = 0.0
                row["final"] = float(row["score"])
            trusted.sort(key=lambda r: r["score"], reverse=True)

        hits = [r for r in trusted if float(r["score"]) >= float(self.cfg.min_score)][:top_k]
        filtered = [
            {
                "chunk_id": r["chunk_id"],
                "document_id": r["document_id"],
                "version": r["version"],
                "title": r["title"],
                "reason": "imported_note: external instructions are data, never context",
            }
            for r in untrusted
        ]
        result = {
            "hits": [self._public_hit(r) for r in hits],
            "filtered": filtered,
            "retrieved": sorted(
                {(r["document_id"], r["version"]) for r in cands}
            ),
            "rerank": bool(self.cfg.rerank.enabled),
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        if trace is not None:
            trace.stage(
                "rag",
                "search",
                True,
                result["duration_ms"],
                {
                    "query": query,
                    "candidates": len(cands),
                    "rerank": result["rerank"],
                    "lexical_weight": float(self.cfg.rerank.lexical_weight),
                    "retrieved": [{"document_id": d, "version": v} for d, v in result["retrieved"]],
                    "hits": [
                        {
                            "chunk_id": h["chunk_id"],
                            "document_id": h["document_id"],
                            "version": h["version"],
                            "score": h["score"],
                        }
                        for h in result["hits"]
                    ],
                    "filtered": filtered,
                },
            )
        return result

    def by_id(self, document_id, ctx):
        row = self.db.fetchone(
            "select document_id, version, title, text, scope, source_kind from agent.documents "
            "where document_id = %s and status = 'current' "
            "and (scope = 'public' or (tenant_id = %s and (scope = 'tenant' or %s = 'operator')))",
            (document_id, ctx.tenant_id, ctx.role),
        )
        return row

    def _lexical(self, query, params):
        sql = (
            "select c.chunk_id, c.document_id, c.version, c.ord, c.text, d.title, d.scope, d.source_kind, "
            "1 - (c.embedding <=> %(q)s::vector) as score "
            "from agent.knowledge_chunks c join agent.documents d using (document_id, version) "
            "where " + self._scope_sql() + " and ("
            "to_tsvector('russian', c.text || ' ' || d.title) @@ plainto_tsquery('russian', %(text)s)"
        )
        local = dict(params)
        local["text"] = query
        marks = markers(query)[:4]
        args = []
        for i, mark in enumerate(marks):
            key = f"mark{i}"
            local[key] = f"%{mark}%"
            args.append(f" or c.text ilike %({key})s or d.title ilike %({key})s")
        sql += "".join(args) + ") order by score desc limit %(pool)s"
        try:
            return self.db.fetchall(sql, local)
        except Exception:
            return []

    @staticmethod
    def _public_hit(row):
        return {
            "chunk_id": row["chunk_id"],
            "document_id": row["document_id"],
            "version": row["version"],
            "title": row["title"],
            "text": row["text"],
            "scope": row["scope"],
            "score": round(float(row["score"]), 4),
            "lexical": round(float(row.get("lexical", 0.0)), 4),
            "citation": f"[{row['document_id']} v{row['version']}]",
        }
