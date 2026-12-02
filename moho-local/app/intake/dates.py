"""Turn the pickup wording the customer used into a date (spec 6.1 檢核規則: 取貨日)."""
from __future__ import annotations

import re
from datetime import date, timedelta

from .textnorm import nfkc

_WD = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def parse_pickup(text: str | None, base: date) -> tuple[date | None, str | None]:
    """Return (date, issue). issue is a short note to show in yellow; None when clean."""
    if not text:
        return None, "沒有寫取貨日"
    t = nfkc(text)
    issue = None
    if "前" in t and re.search(r"\d+/\d+前|\d+號.*前", t):
        issue = "客戶寫的是「之前」，以這天為最晚交期"

    m = re.search(r"(\d{1,2})/(\d{1,2})", t)
    if m:
        try:
            return date(base.year, int(m.group(1)), int(m.group(2))), issue
        except ValueError:
            return None, f"日期不存在：{m.group(0)}"

    m = re.search(r"(\d{1,2})(?:號|日)", t)
    if m:
        day = int(m.group(1))
        y, mo = base.year, base.month
        if day < base.day:
            mo += 1
            if mo == 13:
                y, mo = y + 1, 1
        try:
            return date(y, mo, day), issue
        except ValueError:
            return None, f"日期不存在：{m.group(0)}"

    if "大後天" in t:
        return base + timedelta(days=3), issue
    if "後天" in t:
        return base + timedelta(days=2), issue
    if "明天" in t or "明早" in t or "明晚" in t:
        return base + timedelta(days=1), issue
    if "今天" in t or "今晚" in t:
        return base, issue

    m = re.search(r"下(?:週|周|禮拜|星期)([一二三四五六日天])", t)
    if m:
        monday_next = base - timedelta(days=base.weekday()) + timedelta(days=7)
        return monday_next + timedelta(days=_WD[m.group(1)]), issue

    m = re.search(r"(?:週|周|禮拜|星期)([一二三四五六日天])", t) or re.search(r"([一二三四五六日])(?:送|拿|取)", t)
    if m:
        delta = (_WD[m.group(1)] - base.weekday()) % 7
        if delta == 0:
            return base, "和今天同一天，請確認是今天還是下週"
        return base + timedelta(days=delta), issue

    return None, f"無法換算：「{text}」"
