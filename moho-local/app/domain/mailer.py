"""Outgoing mail and LINE pushes. Everything is kept in a local outbox (viewable in the
app); if MAIL_SMTP_HOST is set (e.g. Mailpit on 127.0.0.1:1025) mail is also sent by SMTP.
Teaching rule: every e-mail goes to the test inbox, whatever the real recipient is."""
from __future__ import annotations

import os
import smtplib
from email.message import EmailMessage
from pathlib import Path

from .. import db, notify
from . import store


def send_mail(dedup_key: str, subject: str, body: str, attachments: list[str], intended_to: str = "",
              reason: str = "") -> tuple[int, bool]:
    """Returns (outbox id, sent_now). A second call with the same key does nothing (spec 12.1, 15.1)."""
    old = db.q1("SELECT id, status FROM outbox WHERE dedup_key=?", (dedup_key,))
    if old and old["status"] in ("已寄出", "已存本機"):
        return old["id"], False
    to = store.get("test_inbox")
    ts = db.now_iso()
    status, err = "已存本機", None
    host = os.environ.get("MAIL_SMTP_HOST")
    if host:
        try:
            msg = EmailMessage()
            msg["From"] = "睦和素食商行 <noreply@moho.example.com>"
            msg["To"] = to
            msg["Subject"] = subject
            msg.set_content(body + (f"\n\n（教學設定：原收件人 {intended_to}，已改寄測試信箱）" if intended_to else ""))
            for a in attachments:
                p = Path(a)
                msg.add_attachment(p.read_bytes(), maintype="application",
                                   subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=p.name)
            with smtplib.SMTP(host, int(os.environ.get("MAIL_SMTP_PORT", "1025")), timeout=15) as s:
                s.send_message(msg)
            status = "已寄出"
        except Exception as e:  # noqa: BLE001
            status, err = "寄送失敗", str(e)
    with db.tx() as c:
        if old:
            c.execute("UPDATE outbox SET status=?, error=?, sent_at=?, reason=? WHERE id=?",
                      (status, err, ts, reason, old["id"]))
            oid = old["id"]
        else:
            cur = c.execute("INSERT INTO outbox(channel,dedup_key,to_addr,subject,body,attachments,status,error,created_at,"
                            "sent_at,reason) VALUES ('email',?,?,?,?,?,?,?,?,?,?)",
                            (dedup_key, f"{to}（原收件人：{intended_to}）" if intended_to else to, subject, body,
                             db.jdump(attachments), status, err, ts, ts, reason))
            oid = cur.lastrowid
    if status == "寄送失敗":
        notify.notify(f"mail:{dedup_key}", "寄送失敗", "需處理", f"信件寄送失敗：{subject}", err or "", "/outbox")
    return oid, True


def push_line(dedup_key: str, to: str, text: str) -> tuple[int, bool]:
    """LINE push to a bound staff account (何太太 / 何小姐); shown in the simulator's store view."""
    old = db.q1("SELECT id FROM outbox WHERE dedup_key=?", (dedup_key,))
    if old:
        return old["id"], False
    bound = db.q1("SELECT bound FROM bindings WHERE name=?", (to,))
    status = "已推送" if bound and bound["bound"] else "未綁定，未推送"
    with db.tx() as c:
        cur = c.execute("INSERT INTO outbox(channel,dedup_key,to_addr,subject,body,attachments,status,created_at,sent_at) "
                        "VALUES ('line',?,?,?,?,?,?,?,?)", (dedup_key, to, "LINE", text, "[]", status, db.now_iso(),
                                                           db.now_iso()))
        return cur.lastrowid, True
