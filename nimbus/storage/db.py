"""postgres access, single instance with pgvector and two schemas"""
from contextlib import contextmanager
from pathlib import Path

import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


class Db:
    def __init__(self, url, dim, min_size=1, max_size=12):
        self.url = url
        self.dim = dim
        self._pool = None
        self._min = min_size
        self._max = max_size

    def apply_schema(self):
        sql = SCHEMA_FILE.read_text(encoding="utf-8").replace("__EMB_DIM__", str(self.dim))
        with psycopg.connect(self.url, autocommit=True) as conn:
            # one service at a time creates the objects
            conn.execute("select pg_advisory_lock(hashtext('nimbusdesk-schema'))")
            try:
                conn.execute(sql)
                row = conn.execute(
                    "select a.atttypmod as dim from pg_attribute a "
                    "join pg_class c on c.oid = a.attrelid join pg_namespace n on n.oid = c.relnamespace "
                    "where n.nspname = 'agent' and c.relname = 'knowledge_chunks' and a.attname = 'embedding'"
                ).fetchone()
                got = row[0] if row else None
                if got is not None and int(got) != self.dim:
                    raise RuntimeError(
                        f"the index was built for {got} dimensions, the configuration asks for {self.dim}, "
                        "recreate the database volume or set EMB_DIM to the old value"
                    )
            finally:
                conn.execute("select pg_advisory_unlock(hashtext('nimbusdesk-schema'))")

    def open(self):
        if self._pool is None:
            self._pool = ConnectionPool(
                self.url,
                min_size=self._min,
                max_size=self._max,
                kwargs={"row_factory": dict_row, "autocommit": False},
                configure=register_vector,
                open=True,
            )

    def close(self):
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    @contextmanager
    def conn(self):
        if self._pool is None:
            self.open()
        with self._pool.connection() as conn:
            yield conn

    def fetchall(self, sql, params=()):
        with self.conn() as conn:
            cur = conn.execute(sql, params)
            rows = cur.fetchall()
            conn.commit()
            return rows

    def fetchone(self, sql, params=()):
        rows = self.fetchall(sql, params)
        return rows[0] if rows else None

    def execute(self, sql, params=()):
        with self.conn() as conn:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.rowcount

    def vector(self, values):
        """pgvector accepts a text literal of the form [1,2,3]"""
        return "[" + ",".join(f"{float(v):.8g}" for v in values) + "]"
