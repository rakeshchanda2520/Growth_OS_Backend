"""SQLite storage. Tenant isolation lives here: every function touching tenant data takes
tenant_id as a required argument and filters on it, so no route or agent can forget it."""
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

DATA_DIR = Path(os.getenv("GROWTH_DATA", Path(__file__).resolve().parent.parent / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

# ponytail: one SQLite file + one global lock. Ceiling is write concurrency; move to Postgres with
# row-level security on tenant_id when you outgrow it (the tenant_id-first API below stays the same).
_conn = sqlite3.connect(DATA_DIR / "growth.db", check_same_thread=False)
_conn.row_factory = sqlite3.Row
_lock = threading.Lock()

_conn.executescript("""
CREATE TABLE IF NOT EXISTS tenants (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, key_hash TEXT UNIQUE NOT NULL,
  services TEXT, channels TEXT, cadence TEXT, timezone TEXT, settings TEXT, policy TEXT,
  profile TEXT DEFAULT '{}', created REAL);
CREATE TABLE IF NOT EXISTS briefs (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id), version INTEGER,
  brief TEXT, confirmed INTEGER DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id), status TEXT, services TEXT,
  summary TEXT DEFAULT '', result TEXT DEFAULT '{}', error TEXT DEFAULT '', created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id), run_id TEXT, service TEXT,
  kind TEXT, channel TEXT, theme TEXT, body TEXT, status TEXT, score REAL, scores TEXT DEFAULT '{}',
  violations TEXT DEFAULT '[]', degraded INTEGER DEFAULT 0, lead_id TEXT, scheduled_at REAL,
  external_id TEXT, created REAL);
CREATE TABLE IF NOT EXISTS leads (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id), name TEXT, title TEXT,
  company TEXT, industry TEXT, channel TEXT, handle TEXT, notes TEXT, score INTEGER, tier TEXT,
  reason TEXT, stage TEXT DEFAULT 'new', created REAL);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id), item_id TEXT, kind TEXT,
  detail TEXT DEFAULT '{}', created REAL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS ix_briefs_t ON briefs(tenant_id);
CREATE INDEX IF NOT EXISTS ix_runs_t ON runs(tenant_id);
CREATE INDEX IF NOT EXISTS ix_items_t ON items(tenant_id, status);
CREATE INDEX IF NOT EXISTS ix_leads_t ON leads(tenant_id);
CREATE INDEX IF NOT EXISTS ix_events_t ON events(tenant_id);
""")

TABLES = {"briefs", "runs", "items", "leads", "events"}
JSON_COLS = {"services", "channels", "cadence", "settings", "policy", "profile", "brief", "result",
             "scores", "violations", "detail"}


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _enc(v):
    return json.dumps(v) if isinstance(v, (dict, list)) else v


def _row(r) -> dict:
    d = dict(r)
    d.pop("key_hash", None)
    for k in JSON_COLS & d.keys():
        d[k] = json.loads(d[k]) if d[k] else None
    return d


def _exec(sql: str, args=()):
    with _lock:
        _conn.execute(sql, args)
        _conn.commit()


def _q(sql: str, args=()) -> list[dict]:
    with _lock:
        return [_row(r) for r in _conn.execute(sql, args).fetchall()]


def _one(sql: str, args=()) -> dict | None:
    rows = _q(sql, args)
    return rows[0] if rows else None


# ---- agency-wide settings (AI model, onboarding progress) ------------------------------------
# ponytail: the OpenRouter key sits in this table in plain text (never returned by the API). Move it to a
# secrets manager / encrypt at rest with a KMS key before this leaves a single trusted server.
def get_setting(key: str, default=None):
    with _lock:
        row = _conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_setting(key: str, value):
    _exec("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
          (key, json.dumps(value)))


# ---- tenants ---------------------------------------------------------------------------------
def create_tenant(name: str, key: str | None = None, **fields) -> tuple[dict, str]:
    """Returns (tenant, api_key). The key is shown once; only its hash is stored."""
    key = key or "gos_" + secrets.token_urlsafe(24)
    row = {"id": uuid.uuid4().hex, "name": name, "key_hash": _hash(key), "created": time.time(), **fields}
    _exec(f"INSERT INTO tenants ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
          tuple(map(_enc, row.values())))
    return get_tenant(row["id"]), key


def reset_key(tid: str) -> str:
    """Issue a new founder key; the old one stops working immediately (only the hash is stored)."""
    key = "gos_" + secrets.token_urlsafe(24)
    _exec("UPDATE tenants SET key_hash=? WHERE id=?", (_hash(key), tid))
    return key


def tenant_by_key(key: str) -> dict | None:
    return _one("SELECT * FROM tenants WHERE key_hash=?", (_hash(key),))


def get_tenant(tid: str) -> dict | None:
    return _one("SELECT * FROM tenants WHERE id=?", (tid,))


def list_tenants() -> list[dict]:
    return _q("SELECT * FROM tenants ORDER BY created")


def update_tenant(tid: str, **fields):
    _exec(f"UPDATE tenants SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
          (*map(_enc, fields.values()), tid))


# ---- tenant-scoped rows ----------------------------------------------------------------------
def insert(table: str, tenant_id: str, **row) -> dict:
    assert table in TABLES
    row = {"id": uuid.uuid4().hex, **row, "tenant_id": tenant_id, "created": time.time()}
    if table == "runs":
        row["updated"] = row["created"]
    _exec(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
          tuple(map(_enc, row.values())))
    return get(table, tenant_id, row["id"])


def rows(table: str, tenant_id: str, order: str = "created DESC", **where) -> list[dict]:
    assert table in TABLES and order in {"created DESC", "created", "scheduled_at", "version DESC", "score DESC"}
    clause = "".join(f" AND {k}=?" for k in where)
    return _q(f"SELECT * FROM {table} WHERE tenant_id=?{clause} ORDER BY {order}", (tenant_id, *where.values()))


def get(table: str, tenant_id: str, row_id: str) -> dict | None:
    assert table in TABLES
    return _one(f"SELECT * FROM {table} WHERE tenant_id=? AND id=?", (tenant_id, row_id))


def update(table: str, tenant_id: str, row_id: str, **fields):
    assert table in TABLES
    if table == "runs":
        fields["updated"] = time.time()
    _exec(f"UPDATE {table} SET {', '.join(f'{k}=?' for k in fields)} WHERE tenant_id=? AND id=?",
          (*map(_enc, fields.values()), tenant_id, row_id))


def event(tenant_id: str, kind: str, item_id: str | None = None, **detail):
    insert("events", tenant_id, kind=kind, item_id=item_id, detail=detail)


def latest_brief(tenant_id: str) -> dict | None:
    found = rows("briefs", tenant_id, order="version DESC")
    return found[0] if found else None
