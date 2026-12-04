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
  pickup_text TEXT, pickup_date TEXT, pickup_issue TEXT, pickup_suggested INTEGER DEFAULT 0,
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
  created_at TEXT, pickup_status TEXT, pickup_by TEXT, pickup_closed_at TEXT, discount REAL DEFAULT 0,
  discount_reason TEXT, note TEXT);

CREATE TABLE IF NOT EXISTS order_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, product_id TEXT, qty INTEGER, unit TEXT,
  picked REAL, price REAL);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedup_key TEXT UNIQUE, kind TEXT, level TEXT, title TEXT, body TEXT,
  link TEXT, status TEXT DEFAULT 'open', updated INTEGER DEFAULT 0,
  created_at TEXT, updated_at TEXT);

CREATE TABLE IF NOT EXISTS term_map (
  customer_id TEXT, written TEXT, product_name TEXT, confirmed_at TEXT, draft_id INTEGER,
  PRIMARY KEY (customer_id, written));

-- 常見錯字（店方決議 2026/12/3）：所有客戶共用一份，只當作給 AI 的提示，不記是哪位客戶寫的
CREATE TABLE IF NOT EXISTS typo_hints (
  written TEXT PRIMARY KEY, product_name TEXT, updated_at TEXT);

-- LINE 好友：加好友就記下，何小姐指認是哪位客戶（店方決議 2026/12/4）；店家人員用綁定碼
CREATE TABLE IF NOT EXISTS line_users (
  user_id TEXT PRIMARY KEY, display_name TEXT, picture_url TEXT, status TEXT, followed_at TEXT, last_seen TEXT,
  customer_id TEXT, staff_name TEXT, bound_at TEXT, bound_by TEXT);

-- 供應商從採購信的連結回報交期；何小姐預覽後才採納
CREATE TABLE IF NOT EXISTS supplier_reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, po_id TEXT, product_id TEXT, new_eta TEXT, first_qty REAL, first_date TEXT,
  note TEXT, status TEXT DEFAULT '待處理', created_at TEXT, decided_at TEXT, decided_by TEXT, reason TEXT);

-- POS 匯入的每一次執行（排程或手動）
CREATE TABLE IF NOT EXISTS pos_import_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, started_at TEXT, finished_at TEXT, trigger TEXT, actor TEXT,
  folder TEXT, status TEXT, files INTEGER, today_rows INTEGER, summary TEXT, acknowledged_at TEXT);

-- 錯字修正建議：客戶送出的草稿裡被更正過的寫法，累積次數，給何小姐決定要不要加進常見錯字表
CREATE TABLE IF NOT EXISTS typo_suggestions (
  written TEXT, product_name TEXT, count INTEGER DEFAULT 0, first_seen TEXT, last_seen TEXT,
  example TEXT, status TEXT DEFAULT '待處理', PRIMARY KEY (written, product_name));

CREATE TABLE IF NOT EXISTS confirmations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, draft_id INTEGER, version INTEGER,
  message_id INTEGER, sent_at TEXT, deadline TEXT, status TEXT);

CREATE TABLE IF NOT EXISTS used_tokens (token TEXT PRIMARY KEY, used_at TEXT);

CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, model TEXT, customer_id TEXT,
  draft_id INTEGER, input_hash TEXT, prompt TEXT, output TEXT, ok INTEGER, error TEXT,
  duration_ms INTEGER, cost_usd REAL, created_at TEXT);

-- ---------- inventory & replenishment (spec ch.4, 7-18) ----------
CREATE TABLE IF NOT EXISTS pos_imports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT, sha TEXT, imported_at TEXT, rows INTEGER,
  kept INTEGER, dup_rows INTEGER, date_from TEXT, date_to TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS pos_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT, import_id INTEGER, line_no INTEGER, date TEXT, time TEXT,
  receipt TEXT, product_id TEXT, name TEXT, qty REAL, price REAL, amount REAL, note TEXT,
  excluded INTEGER DEFAULT 0, exclude_reason TEXT, UNIQUE(date, time, receipt, product_id, line_no));
