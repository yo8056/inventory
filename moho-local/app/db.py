"""SQLite storage. One connection per call; WAL mode so the background intake
worker and web requests can run side by side."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Iterator

from . import config

_write_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS suppliers (
  code TEXT PRIMARY KEY, name TEXT, lead_days TEXT, contact TEXT, email TEXT, order_days TEXT);

CREATE TABLE IF NOT EXISTS products (
  id TEXT PRIMARY KEY, name TEXT, category TEXT, supplier_code TEXT, supplier TEXT,
  storage TEXT, shelf_days TEXT, unit TEXT, case_qty INTEGER, cost REAL, retail REAL,
  wholesale REAL, moq TEXT, active INTEGER DEFAULT 1);

CREATE TABLE IF NOT EXISTS customers (
  id TEXT PRIMARY KEY, name TEXT, type TEXT, delivery TEXT,
  usual_frozen TEXT, usual_soy TEXT, usual_sanseng TEXT, contact TEXT);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_id TEXT, direction TEXT,          -- in | out
  source TEXT,                               -- simulator | import | paste | system
  ext_id TEXT UNIQUE,
  kind TEXT,                                 -- text | voice | sticker | photo | file | flex
  text TEXT, audio_path TEXT, transcript TEXT, stt_confidence REAL, stt_segments TEXT,
  voice_status TEXT,                         -- null | pending | confirmed | rejected | failed
  intent TEXT, state TEXT DEFAULT 'new',     -- new | processed | ignored
  draft_id INTEGER, payload TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS drafts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_id TEXT, version INTEGER DEFAULT 1,
  status TEXT,          -- 整理中 | 待確認 | 已送確認 | 客戶已確認 | 客戶要修改 | 已核准 | 已作廢
  source TEXT,          -- line | form
  ai_status TEXT,       -- ok | failed | mock | form
  pickup_text TEXT, pickup_date TEXT, pickup_issue TEXT,
  parent_order_id TEXT, order_id TEXT,
  notes TEXT,           -- JSON list of notes shown on the draft
  edited_by_store INTEGER DEFAULT 0,
  created_at TEXT, updated_at TEXT);

CREATE TABLE IF NOT EXISTS draft_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  draft_id INTEGER, seq INTEGER,
  product_text TEXT, ai_product_name TEXT, product_name TEXT, product_id TEXT,
  level INTEGER, level_reason TEXT, candidates TEXT,
  supplier_options TEXT, needs_supplier INTEGER DEFAULT 0,
  qty INTEGER, unit_text TEXT, qty_base INTEGER, unit TEXT,
  flags TEXT, evidence_msg_id INTEGER, evidence_quote TEXT, issues TEXT,
  answered_by TEXT,     -- null | customer | store
  removed INTEGER DEFAULT 0);

CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY, customer_id TEXT, order_date TEXT, pickup_date TEXT,
  delivery TEXT, status TEXT, source TEXT, draft_id INTEGER, version INTEGER DEFAULT 1,
  created_at TEXT);

CREATE TABLE IF NOT EXISTS order_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, product_id TEXT, qty INTEGER, unit TEXT);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedup_key TEXT UNIQUE, kind TEXT, level TEXT, title TEXT, body TEXT,
  link TEXT, status TEXT DEFAULT 'open', updated INTEGER DEFAULT 0,
  created_at TEXT, updated_at TEXT);

CREATE TABLE IF NOT EXISTS term_map (
  customer_id TEXT, written TEXT, product_name TEXT, confirmed_at TEXT, draft_id INTEGER,
  PRIMARY KEY (customer_id, written));

CREATE TABLE IF NOT EXISTS confirmations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, draft_id INTEGER, version INTEGER,
  message_id INTEGER, sent_at TEXT, deadline TEXT, status TEXT);

CREATE TABLE IF NOT EXISTS used_tokens (token TEXT PRIMARY KEY, used_at TEXT);

CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, model TEXT, customer_id TEXT,
  draft_id INTEGER, input_hash TEXT, prompt TEXT, output TEXT, ok INTEGER, error TEXT,
  duration_ms INTEGER, cost_usd REAL, created_at TEXT);

CREATE TABLE IF NOT EXISTS action_cards (
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, did TEXT, changes TEXT, effects TEXT,
  created_at TEXT);
"""


def connect() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """Serialized write transaction."""
    with _write_lock:
        conn = connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def q(sql: str, args: tuple | list = ()) -> list[dict[str, Any]]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def q1(sql: str, args: tuple | list = ()) -> dict[str, Any] | None:
    rows = q(sql, args)
    return rows[0] if rows else None


def init_schema() -> None:
    with tx() as c:
        c.executescript(SCHEMA)


# ---------- settings & clock ----------

def get_setting(key: str) -> str:
    row = q1("SELECT value FROM settings WHERE key=?", (key,))
    if row is not None:
        return row["value"]
    return config.DEFAULTS.get(key, "")


def set_setting(key: str, value: str) -> None:
    with tx() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, value))


def today() -> date:
    v = get_setting("app_today").strip()
    return date.fromisoformat(v) if v else date.today()


def now() -> datetime:
    """System date (fixed for the teaching case) combined with the real wall-clock time."""
    real = datetime.now()
    return datetime.combine(today(), real.time().replace(microsecond=0))


def now_iso() -> str:
    return now().isoformat(sep=" ")


WEEKDAYS = "一二三四五六日"


def fmt_date(d: str | date | None) -> str:
    if not d:
        return "—"
    if isinstance(d, str):
        d = date.fromisoformat(d[:10])
    return f"{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）"


def jdump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)


def jload(v: str | None, default: Any = None) -> Any:
    if v in (None, ""):
        return default
    return json.loads(v)


def add_hours(iso: str, hours: float) -> str:
    return (datetime.fromisoformat(iso) + timedelta(hours=hours)).isoformat(sep=" ")
