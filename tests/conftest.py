"""fixtures for contract tests, real postgres and domain service, fake model"""
import json
import os
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from nimbus.agent.fake import FakeChat, FakeEmbedder
from nimbus.api.agent import create_agent_app
from nimbus.config import load_config, parse_tokens
from nimbus.evaluate import AgentClient
from nimbus.seed import import_state, index_corpus, reset_agent
from nimbus.storage.db import Db


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, app):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        for _ in range(100):
            try:
                if httpx.get(f"{self.base}/health", timeout=2).status_code == 200:
                    return self
            except Exception:
                pass
            time.sleep(0.2)
        raise RuntimeError("agent did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=15)


@pytest.fixture(scope="session")
def cfg():
    config = load_config("baseline")
    # hashed test vectors give low cosine values, the thresholds only matter for a real embedder
    config.retrieval.min_score = -1.0
    config.retrieval.memory_min_score = -1.0
    return config


@pytest.fixture(scope="session")
def db(cfg):
    database = Db(cfg.services.db_url, int(cfg.model.embedding.dim))
    database.apply_schema()
    database.open()
    yield database
    database.close()


@pytest.fixture(scope="session")
def state(cfg):
    return json.loads(Path(cfg.data.state_file).read_text(encoding="utf-8"))


@pytest.fixture(scope="session", autouse=True)
def corpus(cfg, db):
    # the index of the contract database is built once with the fake embedder
    return index_corpus(db, cfg, embedder=FakeEmbedder(int(cfg.model.embedding.dim)))


@pytest.fixture()
def clean(db, state):
    reset_agent(db)
    import_state(db, state, wipe=True)
    db.execute("update domain.faults set armed = false")
    return db


@pytest.fixture()
def make_agent(cfg, clean):
    servers = []

    def factory(chat=None, embedder=None):
        emb = embedder or FakeEmbedder(int(cfg.model.embedding.dim))
        database = Db(cfg.services.db_url, int(cfg.model.embedding.dim))
        app = create_agent_app(cfg, chat=chat or FakeChat(), embedder=emb, db=database)
        server = Server(app).start()
        servers.append(server)
        return server

    yield factory
    for server in servers:
        server.stop()


@pytest.fixture()
def client_factory(cfg):
    def factory(server):
        return AgentClient(server.base, parse_tokens(cfg.auth.tokens), os.environ.get("ADMIN_TOKEN", ""))

    return factory


@pytest.fixture()
def agent(make_agent, client_factory):
    return client_factory(make_agent())


@pytest.fixture()
def ctx():
    from nimbus.agent.context import Ctx

    return {
        "alice": Ctx("alice", "aurora", "user"),
        "anton": Ctx("anton", "aurora", "user"),
        "olga": Ctx("olga", "aurora", "operator"),
        "boris": Ctx("boris", "borealis", "user"),
    }
