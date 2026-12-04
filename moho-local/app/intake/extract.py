"""Turn the LLM result into draft lines and run the program checks (spec 6.1 檢核規則, 6.6 levels)."""
from __future__ import annotations

from datetime import date, timedelta

from .. import db
from .catalog import Catalog
from .dates import parse_pickup
from .textnorm import clean, numbers_in

SANSENG = ["豆包雞", "豆包魚", "豆包肉"]
_SUFFIXES = ("烘焙坊", "食品", "素食", "實業", "貿易")


def short_supplier(name: str) -> str:
    for s in _SUFFIXES:
        if name.endswith(s):
            return name[: -len(s)]
    return name


def source_text(msg: dict) -> str:
    return msg.get("llm_text") or msg.get("text") or msg.get("transcript") or ""


def _apply_product(line: dict, product: dict | None, cat: Catalog, customer_id: str) -> None:
    """Fill product id, supplier question and base quantity once the item name is known."""
    name = line.get("product_name")
    if not name:
        line.update(product_id=None, needs_supplier=0, supplier_options=[], qty_base=None, unit=None)
        return
    if product is None:
        product, opts, reason = cat.resolve_supplier(name, customer_id)
    else:
        opts, reason = cat.by_name.get(name, [product]), "已指定"
    line["supplier_options"] = [o["id"] for o in opts]
    line["supplier_reason"] = reason
    if product is None:
        line.update(product_id=None, needs_supplier=1, unit=opts[0]["unit"] if opts else None)
        ref = opts[0] if opts else None
    else:
        line.update(product_id=product["id"], needs_supplier=0, unit=product["unit"])
        ref = product
    issues = [i for i in line.get("issues", []) if not i.startswith("單位")]
    unit_text = (line.get("unit_text") or "").strip()
    qty = line.get("qty") or 0
    if ref is None:
        line["qty_base"] = qty
    elif not unit_text or unit_text == ref["unit"]:
        line["qty_base"] = qty
    elif unit_text == "箱":
        line["qty_base"] = qty * int(ref["case_qty"] or 1)
    elif unit_text == "組" and name in SANSENG:
        line["qty_base"] = qty
    else:
        line["qty_base"] = qty
        issues.append(f"單位「{unit_text}」和主檔「{ref['unit']}」不同，請確認")
    line["issues"] = issues


def ai_decision(it: dict, cat: Catalog, terms: dict[str, str]) -> tuple[str | None, int, str, list[str]]:
    """店方決議（2026/12/3）：品名由 AI 判斷。明顯打錯直接更正、有歧義問客戶。
    程式只守住：品名一定在主檔裡；AI 說有歧義就不能自己帶入。回傳 (品名, 等級, 依據, 候選)。
    等級沿用 6.6：0 相同或簡稱、1 依常見錯字表、2 錯字已更正、3 有多個可能、4 主檔找不到。"""
    text = clean(it.get("product_text") or "")
    kind = it.get("match") or ""
    why = (it.get("match_reason") or "").strip()
    name = it.get("product_name") if it.get("product_name") in cat.by_name else None
    cands = []
    for n in ([it.get("product_name")] if kind in ("歧義", "找不到") else []) + list(it.get("candidates") or []):
        if n in cat.by_name and n not in cands:
            cands.append(n)
    if kind in ("歧義", "找不到"):
        name = None
    if not name:
        level = 3 if len(cands) >= 2 or kind == "歧義" else 4
        head = "AI 判斷有多個可能" if level == 3 else "AI 在主檔找不到"
        return None, level, f"{head}：{why}" if why else head, cands[:4]
    if text == clean(name):
        return name, 0, "與主檔品名相同", []
    if terms.get(text) == name:
        return name, 1, f"常見錯字表：「{it.get('product_text')}」是「{name}」", []
    if kind == "簡稱":
        return name, 0, f"簡稱：{why}" if why else "簡稱", []
    return name, 2, f"AI 更正錯字：{why}" if why else f"AI 更正為「{name}」", []


