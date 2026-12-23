"""SQLite storage. One file, WAL mode, no server to run.

Tables
------
accounts      your connected AI accounts (secrets encrypted)
router_keys   the sy-... keys YOUR apps use to talk to Switchyard
requests      one row per routed request (tokens, cost, latency, which account)
oauth_states  short-lived PKCE state for sign-in flows
settings      key/value settings (routing strategy, aliases, admin password hash)
models        discovered model catalog per account
signins       Claude / ChatGPT sign-in profiles (no tokens: the official CLIs keep those)
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    provider        TEXT NOT NULL,
    label           TEXT NOT NULL,
    tags            TEXT NOT NULL DEFAULT '',
    auth_type       TEXT NOT NULL,
    secret          TEXT,
    meta            TEXT NOT NULL DEFAULT '{}',
    priority        INTEGER NOT NULL DEFAULT 10,
    weight          INTEGER NOT NULL DEFAULT 1,
    monthly_budget  REAL,
    enabled         INTEGER NOT NULL DEFAULT 1,
    cooldown_until  REAL NOT NULL DEFAULT 0,
    last_error      TEXT,
    latency_ewma    REAL,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS accounts_label ON accounts(label);

CREATE TABLE IF NOT EXISTS router_keys (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    key_hash        TEXT NOT NULL UNIQUE,
    key_hint        TEXT NOT NULL,
    allowed_tags    TEXT NOT NULL DEFAULT '',
    allowed_models  TEXT NOT NULL DEFAULT '',
    monthly_budget  REAL,
    rpm_limit       INTEGER,
    revoked         INTEGER NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    last_used_at    REAL
);

CREATE TABLE IF NOT EXISTS requests (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                REAL NOT NULL,
    router_key_id     INTEGER,
    account_id        INTEGER,
    account_label     TEXT,
    provider          TEXT,
    requested_model   TEXT,
    model             TEXT,
    route_reason      TEXT,
    endpoint          TEXT,
    stream            INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd          REAL NOT NULL DEFAULT 0,
    cost_exact        INTEGER NOT NULL DEFAULT 0,
    latency_ms        INTEGER,
    ttft_ms           INTEGER,
    status            INTEGER,
    attempts          INTEGER NOT NULL DEFAULT 1,
    error             TEXT,
    prompt_preview    TEXT
);
CREATE INDEX IF NOT EXISTS requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS requests_account ON requests(account_id, ts);
CREATE INDEX IF NOT EXISTS requests_key ON requests(router_key_id, ts);

CREATE TABLE IF NOT EXISTS oauth_states (
    state        TEXT PRIMARY KEY,
    provider     TEXT NOT NULL,
    verifier     TEXT NOT NULL,
    redirect_uri TEXT,
    payload      TEXT NOT NULL DEFAULT '{}',
    created_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS models (
    account_id  INTEGER NOT NULL,
    model       TEXT NOT NULL,
    context     INTEGER,
    fetched_at  REAL NOT NULL,
    PRIMARY KEY (account_id, model)
);

CREATE TABLE IF NOT EXISTS signins (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    cli            TEXT NOT NULL,
    label          TEXT NOT NULL,
    router_key_id  INTEGER NOT NULL,
    router_key     TEXT NOT NULL,
    usage          TEXT NOT NULL DEFAULT '{}',
    created_at     REAL NOT NULL,
    UNIQUE (cli, label)
);
"""


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ basics
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
            return dict(row) if row else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --------------------------------------------------------------- settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    # --------------------------------------------------------------- accounts
    def list_accounts(self, include_disabled: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM accounts"
        if not include_disabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY priority, id"
        rows = self.all(sql)
        for r in rows:
            r["meta"] = json.loads(r["meta"] or "{}")
            r["tags"] = [t for t in (r["tags"] or "").split(",") if t]
        return rows

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        r = self.one("SELECT * FROM accounts WHERE id=?", (account_id,))
        if r:
            r["meta"] = json.loads(r["meta"] or "{}")
            r["tags"] = [t for t in (r["tags"] or "").split(",") if t]
        return r

    def unique_label(self, label: str) -> str:
        base = label.strip() or "account"
        candidate, n = base, 2
        while self.one("SELECT 1 FROM accounts WHERE label=?", (candidate,)):
            candidate = f"{base}-{n}"
            n += 1
        return candidate

    def create_account(
        self,
        *,
        provider: str,
        label: str,
        auth_type: str,
        secret: str | None,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        priority: int = 10,
        weight: int = 1,
        monthly_budget: float | None = None,
    ) -> int:
        now = time.time()
        cur = self.execute(
            """INSERT INTO accounts(provider,label,tags,auth_type,secret,meta,priority,weight,
                                    monthly_budget,enabled,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,1,?,?)""",
            (
                provider,
                self.unique_label(label),
                ",".join(sorted({t.strip().lower() for t in (tags or []) if t.strip()})),
                auth_type,
                secret,
                json.dumps(meta or {}),
                priority,
                weight,
                monthly_budget,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)

    def update_account(self, account_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "tags" in fields and isinstance(fields["tags"], (list, tuple)):
            fields["tags"] = ",".join(sorted({t.strip().lower() for t in fields["tags"] if t.strip()}))
        if "meta" in fields and isinstance(fields["meta"], dict):
            fields["meta"] = json.dumps(fields["meta"])
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.execute(f"UPDATE accounts SET {cols} WHERE id=?", (*fields.values(), account_id))

    def delete_account(self, account_id: int) -> None:
        self.execute("DELETE FROM models WHERE account_id=?", (account_id,))
        self.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    # ----------------------------------------------------------------- models
    def replace_models(self, account_id: int, models: list[tuple[str, int | None]]) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute("DELETE FROM models WHERE account_id=?", (account_id,))
                self._conn.executemany(
                    "INSERT OR REPLACE INTO models(account_id,model,context,fetched_at) VALUES(?,?,?,?)",
                    [(account_id, m, c, now) for m, c in models],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def models_for(self, account_id: int) -> list[str]:
        return [r["model"] for r in self.all("SELECT model FROM models WHERE account_id=? ORDER BY model", (account_id,))]

    # ------------------------------------------------------------------ usage
    def log_request(self, **row: Any) -> int:
        row.setdefault("ts", time.time())
        cols = ",".join(row)
        qs = ",".join("?" for _ in row)
        cur = self.execute(f"INSERT INTO requests({cols}) VALUES({qs})", row.values())
        return int(cur.lastrowid)

    def spend_since(self, since: float, *, account_id: int | None = None, router_key_id: int | None = None) -> float:
        sql = "SELECT COALESCE(SUM(cost_usd),0) AS s FROM requests WHERE ts>=?"
        params: list[Any] = [since]
        if account_id is not None:
            sql += " AND account_id=?"
            params.append(account_id)
        if router_key_id is not None:
            sql += " AND router_key_id=?"
            params.append(router_key_id)
        row = self.one(sql, params)
        return float(row["s"] if row else 0.0)

    def requests_since(self, since: float, *, router_key_id: int) -> int:
        row = self.one("SELECT COUNT(*) AS n FROM requests WHERE ts>=? AND router_key_id=?", (since, router_key_id))
        return int(row["n"] if row else 0)
