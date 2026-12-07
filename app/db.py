"""Tiny database layer: Postgres in the cloud (DATABASE_URL), SQLite locally.

All SQL in the app is written with `?` placeholders and runs unchanged on both.
"""
import os
import sqlite3
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id {pk},
    kind TEXT NOT NULL,              -- 'live' or 'bedside'
    note TEXT,
    started_at BIGINT NOT NULL,      -- epoch ms
    ended_at BIGINT,
    processed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS readings (
    session_id INTEGER NOT NULL,
    ts BIGINT NOT NULL,              -- epoch ms
    hr INTEGER,
    rr TEXT,                         -- JSON list of RR intervals in ms
    PRIMARY KEY (session_id, ts)
);
CREATE INDEX IF NOT EXISTS readings_ts ON readings (ts);
CREATE TABLE IF NOT EXISTS sleep_sessions (
    id {pk},
    session_id INTEGER,
    day TEXT NOT NULL,               -- local date of wake-up, YYYY-MM-DD
    onset BIGINT, wake BIGINT,
    in_bed_min REAL, sleep_min REAL, awake_min REAL,
    light_min REAL, deep_min REAL, rem_min REAL, gap_min REAL,
    resting_hr REAL, hrv REAL,
    timeline TEXT,                   -- JSON per-minute HR / HRV / stage
    is_sample INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS sleep_day ON sleep_sessions (day);
CREATE TABLE IF NOT EXISTS daily_metrics (
    day TEXT PRIMARY KEY,
    sleep_id INTEGER,
    resting_hr REAL, hrv REAL,
    sleep_min REAL, sleep_need_min REAL,
    recovery INTEGER, zone TEXT,
    detail TEXT,                     -- JSON breakdown of the recovery score
    is_sample INTEGER DEFAULT 0,
    updated_at BIGINT
);
CREATE TABLE IF NOT EXISTS history_raw (
    id {pk},
    received_at BIGINT NOT NULL,
    frame TEXT NOT NULL              -- hex, kept so history can be re-decoded later
)
"""


class DB:
    def __init__(self, url=None, path=None):
        self.url = url if url is not None else os.environ.get("DATABASE_URL", "")
        self.lock = threading.RLock()
        if self.url:
            self.kind = "pg"
            self._connect_pg()
        else:
            self.kind = "sqlite"
            path = path or os.environ.get("SQLITE_PATH") or os.path.join(ROOT, "data", "pulselite.db")
            if path != ":memory:":
                os.makedirs(os.path.dirname(path), exist_ok=True)
            self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
        pk = "SERIAL PRIMARY KEY" if self.kind == "pg" else "INTEGER PRIMARY KEY AUTOINCREMENT"
        for stmt in SCHEMA.format(pk=pk).split(";"):
            if stmt.strip():
                self._run(stmt)

    # -- connection handling -------------------------------------------------
    def _connect_pg(self):
        import psycopg
        from psycopg.rows import dict_row

        self.conn = psycopg.connect(self.url, autocommit=True, row_factory=dict_row)

    def _sql(self, sql):
        return sql.replace("?", "%s") if self.kind == "pg" else sql

    def _run(self, sql, params=(), fetch=None):
        with self.lock:
            for attempt in (0, 1):
                try:
                    cur = self.conn.execute(self._sql(sql), params)
                    if fetch == "all":
                        return [dict(r) for r in cur.fetchall()]
                    if fetch == "one":
                        r = cur.fetchone()
                        return dict(r) if r else None
                    return cur
                except Exception as e:  # reconnect once if Neon dropped an idle connection
                    if self.kind == "pg" and attempt == 0 and _is_conn_error(e):
                        self._connect_pg()
                        continue
                    raise

    # -- public API ----------------------------------------------------------
    def execute(self, sql, params=()):
        self._run(sql, params)

    def all(self, sql, params=()):
        return self._run(sql, params, fetch="all")

    def one(self, sql, params=()):
        return self._run(sql, params, fetch="one")

    def insert(self, sql, params=()):
        """Run an INSERT ... RETURNING id and return the id."""
        row = self._run(sql + " RETURNING id", params, fetch="one")
        return row["id"]

    def many(self, sql, seq):
        seq = list(seq)
        if not seq:
            return
        with self.lock:
            if self.kind == "pg":
                try:
                    with self.conn.cursor() as cur:
                        cur.executemany(self._sql(sql), seq)
                except Exception as e:
                    if not _is_conn_error(e):
                        raise
                    self._connect_pg()
                    with self.conn.cursor() as cur:
                        cur.executemany(self._sql(sql), seq)
            else:
                self.conn.execute("BEGIN")
                try:
                    self.conn.executemany(sql, seq)
                    self.conn.execute("COMMIT")
                except Exception:
                    self.conn.execute("ROLLBACK")
                    raise


def _is_conn_error(e):
    try:
        import psycopg

        return isinstance(e, (psycopg.OperationalError, psycopg.InterfaceError))
    except ImportError:
        return False
