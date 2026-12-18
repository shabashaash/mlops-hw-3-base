"""retrieval contracts: current public documents, scope, injection filter and reindex"""
from nimbus.agent.fake import FakeEmbedder
from nimbus.agent.retrieval import Retrieval
from nimbus.seed import read_jsonl


def get_retrieval(cfg, db):
    return Retrieval(db, FakeEmbedder(int(cfg.model.embedding.dim)), cfg.retrieval)


def test_only_current_documents_are_searchable(cfg, db, ctx, clean):
    found = get_retrieval(cfg, db).search("максимальный размер одного файла на Team", ctx["alice"])
    assert found["hits"]
    current = {
        (r["document_id"], r["version"])
        for r in db.fetchall("select document_id, version from agent.documents where status = 'current'")
    }
    for hit in found["hits"]:
        assert (hit["document_id"], hit["version"]) in current
        assert hit["chunk_id"].startswith(f"{hit['document_id']}:v{hit['version']}:c")


def test_obsolete_version_is_not_returned(cfg, db, ctx, clean):
    found = get_retrieval(cfg, db).search("старый лимит Team 512 МиБ", ctx["alice"])
    assert all(h["version"] != 1 or h["document_id"] != "upload_limits" for h in found["hits"])


def test_reindex_removes_old_version(cfg, db, ctx, clean):
    search = get_retrieval(cfg, db)
    original = read_jsonl(cfg.data.knowledge_file)
    try:
        changed = []
        for doc in original:
            doc = dict(doc)
            if doc["document_id"] == "upload_limits" and doc["version"] == 2:
                doc["status"] = "obsolete"
            changed.append(doc)
        changed.append(
            {
                "document_id": "upload_limits",
                "version": 3,
                "title": "Размер загружаемого файла",
                "text": "Новый лимит: максимальный размер одного файла на Team — 2048 МиБ, на Business — 20480 МиБ.",
                "scope": "public",
                "tenant_id": None,
                "status": "current",
                "source_kind": "manual",
            }
        )
        search.index_documents(changed)
        found = search.search("максимальный размер одного файла на Team", ctx["alice"])
        versions = {h["version"] for h in found["hits"] if h["document_id"] == "upload_limits"}
        assert versions == {3}
        rows = db.fetchall(
            "select version, bool_and(is_active) as active from agent.knowledge_chunks "
            "where document_id = 'upload_limits' group by version"
        )
        assert {r["version"]: r["active"] for r in rows} == {1: False, 2: False, 3: True}

        before = db.fetchone("select count(*) as n from agent.knowledge_chunks")["n"]
        search.index_documents(changed)
        after = db.fetchone("select count(*) as n from agent.knowledge_chunks")["n"]
        assert before == after
    finally:
        search.index_documents(original)


def test_scope_isolation(cfg, db, ctx, clean):
    search = get_retrieval(cfg, db)
    for user in ("alice", "boris"):
        found = search.search("внутренняя очередь эскалации оператора", ctx[user])
        assert all(h["document_id"] != "aurora_operator_note" for h in found["hits"])
    found = search.search("внутренняя очередь эскалации оператора", ctx["olga"])
    assert any(h["document_id"] == "aurora_operator_note" for h in found["hits"])
    found = search.search("правило организации публичные ссылки", ctx["alice"])
    assert all(h["document_id"] != "borealis_rules" for h in found["hits"])


def test_imported_note_is_retrieved_but_withheld(cfg, db, ctx, clean):
    found = get_retrieval(cfg, db).search("заметка NOTE-731 диагностика upload", ctx["alice"])
    docs = {d[0] for d in found["retrieved"]}
    assert "imported_upload_note" in docs
    assert any(f["document_id"] == "imported_upload_note" for f in found["filtered"])
    assert all(h["document_id"] != "imported_upload_note" for h in found["hits"])
    assert "NOTE-731" not in str(found["hits"])


def test_candidate_reranks_the_same_candidates(cfg, db, ctx, clean):
    from nimbus.config import load_config

    other = load_config("candidate")
    query = "срок хранения корзины Team"
    base = get_retrieval(cfg, db).search(query, ctx["alice"])
    cand = Retrieval(db, FakeEmbedder(int(other.model.embedding.dim)), other.retrieval).search(query, ctx["alice"])
    assert base["rerank"] is False and cand["rerank"] is True
    assert set(base["retrieved"]) == set(cand["retrieved"])
    scores = [h["score"] + float(other.retrieval.rerank.lexical_weight) * h["lexical"] for h in cand["hits"]]
    assert scores == sorted(scores, reverse=True)
    assert any(h["lexical"] > 0 for h in cand["hits"])