CREATE INDEX IF NOT EXISTS ix_pos_date ON pos_lines(date, product_id);
CREATE TABLE IF NOT EXISTS festivals (name TEXT, lunar TEXT, date TEXT, weekday TEXT, is_bai INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS coef_rules (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, start TEXT, end TEXT, categories TEXT, factor REAL, note TEXT);
CREATE TABLE IF NOT EXISTS arrivals (
  id INTEGER PRIMARY KEY AUTOINCREMENT, rv TEXT, po TEXT, supplier TEXT, product_id TEXT, name TEXT,
  ordered_cases REAL, received_cases REAL, eta TEXT, actual TEXT, actual_raw TEXT, remark TEXT, cause TEXT);
CREATE TABLE IF NOT EXISTS purchase_orders (
  id TEXT PRIMARY KEY, supplier_code TEXT, order_date TEXT, eta TEXT, status TEXT, version INTEGER DEFAULT 1,
  approved_version INTEGER, approved_at TEXT, approved_by TEXT, sent_at TEXT, mail_id INTEGER, source TEXT,
  note TEXT, known_over_capacity INTEGER DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS po_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT, po_id TEXT, product_id TEXT, cases REAL, case_qty INTEGER,
  unit_cost REAL, received_qty REAL DEFAULT 0, eta TEXT);
CREATE TABLE IF NOT EXISTS po_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, po_id TEXT, product_id TEXT, old_eta TEXT, new_eta TEXT, reason TEXT,
  first_qty REAL, remedy TEXT, created_at TEXT, actor TEXT);
CREATE TABLE IF NOT EXISTS batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT, product_id TEXT, lot TEXT, arrival TEXT, expiry TEXT,
  owner TEXT DEFAULT 'store', clearance INTEGER DEFAULT 0, source TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS inv_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT UNIQUE, date TEXT, ts TEXT, type TEXT, product_id TEXT,
  batch_id INTEGER, qty REAL, ref TEXT, actor TEXT, note TEXT, cost REAL);
CREATE INDEX IF NOT EXISTS ix_ev_prod ON inv_events(product_id, date);
CREATE TABLE IF NOT EXISTS holds (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, customer_id TEXT, product_id TEXT, qty REAL,
  due_date TEXT, released REAL DEFAULT 0, created_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS reschedules (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, old_date TEXT, new_date TEXT, status TEXT, reason TEXT,
  source_msg INTEGER, created_at TEXT, decided_at TEXT, decided_by TEXT);
CREATE TABLE IF NOT EXISTS consign_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, festival TEXT, product_id TEXT, received REAL,
  wholesale REAL, retail REAL, returned REAL, adjust REAL DEFAULT 0, note TEXT);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, dedup_key TEXT UNIQUE, to_addr TEXT, subject TEXT,
  body TEXT, attachments TEXT, status TEXT, error TEXT, created_at TEXT, sent_at TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, day TEXT, version INTEGER, path TEXT, sha TEXT,
  created_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS store_settings (key TEXT PRIMARY KEY, value TEXT, version INTEGER, effective TEXT,
  updated_by TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS settings_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, old TEXT, new TEXT, version INTEGER, actor TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, actor TEXT, action TEXT, target TEXT, before TEXT, after TEXT);
CREATE TABLE IF NOT EXISTS forecast_snapshots (
  made_on TEXT, day TEXT, product_id TEXT, rule REAL, weekday REAL, PRIMARY KEY (made_on, day, product_id));
CREATE TABLE IF NOT EXISTS bindings (code TEXT PRIMARY KEY, role TEXT, name TEXT, bound INTEGER DEFAULT 0, created_at TEXT);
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
    migrate()


MIGRATIONS = {"drafts": {"discount": "TEXT", "discount_reason": "TEXT", "submitted_at": "TEXT"},
              # 採購信：寄出前可編輯（主旨、內文）；供應商回報連結（規格書 21.3，店方決議 2026/12/4 實作）
              "purchase_orders": {"mail_subject": "TEXT", "mail_body": "TEXT", "reply_token": "TEXT"},
              # POS 介接匯入：每個檔的結果與原因（店方決議 2026/12/4）
              "pos_imports": {"status": "TEXT", "source": "TEXT", "file_sha": "TEXT", "run_id": "INTEGER",
                              "encoding": "TEXT", "skipped": "TEXT", "warnings": "TEXT", "error": "TEXT"}}


def migrate() -> None:
    """Add columns introduced later without wiping data."""
    with tx() as c:
        for table, cols in MIGRATIONS.items():
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
            if not have:
                continue
            for col, typ in cols.items():
                if col not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")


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
