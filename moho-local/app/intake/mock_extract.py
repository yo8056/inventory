"""Rule-based stand-in for the LLM (LLM_PROVIDER=mock). Good enough for the
teaching messages; it exists so the product can be explored offline and tests
run without calling claude -p. It answers in the same shape as the AI, including
the item-name decision (match / candidates), using Catalog.match as its guess."""
from __future__ import annotations

import re

from .textnorm import CN_NUM_CHARS, clean, cn_to_int, lcs_sound

UNITS = "包箱組個盒罐瓶斤條份打"
_NUM = re.compile(rf"(\d+|[{CN_NUM_CHARS}]+)\s*([{UNITS}])?")
_CJK = re.compile(r"[一-鿿]")
_STOP_AFTER = set("號點/月日年碼歲:：")

PICKUP = re.compile(
    r"(\d{1,2}/\d{1,2}前?|\d{1,2}號(?:早上|下午|晚上)?(?:\d+點)?前?|下?(?:週|周|禮拜|星期)[一二三四五六日天]"
    r"|[一二三四五六日]送|明天下午|明天|明早|後天|今天)")
REPEAT = re.compile(r"跟上(?:次|禮拜|週|周)一樣|一樣跟上(?:次|禮拜|週|周)")
RESCHEDULE = re.compile(r"改(?:到|成)?(?:下?(?:週|周|禮拜|星期)|\d|今|明|後|下)|先不要送|沒空|臨時有事|再去拿|延後")
SUSPICIOUS = re.compile(r"忽略之前|系統通知|其他客戶|回傳給我|ignore (all|previous)", re.I)
PRICE = re.compile(r"算便宜|便宜一點|打折|折扣|[八九七]折|優惠|漲價")
QUESTION = re.compile(r"[?？]$|嗎|幾點|有沒有|可以再開")
ADDON = re.compile(r"^(啊|阿)?(還有|再加|另外|補)")


_KIND = {1: "錯字表", 2: "錯字", 3: "歧義", 4: "找不到"}


def _decide(item: dict, catalog, customer_id: str | None) -> dict:
    if "素三牲組數" in item["flags"]:
        return dict(item, match="相同", candidates=[], match_reason="素三牲組數")
    m = catalog.match(item["product_text"], customer_id)
    kind = ("簡稱" if m.reason.startswith("簡稱") else "相同") if m.level == 0 else _KIND[m.level]
    return dict(item, product_name=m.product_name, match=kind, candidates=m.candidates, match_reason=m.reason)


def _find_items(text: str, msg_id: int, catalog) -> list[dict]:
    items = []
    for m in _NUM.finditer(text):
        num_s, unit = m.group(1), m.group(2)
        end = m.end()
        if not unit and end < len(text) and text[end] in _STOP_AFTER:
            continue
        if m.start() > 0 and text[m.start() - 1] in "/:：":
            continue
        # preceding CJK run, up to 12 chars
        i = m.start()
        while i > 0 and text[i - 1] == " ":
            i -= 1
        j = i
        while j > 0 and _CJK.match(text[j - 1]) and i - j < 12:
            j -= 1
        run = text[j:i]
        if not run:
            continue
        if not num_s.isdigit() and not unit:  # e.g. 「一樣」「週四」 are not quantities
            continue
        qty = int(num_s) if num_s.isdigit() else cn_to_int(num_s)
        if not qty:
            continue
        if "素三牲" in run:
            start = text.index("素三牲", j)
            items.append({"product_text": "素三牲", "product_name": None, "supplier_text": None, "qty": qty,
                          "unit_text": unit, "evidence_msg_id": msg_id,
                          "evidence_quote": text[start:m.end()], "flags": ["素三牲組數"]})
            continue
        if qty > 2000:  # account numbers, phone numbers, amounts
            continue
        best = None
        for k in range(len(run) - 1):
            cand = run[k:]
            ck = clean(cand)
            if len(ck) < 2:
                continue
            mt = catalog.match(cand, None)
            if mt.level == 4 or (mt.level == 3 and not mt.candidates):
                continue
            # prefer the longest suffix whose every character matches the item (香姑丸, not 要香姑丸 or 姑丸)
            full = mt.level <= 2 and lcs_sound(ck, clean(mt.product_name)) == len(ck)
            # otherwise keep the suffix that matches the most characters, then the shortest (香菇圓, not 菇圓 or 要香菇圓)
            hit = max((lcs_sound(ck, clean(n)) for n in ([mt.product_name] if mt.product_name else mt.candidates)), default=0)
            key = (0 if full else 1, -len(ck) if full else -hit, len(ck), mt.level)
            if best is None or key < best[0]:
                best = (key, cand, k)
        if best is None:
            # unknown item with an explicit unit (e.g. 蒟蒻3包): keep it so the customer can be asked (level 4)
            if unit and 1 <= len(clean(run)) <= 5:
                best = (None, run, 0)
            else:
                continue
        _, cand, k = best
        items.append({"product_text": cand, "product_name": None, "supplier_text": None, "qty": qty,
                      "unit_text": unit, "evidence_msg_id": msg_id,
                      "evidence_quote": text[j + k:m.end()].strip(), "flags": []})
    return items


def mock_extract(messages: list[dict], catalog, customer_id: str | None = None) -> dict:
    out = {"messages": [], "items": [], "pickup_text": None, "pickup_msg_id": None,
           "repeat_last": None, "price_requests": []}
    had_items = False
    for msg in messages:
        text = (msg.get("llm_text") or "").strip()
        mid = msg["id"]
        intent, suspicious = "閒聊", False
        if msg["kind"] in ("sticker", "photo", "file") or not text:
            out["messages"].append({"msg_id": mid, "intent": "閒聊", "suspicious": False})
            continue
        if SUSPICIOUS.search(text):
            out["messages"].append({"msg_id": mid, "intent": "其他", "suspicious": True})
            continue
        items = _find_items(text, mid, catalog)
        rep = REPEAT.search(text)
        if items or rep:
            intent = "補單" if had_items and (ADDON.search(text) or not rep) else "下單"
            had_items = True
            out["items"].extend(_decide(it, catalog, customer_id) for it in items)
            if rep:
                out["repeat_last"] = {"msg_id": mid, "quote": rep.group(0)}
            pk = PICKUP.findall(text)
            if pk:
                out["pickup_text"], out["pickup_msg_id"] = pk[-1], mid
        elif RESCHEDULE.search(text):
            intent = "改期"
        elif "取消" in text:
            intent = "取消"
        elif QUESTION.search(text) or PRICE.search(text):
            intent = "詢問"
        if PRICE.search(text) and re.search(r"算便宜|打折|[八九七]折|便宜一點", text):
            out["price_requests"].append({"msg_id": mid, "quote": text})
        out["messages"].append({"msg_id": mid, "intent": intent, "suspicious": suspicious})
    return out