def build(result: dict, msgs: dict[int, dict], customer_id: str, cat: Catalog,
          prev_lines: list[dict]) -> dict:
    """Return {'lines', 'notes', 'pickup_text', 'pickup_date', 'pickup_issue', 'intents', 'suspicious'}."""
    lines: list[dict] = []
    notes: list[str] = []
    terms = cat.valid_hints()
    for it in result.get("items", []):
        mid = it.get("evidence_msg_id")
        quote = it.get("evidence_quote") or ""
        issues = []
        msg = msgs.get(mid)
        if msg is None:
            issues.append("出處訊息不在這段對話裡")
        elif clean(quote) not in clean(source_text(msg)):
            issues.append("出處原文對不上：AI 引用的片段不在那則訊息裡")
        qty = it.get("qty") or 0
        if qty not in numbers_in(quote):
            issues.append(f"原文片段裡找不到數量 {qty}")
        flags = it.get("flags") or []
        base = {"product_text": it.get("product_text", ""), "qty": qty, "unit_text": it.get("unit_text"),
                "evidence_msg_id": mid, "evidence_quote": quote, "flags": flags, "issues": issues,
                "ai_product_name": it.get("product_name"), "candidates": [], "answered_by": None}
        if "素三牲組數" in flags:
            for name in SANSENG:
                ln = dict(base, product_name=name, level=0, unit_text="個", issues=list(issues),
                          level_reason=f"素三牲 {qty} 組 → 豆包雞、豆包魚、豆包肉各 {qty} 個")
                _apply_product(ln, None, cat, customer_id)
                lines.append(ln)
            continue
        name, level, reason, cands = ai_decision(it, cat, terms)
        ln = dict(base, product_name=name, level=level, level_reason=reason, candidates=cands)
        _apply_product(ln, None, cat, customer_id)
        lines.append(ln)

    rep = result.get("repeat_last")
    last_order = None
    if rep:
        # the customer's last order placed *before* this message (matters when importing old messages)
        rmsg = msgs.get(rep.get("msg_id")) or {}
        ts = rmsg.get("created_at") or db.now_iso()
        last = db.q1("SELECT * FROM orders WHERE customer_id=? AND status NOT IN ('已取消') AND "
                     "(order_date < ? OR (order_date = ? AND source != '歷史紀錄' AND created_at < ?)) "
                     "ORDER BY order_date DESC, created_at DESC LIMIT 1", (customer_id, ts[:10], ts[:10], ts))
        last_order = last
        if last:
            for ol in db.q("SELECT * FROM order_lines WHERE order_id=?", (last["id"],)):
                p = cat.product(ol["product_id"])
                if not p:
                    continue
                ln = {"product_text": f"跟上次一樣（{p['name']}）", "qty": ol["qty"], "unit_text": ol["unit"],
                      "evidence_msg_id": rep.get("msg_id"), "evidence_quote": rep.get("quote", ""), "flags": ["跟上次一樣"],
                      "issues": [], "ai_product_name": None, "candidates": [], "answered_by": None,
                      "product_name": p["name"], "level": 0,
                      "level_reason": f"跟上次一樣：帶入 {last['id']}（{db.fmt_date(last['pickup_date'])}）的最終版本"}
                _apply_product(ln, p, cat, customer_id)
                lines.append(ln)
        else:
            notes.append("客戶說「跟上次一樣」，但找不到上一張成立的訂單")

    # keep answers already given by the customer or the store when the draft is re-organised
    prev = {(p["product_text"], p["evidence_msg_id"]): p for p in prev_lines if p.get("answered_by")}
    for ln in lines:
        old = prev.get((ln["product_text"], ln["evidence_msg_id"]))
        if old:
            ln["answered_by"] = old["answered_by"]
            ln["removed"] = old.get("removed", 0)
            if old.get("product_id"):
                ln["product_name"] = old["product_name"]
                _apply_product(ln, cat.product(old["product_id"]), cat, customer_id)

    for pr in result.get("price_requests", []):
        notes.append(f"改價或打聽要求只保留原文、不執行：「{pr.get('quote', '')}」")

    intents = {m["msg_id"]: m["intent"] for m in result.get("messages", [])}
    suspicious = [m["msg_id"] for m in result.get("messages", []) if m.get("suspicious")]

    ptext = result.get("pickup_text")
    pmsg = msgs.get(result.get("pickup_msg_id") or -1)
    if pmsg is None and lines:
        pmsg = msgs.get(lines[0]["evidence_msg_id"])
    base_day = date.fromisoformat(pmsg["created_at"][:10]) if pmsg else db.today()
    pdate, pissue = parse_pickup(ptext, base_day)
    suggested = False
    if not pdate and rep and last_order is not None and last_order.get("pickup_date"):
        # 店方決議：「跟上次一樣」沒說日期 → 帶出上一張給客戶，由客戶選日期後正式送出（同星期排第一個選項）
        wd = date.fromisoformat(last_order["pickup_date"]).weekday()
        pissue = f"客戶沒說日期；上一張訂單（{last_order['id']}）是星期{db.WEEKDAYS[wd]}取貨，已請客戶選日期"
    return {"lines": lines, "notes": notes, "pickup_text": ptext,
            "pickup_date": pdate.isoformat() if pdate else None, "pickup_issue": pissue,
            "pickup_suggested": suggested, "intents": intents, "suspicious": suspicious}


def reapply(line: dict, product_id: str | None, cat: Catalog, customer_id: str) -> None:
    p = cat.product(product_id) if product_id else None
    if p:
        line["product_name"] = p["name"]
    _apply_product(line, p, cat, customer_id)
