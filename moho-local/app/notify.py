"""Notification center (spec 15.3): one notification per source/state, updated in place."""
from __future__ import annotations

from . import db

LEVEL_ORDER = {"需處理": 0, "提醒": 1, "資訊": 2}


def notify(key: str, kind: str, level: str, title: str, body: str, link: str) -> None:
    ts = db.now_iso()
    is_new = not db.q1("SELECT 1 AS x FROM notifications WHERE dedup_key=? AND status='open'", (key,))
    if level == "需處理" and is_new:
        _push_owner(key, title, body)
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


def _push_owner(key: str, title: str, body: str) -> None:
    """Spec 15.3: 需處理的通知同步推 LINE 給何小姐；21:00–07:00 不推，併入晨報."""
    try:
        from .domain import mailer, store
        if not store.get("notify_line_push"):
            return
        hour = db.now().hour
        if hour >= 21 or hour < 7:
            return
        mailer.push_line(f"notify:{key}:{db.today()}", "何小姐", f"【需處理】{title}\n{body[:120]}")
    except Exception:  # noqa: BLE001
        pass
