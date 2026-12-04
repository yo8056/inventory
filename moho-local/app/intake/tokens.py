"""Signed postback tokens for the buttons in messages sent to customers."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from .. import db


def _secret() -> bytes:
    s = db.get_setting("postback_secret")
    if not s:
        s = secrets.token_hex(16)
        db.set_setting("postback_secret", s)
    return s.encode()


def sign(payload: dict) -> str:
    payload = dict(payload, n=secrets.token_hex(4))
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new(_secret(), raw.encode(), hashlib.sha256).hexdigest()[:20]
    return f"{raw}.{mac}"


def verify(token: str) -> dict | None:
    try:
        raw, mac = token.rsplit(".", 1)
    except ValueError:
        return None
    good = hmac.new(_secret(), raw.encode(), hashlib.sha256).hexdigest()[:20]
    if not hmac.compare_digest(mac, good):
        return None
    pad = "=" * (-len(raw) % 4)
    return json.loads(base64.urlsafe_b64decode(raw + pad))


def use_once(token: str) -> bool:
    """Mark a token used. Returns False if it had been used before."""
    with db.tx() as c:
        if c.execute("SELECT 1 FROM used_tokens WHERE token=?", (token,)).fetchone():
            return False
        c.execute("INSERT INTO used_tokens(token,used_at) VALUES (?,?)", (token, db.now_iso()))
        return True


# ---------- 客戶專屬連結（「我的訂單」「下單表單」）----------

def customer_token(customer_id: str, days: int = 7) -> str:
    """只有這位客戶能用的連結；LINE 卡片與指令回覆都用這個，別人改網址看不到。"""
    return sign({"a": "cust", "c": customer_id, "exp": int(time.time()) + days * 86400})


def customer_from(token: str | None) -> str | None:
    p = verify(token) if token else None
    if p and p.get("a") == "cust" and p.get("exp", 0) > time.time():
        return p["c"]
    return None
