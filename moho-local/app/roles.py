"""Roles (spec 19): 店主 approves orders and purchases and edits settings; 店員 handles stock work;
訪客 can only look (no downloads)."""
from __future__ import annotations

from urllib.parse import quote

from fastapi.responses import RedirectResponse

from . import db

OWNER, STAFF, GUEST = "店主", "店員", "訪客"


def role() -> str:
    return db.get_setting("role") or OWNER


def actor() -> str:
    return {OWNER: "何小姐", STAFF: "店員", GUEST: "訪客"}.get(role(), role())


def guard(allowed: tuple[str, ...], url: str, what: str):
    if role() not in allowed:
        sep = "&" if "?" in url else "?"
        return RedirectResponse(f"{url}{sep}err={quote(f'目前身分是「{role()}」，不能{what}（規格書 19 章）')}",
                                status_code=303)
    return None
