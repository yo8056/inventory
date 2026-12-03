"""Load the teaching data (master files and wholesale order history) into SQLite."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from . import config, db
from .xlsx import read_table


def _f(v: str) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def load_master(c) -> dict[str, int]:
    d = config.DATA_DIR
    sup = read_table(d / "供應商表.xlsx", "代號")
    for r in sup:
        c.execute("INSERT INTO suppliers VALUES (?,?,?,?,?,?)",
                  (r["代號"], r["供應商"], r["前置天數"], r["聯絡人"], r["Email"], r["平常叫貨日"]))
    items = read_table(d / "品項主檔.xlsx", "品項編號")
    for r in items:
        c.execute("INSERT INTO products(id,name,category,supplier_code,supplier,storage,shelf_days,unit,case_qty,"
                  "cost,retail,wholesale,moq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (r["品項編號"], r["品名"], r["品類"], r["供應商代號"], r["供應商"], r["保存方式"], r["保存天數"],
                   r["單位"], int(_f(r["箱入數"]) or 1), _f(r["進價(元/單位)"]), _f(r["零售價"]), _f(r["批發價"]),
                   r["最低訂購量(箱)"]))
    cus = read_table(d / "批發客戶設定.xlsx", "客戶代號")
    for r in cus:
        c.execute("INSERT INTO customers VALUES (?,?,?,?,?,?,?,?)",
                  (r["客戶代號"], r["客戶"], r["類型"], r["交貨方式"], r["慣用供應商（冷凍品）"],
                   r["慣用供應商（豆製品）"], r["慣用供應商（素三牲）"], r["聯絡人"]))
    # 零售客人也可以用 LINE 預訂（店方決議）：正式版是加入官方帳號的一般客人，這裡放兩位示範用
    for rid, name, contact in RETAIL_DEMO:
        c.execute("INSERT INTO customers VALUES (?,?,?,?,?,?,?,?)", (rid, name, RETAIL, "自取", None, None, None, contact))
    seed_typos(c)
    return {"suppliers": len(sup), "products": len(items), "customers": len(cus) + len(RETAIL_DEMO)}


def load_order_history(c) -> int:
    rows = read_table(config.DATA_DIR / "批發訂單紀錄_0601-0913.xlsx", "訂單編號")
    name_to_id = {r["name"]: r["id"] for r in c.execute("SELECT id,name FROM customers").fetchall()}
    seen: set[str] = set()
    for r in rows:
        oid = r["訂單編號"]
        if oid not in seen:
            seen.add(oid)
            c.execute("INSERT INTO orders(id,customer_id,order_date,pickup_date,delivery,status,source,created_at)"
                      " VALUES (?,?,?,?,?,?,?,?)",
                      (oid, name_to_id.get(r["客戶"]), r["下單日"], r["交貨日"], r["交貨方式"], r["狀態"],
                       "歷史紀錄", r["下單日"] + " 00:00:00"))
        c.execute("INSERT INTO order_lines(order_id,product_id,qty,unit) VALUES (?,?,?,?)",
                  (oid, r["品項編號"], int(_f(r["數量"]) or 0), r["單位"]))
    return len(seen)


def reset_all(keep_settings: bool = True) -> dict[str, int]:
    """Drop everything and reload the teaching data. Settings survive unless asked."""
    saved = db.q("SELECT key,value FROM settings") if keep_settings and config.DB_PATH.exists() else []
    if config.DB_PATH.exists():
        with db.tx() as c:
            tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                "AND name NOT LIKE 'sqlite_%'").fetchall()]
            for t in tables:
                c.execute(f"DROP TABLE {t}")
    for p in config.AUDIO_DIR.glob("*"):
        p.unlink()
    db.init_schema()
    from .domain import loaders
    with db.tx() as c:
        stats = load_master(c)
        stats["orders"] = load_order_history(c)
        stats.update(loaders.load_all(c))
        for r in saved:
            if r["key"] not in ("last_closed_date",):
                c.execute("INSERT INTO settings(key,value) VALUES(?,?)", (r["key"], r["value"]))
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('last_closed_date','2026-09-13')")
        import random
        for name, bound in (("何太太", 0), ("何小姐", 1)):
            c.execute("INSERT OR REPLACE INTO bindings(code,role,name,bound,created_at) VALUES (?,?,?,?,?)",
                      (f"{random.randint(0, 999999):06d}", "晨報收件人", name, bound, db.now_iso()))
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('app_today','2026-09-14')")
    return stats


def _outdated() -> bool:
    """Older databases (before the inventory chapters) lack columns and teaching data → reload."""
    cols = {r["name"] for r in db.q("PRAGMA table_info(drafts)")} | {r["name"] for r in db.q("PRAGMA table_info(orders)")}
    if not {"pickup_suggested", "pickup_status", "discount"} <= cols:
        return True
    return not db.q1("SELECT 1 AS x FROM pos_lines LIMIT 1")


RETAIL = "零售"
# 教學資料裡妙香寫過的錯字（規格書 6.6）；只放沒有歧義的寫法
TYPO_SEED = [("香姑丸", "香菇丸"), ("竽頭丸", "芋頭丸"), ("豆苞", "豆包"), ("面輪", "麵輪")]


def seed_typos(c) -> None:
    ts = db.now_iso()
    for w, n in TYPO_SEED:
        c.execute("INSERT OR IGNORE INTO typo_hints VALUES (?,?,?)", (w, n, ts))


RETAIL_DEMO = [("R01", "林小姐（零售）", "林小姐"), ("R02", "阿明（夜市攤）", "阿明")]


def ensure_seeded() -> None:
    if config.DB_PATH.exists():
        try:
            db.migrate()
            if db.q1("SELECT 1 AS x FROM customers LIMIT 1") and not db.q1("SELECT 1 AS x FROM customers WHERE type=?",
                                                                            (RETAIL,)):
                with db.tx() as c:  # 舊資料庫補上零售示範客人，不清資料
                    for rid, name, contact in RETAIL_DEMO:
                        c.execute("INSERT OR IGNORE INTO customers VALUES (?,?,?,?,?,?,?,?)",
                                  (rid, name, RETAIL, "自取", None, None, None, contact))
            if db.q1("SELECT 1 AS x FROM customers LIMIT 1") and not db.get_setting("typo_hints_seeded"):
                db.init_schema()
                with db.tx() as c:  # 舊資料庫：建立共用的常見錯字表，帶入教學資料的錯字與原本各客戶記下的寫法
                    seed_typos(c)
                    c.execute("INSERT OR IGNORE INTO typo_hints SELECT written, product_name, confirmed_at FROM term_map")
                db.set_setting("typo_hints_seeded", "1")
        except Exception:  # noqa: BLE001
            pass
        try:
            if db.q1("SELECT 1 AS x FROM sqlite_master WHERE name='drafts'") and _outdated():
                reset_all()
                return
        except Exception:  # noqa: BLE001
            reset_all()
            return
    db.init_schema()
    if not db.q1("SELECT 1 AS x FROM products LIMIT 1"):
        reset_all()


# ---------- LINE export (teaching data) ----------

_DATE_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})")


def parse_line_export(path: Path | None = None) -> list[dict]:
    """Parse 'LINE訊息匯出_0601-0913.txt': date header lines, then 'HH:MM<TAB>sender<TAB>text'."""
    path = path or (config.DATA_DIR / "LINE訊息匯出_0601-0913.txt")
    out: list[dict] = []
    cur = None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _DATE_RE.match(line.strip())
        if m:
            cur = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            continue
        parts = line.split("\t")
        if cur and len(parts) >= 3 and re.match(r"^\d{2}:\d{2}$", parts[0].strip()):
            out.append({"at": datetime.fromisoformat(f"{cur} {parts[0].strip()}:00"),
                        "sender": parts[1].strip(), "text": "\t".join(parts[2:]).strip()})
    return out


def kind_of(text: str) -> str:
    if text == "[貼圖]":
        return "sticker"
    if text == "[照片]":
        return "photo"
    if text.startswith("[檔案]"):
        return "file"
    if text.startswith("[語音]"):
        return "voice"
    return "text"
