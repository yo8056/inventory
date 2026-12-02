"""Notification center (spec 15.3): one notification per source/state, updated in place."""
from __future__ import annotations

from . import db

LEVEL_ORDER = {"需處理": 0, "提醒": 1, "資訊": 2}


def notify(key: str, kind: str, level: str, title: str, body: str, link: str) -> None:
    ts = db.now_iso()
    with db.tx() as c:
        row = c.execute("SELECT id,status FROM notifications WHERE dedup_key=?", (key,)).fetchone()
        if row is None:
            c.execute("INSERT INTO notifications(dedup_key,kind,level,title,body,link,status,created_at,updated_at)"
                      " VALUES (?,?,?,?,?,?, 'open', ?, ?)", (key, kind, level, title, body, link, ts, ts))
        else:
            c.execute("UPDATE notifications SET level=?,title=?,body=?,link=?,status='open',"
                      "updated=CASE WHEN status='open' THEN 1 ELSE 0 END, updated_at=? WHERE id=?",
                      (level, title, body, link, ts, row["id"]))


def resolve(key: str) -> bool:
    with db.tx() as c:
        cur = c.execute("UPDATE notifications SET status='closed', updated_at=? WHERE dedup_key=? AND status='open'",
                        (db.now_iso(), key))
        return cur.rowcount > 0


def resolve_prefix(prefix: str) -> int:
    with db.tx() as c:
        cur = c.execute("UPDATE notifications SET status='closed', updated_at=? WHERE dedup_key LIKE ? "
                        "AND status='open'", (db.now_iso(), prefix + "%"))
        return cur.rowcount


def open_count() -> int:
    r = db.q1("SELECT COUNT(*) AS n FROM notifications WHERE status='open'")
    return r["n"] if r else 0


def action_card(title: str, did: str, changes: list[str], effects: list[str]) -> int:
    """Spec 16: 做了什麼 / 數字變化 / 接下來的影響."""
    with db.tx() as c:
        cur = c.execute("INSERT INTO action_cards(title,did,changes,effects,created_at) VALUES (?,?,?,?,?)",
                        (title, did, db.jdump(changes), db.jdump(effects), db.now_iso()))
        return cur.lastrowid
