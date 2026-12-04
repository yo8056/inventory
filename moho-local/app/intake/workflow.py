"""Draft review, customer confirmation (spec 6.6/6.7) and approval (spec 6.3).

流程（店方決議）：AI 整理出草稿後，自動把草稿傳給客戶，由 AI 和客戶補齊品項、供應商、取貨日；
客戶按「送出訂單」後才交給何小姐確認。客戶隨時可以在 LINE 打開草稿頁查看或修改。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .. import db, notify
from . import extract, pipeline, tokens
from .catalog import Catalog
from .textnorm import clean


class WorkflowError(Exception):
    pass


STATUS_LABEL = {"整理中": "AI 整理中", "待確認": "AI 整理完成", "已送確認": "等客戶補齊、送出",
                "客戶已確認": "客戶已送出，待核准", "客戶要修改": "客戶要修改", "已核准": "已成立", "已作廢": "已作廢"}
SUBMITTED = "客戶已確認"   # 客戶按了「送出訂單」


# ---------- loading ----------

def lines_of(draft_id: int, include_removed: bool = True) -> list[dict]:
    rows = db.q("SELECT * FROM draft_lines WHERE draft_id=? ORDER BY seq, id", (draft_id,))
    out = []
    for r in rows:
        r["candidates"] = db.jload(r["candidates"], [])
        r["supplier_options"] = db.jload(r["supplier_options"], [])
        r["flags"] = db.jload(r["flags"], [])
        r["issues"] = db.jload(r["issues"], [])
        if include_removed or not r["removed"]:
            out.append(r)
    return out


def active(lines: list[dict]) -> list[dict]:
    return [ln for ln in lines if not ln["removed"]]


def open_questions(lines: list[dict]) -> list[dict]:
    return [ln for ln in active(lines) if not ln["product_id"]]


def needs_confirmation(lines: list[dict]) -> list[dict]:
    return [ln for ln in active(lines) if ln["level"] >= 1 or not ln["product_id"]]


def blockers(draft: dict, lines: list[dict]) -> list[str]:
    out = []
    if draft["status"] in ("已核准", "已作廢"):
        out.append(f"草稿{draft['status']}")
    if pipeline.is_busy(draft["customer_id"]) and draft["status"] != "已核准":
        out.append("AI 正在整理這位客戶的新訊息")
    if not active(lines):
        out.append("沒有任何品項")
    for ln in open_questions(lines):
        what = "要選供應商" if ln["product_name"] else ("有多個可能" if ln["level"] == 3 else "主檔找不到")
        out.append(f"第 {ln['seq']} 項「{ln['product_text']}」{what}：等客戶回覆")
    if not draft["pickup_date"]:
        out.append("還沒有取貨日：等客戶選")
    if draft["status"] not in (SUBMITTED, "已核准", "已作廢"):
        out.append("客戶還沒按「送出訂單」：必要項目由 AI 和客戶補齊、客戶送出後才能核准")
    msgs = db.q("SELECT * FROM messages WHERE draft_id=? AND direction='in' ORDER BY created_at, id", (draft["id"],))
    for i, m in enumerate(msgs):
        if m["voice_status"] == "rejected" and not any(x["kind"] == "text" for x in msgs[i + 1:]):
            out.append("客戶說語音辨識錯誤，正在等客戶打字更正")
    return out


def last_bought(customer_id: str, name: str) -> str | None:
    """Product id of the item with this name in the customer's most recent order."""
    r = db.q1("SELECT l.product_id FROM order_lines l JOIN orders o ON o.id=l.order_id JOIN products p ON p.id=l.product_id "
              "WHERE o.customer_id=? AND p.name=? ORDER BY o.order_date DESC, o.created_at DESC LIMIT 1",
              (customer_id, name))
    return r["product_id"] if r else None


def next_step(draft: dict, lines: list[dict]) -> tuple[str, str]:
    """What 何小姐 should do next: (label, kind) where kind is act | wait | done."""
    st = draft["status"]
    if st == "已核准":
        return ("已成立", "done")
    if st == "已作廢":
        return ("已作廢", "done")
    if pipeline.is_busy(draft["customer_id"]):
        return ("AI 整理中", "wait")
    if not active(lines):
        return ("沒有品項，確認後作廢", "act")
    if st == "客戶要修改":
        return ("客戶要修改，等他說明", "wait")
    if any("語音辨識錯誤" in b for b in blockers(draft, lines)):
        return ("等客戶打字更正語音", "wait")
    asks = open_questions(lines)
    if st == SUBMITTED and not asks and draft["pickup_date"]:
        return ("客戶已送出，可以核准", "act")
    if asks:
        return (f"AI 正在問客戶 {len(asks)} 項", "wait")
    if not draft["pickup_date"]:
        return ("等客戶選取貨日", "wait")
    return ("等客戶按「送出訂單」", "wait")


def _bump(c, draft_id: int, store_edit: bool = True) -> None:
    # edited_by_store：客戶送出之後何小姐又改過 → 核准時要把修改內容告訴客戶
    c.execute("UPDATE drafts SET version=version+1, updated_at=?" +
              (", edited_by_store=CASE WHEN status='客戶已確認' THEN 1 ELSE edited_by_store END" if store_edit else "") +
              " WHERE id=?", (db.now_iso(), draft_id))


def _save_line(c, ln: dict) -> None:
    c.execute("UPDATE draft_lines SET product_name=?, product_id=?, needs_supplier=?, supplier_options=?, qty=?, "
              "unit_text=?, qty_base=?, unit=?, issues=?, answered_by=?, removed=? WHERE id=?",
              (ln.get("product_name"), ln.get("product_id"), ln.get("needs_supplier", 0),
               db.jdump(ln.get("supplier_options", [])), ln["qty"], ln.get("unit_text"), ln.get("qty_base"),
               ln.get("unit"), db.jdump(ln.get("issues", [])), ln.get("answered_by"), ln.get("removed", 0), ln["id"]))


# ---------- confirmation message (spec 6.6) ----------

def _label(p: dict, cat: Catalog, with_supplier: bool) -> str:
    multi = len(cat.by_name.get(p["name"], [])) > 1
    return f"{p['name']}（{extract.short_supplier(p['supplier'])}）" if (with_supplier or multi) else p["name"]


def build_confirmation(draft: dict, lines: list[dict]) -> dict:
    cat = Catalog()
    cid = draft["customer_id"]
    cust = cat.customers[cid]
    way = "自取" if cust["delivery"] == "自取" else "送貨"
    base = {"d": draft["id"], "v": draft["version"], "c": cid}
    rows = []
    for ln in active(lines):
        unit = ln["unit_text"] or ln["unit"] or ""
        p = cat.product(ln["product_id"]) if ln["product_id"] else None
        name = ln["product_name"] or f"「{ln['product_text']}」"
        text = f"{name} {ln['qty']} {unit}"
        if p:
            text += f"（{extract.short_supplier(p['supplier'])}）"
        row = {"line_id": ln["id"], "text": text, "options": []}
        if ln["level"] in (1, 2, 3, 4) and "跟上次一樣" not in ln["flags"]:
            row["wrote"] = ln["product_text"]
        if not ln["product_id"]:
            if ln["product_name"]:
                row["question"] = "要哪一家？"
                last = last_bought(cid, ln["product_name"])
                opts = sorted((cat.product(pid) for pid in ln["supplier_options"]), key=lambda o: o["id"] != last)
                row["options"] = [{"label": extract.short_supplier(o["supplier"]) + ("（上次）" if o["id"] == last else ""),
                                   "token": tokens.sign(dict(base, a="pick", l=ln["id"], p=o["id"]))} for o in opts if o]
            else:
                row["question"] = "請問是哪一個？" if ln["level"] == 3 else f"我們找不到「{ln['product_text']}」，請問是？"
                for nm in ln["candidates"]:
                    chosen, opts, _ = cat.resolve_supplier(nm, cid)
                    for o in ([chosen] if chosen else opts):
                        row["options"].append({"label": _label(o, cat, chosen is None),
                                               "token": tokens.sign(dict(base, a="pick", l=ln["id"], p=o["id"]))})
                row["options"].append({"label": "不要了", "token": tokens.sign(dict(base, a="drop", l=ln["id"]))})
        rows.append(row)
    if draft["pickup_date"]:
        title = f"{cust['name']}您好，這是您 {db.fmt_date(draft['pickup_date'])} {way}的訂單草稿："
    else:
        title = f"{cust['name']}您好，這是您的訂單草稿，請選{way}日期："
        opts, hint = date_options(draft)
        rows.append({"line_id": None, "text": f"{way}日期：{hint}", "question": "哪一天？",
                     "options": [{"label": lab, "token": tokens.sign(dict(base, a="date", t=iso))} for iso, lab in opts]})
    left = len(open_questions(lines)) + (0 if draft["pickup_date"] else 1)
    return {"type": "confirm", "draft_id": draft["id"], "version": draft["version"],
            "title": title, "rows": rows,
            "note": (f"還有 {left} 項要請您選，選好後按「送出訂單」。" if left else
                     "內容正確請按「送出訂單」，何小姐確認後訂單才成立。"),
            "link": {"label": "查看／修改草稿", "url": f"/my?t={tokens.customer_token(cid)}"},
            "footer": [{"label": "送出訂單", "token": tokens.sign(dict(base, a="ok"))},
                       {"label": "我要修改", "token": tokens.sign(dict(base, a="modify"))}]}


def date_options(draft: dict) -> tuple[list[tuple[str, str]], str]:
    """取貨日選項：上一張訂單的同一個星期排第一，再列接下來幾天（不含今天）。"""
    t = db.today()
    last = db.q1("SELECT pickup_date FROM orders WHERE customer_id=? AND status NOT IN ('已取消') "
                 "ORDER BY order_date DESC, created_at DESC LIMIT 1", (draft["customer_id"],))
    days: list[date] = []
    hint = "還沒說"
    if last and last["pickup_date"]:
        wd = date.fromisoformat(last["pickup_date"]).weekday()
        days.append(t + timedelta(days=(wd - t.weekday()) % 7 or 7))
        hint = f"還沒說（上次是星期{db.WEEKDAYS[wd]}）"
    d = t + timedelta(days=1)
    while len(days) < 4:
        if d not in days:
            days.append(d)
        d += timedelta(days=1)
    return [(x.isoformat(), db.fmt_date(x)) for x in days], hint


def send_confirmation(draft_id: int, allow_approved: bool = False) -> int:
    draft = db.q1("SELECT * FROM drafts WHERE id=?", (draft_id,))
    lines = lines_of(draft_id)
    if draft["status"] == "已作廢" or (draft["status"] == "已核准" and not allow_approved):
        raise WorkflowError("草稿已核准或已作廢")
    if not active(lines):
        raise WorkflowError("草稿沒有品項")
    payload = build_confirmation(draft, lines)
    plain = payload["title"] + "\n" + "\n".join(f"{i}. {r['text']}" for i, r in enumerate(payload["rows"], 1))
    mid = pipeline.send_out(draft["customer_id"], "flex", plain, payload, draft_id)
    hours = float(db.get_setting("confirm_wait_hours") or 2)
    ts = db.now_iso()
    with db.tx() as c:
        c.execute("UPDATE confirmations SET status='superseded' WHERE draft_id=? AND status='sent'", (draft_id,))
        c.execute("INSERT INTO confirmations(draft_id,version,message_id,sent_at,deadline,status) "
                  "VALUES (?,?,?,?,?, 'sent')", (draft_id, draft["version"], mid, ts, db.add_hours(ts, hours)))
        if draft["status"] not in ("客戶已確認", "已核准"):
            c.execute("UPDATE drafts SET status='已送確認', updated_at=? WHERE id=?", (ts, draft_id))
    return mid


def check_timeouts() -> None:
    now = db.now_iso()
    for r in db.q("SELECT c.*, d.customer_id, d.status AS dstatus FROM confirmations c JOIN drafts d ON d.id=c.draft_id "
                  "WHERE c.status='sent' AND c.deadline < ?", (now,)):
        if r["dstatus"] == "已送確認":
            cust = db.q1("SELECT name FROM customers WHERE id=?", (r["customer_id"],))
            notify.notify(f"draft:{r['draft_id']}:timeout", "等待客戶回覆逾時", "提醒",
                          f"{cust['name']} 還沒回覆確認訊息", f"確認訊息在 {r['sent_at'][5:16]} 送出，已超過等候時間。"
                          "可以自己問過客戶後填好答案再核准。", f"/drafts/{r['draft_id']}")
        with db.tx() as c:
            c.execute("UPDATE confirmations SET status='timeout' WHERE id=?", (r["id"],))


# ---------- customer replies (postback) ----------

def handle_postback(token: str, customer_id: str) -> str:
    p = tokens.verify(token)
    if p is None:
        return "這個按鈕無效。"
    if p.get("c") != customer_id:
        return "這個按鈕不是給您的。"
    a = p.get("a")
    if a in ("voice_ok", "voice_no"):
        msg = db.q1("SELECT * FROM messages WHERE id=?", (p["m"],))
        if not tokens.use_once(token):
            return "這個選項已經處理過了。"
        if a == "voice_ok":
            with db.tx() as c:
                c.execute("UPDATE messages SET voice_status='confirmed' WHERE id=?", (msg["id"],))
            reply = "謝謝您確認！"
        else:
            with db.tx() as c:
                c.execute("UPDATE messages SET voice_status='rejected' WHERE id=?", (msg["id"],))
            cust = db.q1("SELECT name FROM customers WHERE id=?", (customer_id,))
            link = f"/drafts/{msg['draft_id']}" if msg["draft_id"] else f"/sim?c={customer_id}"
            notify.notify(f"voice:{msg['id']}:rejected", "客戶回報訂單有誤", "需處理",
                          f"{cust['name']} 說語音辨識錯誤", f"辨識結果「{msg['transcript']}」不正確，等客戶打字更正。", link)
            reply = "不好意思！請直接打字告訴我們，謝謝。"
            if msg["state"] == "processed" and msg["draft_id"]:
                pipeline.process_now(customer_id, force=True)
        pipeline.send_out(customer_id, "text", reply)
        return reply

    draft = db.q1("SELECT * FROM drafts WHERE id=?", (p.get("d"),))
    if draft is None or draft["status"] == "已作廢" or draft["version"] != p.get("v"):
        reply = "訂單內容已經更新，請以最新的確認訊息為準。"
        pipeline.send_out(customer_id, "text", reply)
        return reply
    if not tokens.use_once(token):
        return "這個選項已經處理過了。"
    lines = lines_of(draft["id"])
    approved = draft["status"] == "已核准"
    if a == "date":
        if approved:
            reply = "訂單已經成立了，要改日期請在「我的訂單」申請改期。"
        else:
            with db.tx() as c:
                c.execute("UPDATE drafts SET pickup_date=?, pickup_issue=NULL, pickup_suggested=0, updated_at=? WHERE id=?",
                          (p.get("t"), db.now_iso(), draft["id"]))
            reply = f"收到：{db.fmt_date(p.get('t'))}。"
            if not open_questions(lines):
                reply += "\n都選好了，確認無誤請按「送出訂單」。"
        pipeline.send_out(customer_id, "text", reply)
        return reply
    if a in ("pick", "drop"):
        if approved:
            reply = "訂單已經成立了，如果要修改請直接打字告訴我們。"
        else:
            ln = next((x for x in lines if x["id"] == p.get("l")), None)
            cat = Catalog()
            if a == "pick":
                extract.reapply(ln, p.get("p"), cat, customer_id)
                ln["answered_by"] = "customer"
                prod = cat.product(p.get("p"))
                reply = f"收到：{prod['name']}（{extract.short_supplier(prod['supplier'])}）"
            else:
                ln["removed"], ln["answered_by"] = 1, "customer"
                reply = f"好的，「{ln['product_text']}」這一項先不訂。"
            with db.tx() as c:
                _save_line(c, ln)
            lines = lines_of(draft["id"])
            fresh = db.q1("SELECT pickup_date FROM drafts WHERE id=?", (draft["id"],))
            if not open_questions(lines) and fresh["pickup_date"]:
                reply += "\n都選好了，確認無誤請按「送出訂單」。"
        pipeline.send_out(customer_id, "text", reply)
        return reply
    if a == "ok":
        left = len(open_questions(lines))
        fresh = db.q1("SELECT pickup_date FROM drafts WHERE id=?", (draft["id"],))
        left += 0 if fresh["pickup_date"] else 1
        if approved:
            reply = "訂單已經成立了，謝謝您！"
        elif left:
            reply = f"還有 {left} 項需要您選擇喔（也可以打開「查看／修改草稿」填寫）。"
        else:
            customer_confirmed(draft["id"])
            reply = "已送出！何小姐確認後會通知您訂單成立。"
        pipeline.send_out(customer_id, "text", reply)
        return reply
    if a == "modify":
        cust = db.q1("SELECT name FROM customers WHERE id=?", (customer_id,))
        with db.tx() as c:
            if not approved:
                c.execute("UPDATE drafts SET status='客戶要修改', updated_at=? WHERE id=?", (db.now_iso(), draft["id"]))
        target = f"訂單 {draft['order_id']}" if approved else "草稿"
        notify.notify(f"draft:{draft['id']}:modify", "客戶回報訂單有誤", "需處理", f"{cust['name']} 要修改{target}",
                      "客戶按了「我要修改」，等客戶打字說明。", f"/drafts/{draft['id']}")
        reply = "好的，請直接打字告訴我們要修改的地方。"
        pipeline.send_out(customer_id, "text", reply)
        return reply
    return "不認得的按鈕。"


def record_typo_suggestions(lines: list[dict]) -> int:
    """客戶送出時，把被更正過的寫法累積成修正建議（店方決議 2026/12/4）：不記客戶，只記寫法、品名、次數。
    相同、簡稱、已在常見錯字表上的不記；有沒有歧義留到何小姐看建議時再檢查。"""
    hints = {r["written"]: r["product_name"] for r in db.q("SELECT * FROM typo_hints")}
    ts, n = db.now_iso(), 0
    with db.tx() as c:
        for ln in active(lines):
            name = ln["product_name"]
            if not name or ln["level"] < 2 or {"跟上次一樣", "素三牲組數"} & set(ln["flags"]):
                continue
            w = clean(ln["product_text"])
            if not w or w == clean(name) or hints.get(w) == name:
                continue
            c.execute("INSERT INTO typo_suggestions(written,product_name,count,first_seen,last_seen,example,status) "
                      "VALUES (?,?,1,?,?,?,'待處理') ON CONFLICT(written,product_name) DO UPDATE SET count=count+1, "
                      "last_seen=excluded.last_seen, example=excluded.example, "
                      "status=CASE WHEN status='已忽略' THEN '已忽略' ELSE '待處理' END",
                      (w, name, ts, ts, ln["evidence_quote"] or ln["product_text"]))
            n += 1
    return n


def customer_confirmed(draft_id: int) -> None:
    draft = db.q1("SELECT * FROM drafts WHERE id=?", (draft_id,))
    lines = lines_of(draft_id)
    ts = db.now_iso()
    with db.tx() as c:
        if draft["status"] != "已核准":
            c.execute("UPDATE drafts SET status='客戶已確認', submitted_at=?, edited_by_store=0, updated_at=? WHERE id=?",
                      (ts, ts, draft_id))
        c.execute("UPDATE confirmations SET status='answered' WHERE draft_id=? AND status IN ('sent','timeout')",
                  (draft_id,))
    record_typo_suggestions(lines)
    cust = db.q1("SELECT name FROM customers WHERE id=?", (draft["customer_id"],))
    notify.resolve(f"draft:{draft_id}:timeout")
    body = "客戶已補齊並送出訂單。"
    if draft["status"] == "已核准":
        notify.notify(f"draft:{draft_id}:confirmed", "客戶已確認", "資訊", f"{cust['name']} 確認了訂單 {draft['order_id']}",
                      body, f"/drafts/{draft_id}")
    else:
        notify.resolve(f"draft:{draft_id}:new")
        notify.notify(f"draft:{draft_id}:confirmed", "客戶已送出訂單", "需處理", f"{cust['name']} 已送出訂單，請確認",
                      body, f"/drafts/{draft_id}")


# ---------- store edits ----------

def _resync(draft_id: int) -> None:
    """何小姐改了還在等客戶的草稿 → 把最新草稿傳給客戶（舊卡片按鈕失效）。客戶已送出的不再打擾，核准時一起通知。"""
    d = db.q1("SELECT status FROM drafts WHERE id=?", (draft_id,))
    if d and d["status"] in ("已送確認", "客戶要修改", "待確認"):
        try:
            send_confirmation(draft_id)
        except WorkflowError:
            pass


def edit_line(draft_id: int, line_id: int, *, product_id: str | None, qty: int | None, unit_text: str | None,
              remove: bool = False, restore: bool = False) -> None:
    draft = db.q1("SELECT * FROM drafts WHERE id=?", (draft_id,))
    if draft["status"] in ("已核准", "已作廢"):
        raise WorkflowError("草稿已核准或已作廢，不能修改")
    ln = next(x for x in lines_of(draft_id) if x["id"] == line_id)
    cat = Catalog()
    if remove:
        ln["removed"], ln["answered_by"] = 1, "store"
    elif restore:
        ln["removed"] = 0
    else:
        if qty is not None:
            ln["qty"] = qty
        ln["unit_text"] = unit_text or None
        old_pid = ln["product_id"]
        extract.reapply(ln, product_id or old_pid, cat, draft["customer_id"])
        if product_id and product_id != old_pid:
            ln["answered_by"] = "store"
    with db.tx() as c:
        _save_line(c, ln)
        _bump(c, draft_id)
    _resync(draft_id)


def add_line(draft_id: int, product_id: str, qty: int, unit_text: str | None) -> None:
    draft = db.q1("SELECT * FROM drafts WHERE id=?", (draft_id,))
    cat = Catalog()
    p = cat.product(product_id)
    ln = {"product_text": p["name"], "product_name": p["name"], "qty": qty, "unit_text": unit_text or None,
          "issues": [], "flags": ["何小姐新增"]}
    extract.reapply(ln, product_id, cat, draft["customer_id"])
    seq = (db.q1("SELECT MAX(seq) AS m FROM draft_lines WHERE draft_id=?", (draft_id,))["m"] or 0) + 1
    with db.tx() as c:
        c.execute("INSERT INTO draft_lines(draft_id,seq,product_text,product_name,product_id,level,level_reason,candidates,"
                  "supplier_options,needs_supplier,qty,unit_text,qty_base,unit,flags,evidence_quote,issues,answered_by) "
                  "VALUES (?,?,?,?,?,0,'何小姐新增',?,?,0,?,?,?,?,?,'',?, 'store')",
                  (draft_id, seq, p["name"], p["name"], product_id, "[]", db.jdump(ln["supplier_options"]), qty,
                   ln["unit_text"], ln["qty_base"], ln["unit"], db.jdump(ln["flags"]), db.jdump(ln["issues"])))
        _bump(c, draft_id)
    _resync(draft_id)


def set_pickup(draft_id: int, iso: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE drafts SET pickup_date=?, pickup_issue=NULL, pickup_suggested=0 WHERE id=?", (iso, draft_id))
        _bump(c, draft_id)
    _resync(draft_id)


def set_discount(draft_id: int, discount: str, reason: str) -> None:
    """折讓和核准分開：先記在草稿上，核准時套用（價錢由店家決定，規格書 6.4）。"""
    discount = (discount or "").strip()
    if discount:
        try:
            float(discount[:-1] if discount.endswith("%") else discount)
        except ValueError:
            raise WorkflowError("折讓請填金額（例 100）或百分比（例 10%）") from None
        if not reason.strip():
            raise WorkflowError("輸入折讓時原因必填（規格書 6.4）")
    with db.tx() as c:
        c.execute("UPDATE drafts SET discount=?, discount_reason=?, updated_at=? WHERE id=?",
                  (discount or None, reason.strip() or None, db.now_iso(), draft_id))


# ---------- customer edits (customer draft page, spec 6.8) ----------

def _customer_changed(draft_id: int, what: str) -> None:
    d = db.q1("SELECT * FROM drafts WHERE id=?", (draft_id,))
    with db.tx() as c:
        c.execute("UPDATE drafts SET version=version+1, updated_at=?" +
                  (", status='已送確認'" if d["status"] in (SUBMITTED, "待確認", "客戶要修改") else "") +
                  " WHERE id=?", (db.now_iso(), draft_id))
    cust = db.q1("SELECT name FROM customers WHERE id=?", (d["customer_id"],))
    notify.notify(f"draft:{draft_id}:custedit", "客戶修改草稿", "資訊", f"{cust['name']} 在草稿頁修改：{what}",
                  "客戶修改後要再按「送出訂單」。", f"/drafts/{draft_id}")


def _customer_draft(draft_id: int, customer_id: str) -> dict:
    d = db.q1("SELECT * FROM drafts WHERE id=? AND customer_id=?", (draft_id, customer_id))
    if d is None:
        raise WorkflowError("找不到這張草稿")
    if d["status"] in ("已核准", "已作廢"):
        raise WorkflowError("訂單已經成立或取消，不能再改草稿；要改期請用「申請改期」")
    return d


def customer_edit_line(draft_id: int, customer_id: str, line_id: int, *, qty: int | None = None,
                       product_id: str | None = None, remove: bool = False) -> None:
    _customer_draft(draft_id, customer_id)
    ln = next(x for x in lines_of(draft_id) if x["id"] == line_id)
    cat = Catalog()
    if remove:
        ln["removed"], ln["answered_by"] = 1, "customer"
        what = f"移除「{ln['product_name'] or ln['product_text']}」"
    else:
        if qty is not None:
            ln["qty"] = qty
        if product_id and product_id != ln["product_id"]:
            extract.reapply(ln, product_id, cat, customer_id)
            ln["answered_by"] = "customer"
        elif qty is not None and ln["product_id"]:
            extract.reapply(ln, ln["product_id"], cat, customer_id)
        what = f"{ln['product_name'] or ln['product_text']} {ln['qty']}"
    with db.tx() as c:
        _save_line(c, ln)
    _customer_changed(draft_id, what)


def customer_add_line(draft_id: int, customer_id: str, product_id: str, qty: int) -> None:
    _customer_draft(draft_id, customer_id)
    cat = Catalog()
    p = cat.product(product_id)
    ln = {"product_text": p["name"], "product_name": p["name"], "qty": qty, "unit_text": None, "issues": [], "flags": ["客戶新增"]}
    extract.reapply(ln, product_id, cat, customer_id)
    seq = (db.q1("SELECT MAX(seq) AS m FROM draft_lines WHERE draft_id=?", (draft_id,))["m"] or 0) + 1
    with db.tx() as c:
        c.execute("INSERT INTO draft_lines(draft_id,seq,product_text,product_name,product_id,level,level_reason,candidates,"
                  "supplier_options,needs_supplier,qty,unit_text,qty_base,unit,flags,evidence_quote,issues,answered_by) "
                  "VALUES (?,?,?,?,?,0,'客戶在草稿頁新增',?,?,0,?,?,?,?,?,'',?, 'customer')",
                  (draft_id, seq, p["name"], p["name"], product_id, "[]", db.jdump(ln["supplier_options"]), qty,
                   None, ln["qty_base"], ln["unit"], db.jdump(ln["flags"]), db.jdump(ln["issues"])))
    _customer_changed(draft_id, f"新增 {p['name']} {qty}")


def customer_set_pickup(draft_id: int, customer_id: str, iso: str) -> None:
    _customer_draft(draft_id, customer_id)
    with db.tx() as c:
        c.execute("UPDATE drafts SET pickup_date=?, pickup_issue=NULL, pickup_suggested=0 WHERE id=?", (iso, draft_id))
    _customer_changed(draft_id, f"取貨日 {db.fmt_date(iso)}")


def customer_submit(draft_id: int, customer_id: str) -> None:
    d = _customer_draft(draft_id, customer_id)
    lines = lines_of(draft_id)
    left = [f"「{ln['product_text']}」" for ln in open_questions(lines)]
    if not d["pickup_date"]:
        left.append("取貨日")
    if not active(lines):
        raise WorkflowError("草稿沒有品項")
    if left:
        raise WorkflowError("還有這些要選：" + "、".join(left))
    customer_confirmed(draft_id)
    pipeline.send_out(customer_id, "text", "已送出！何小姐確認後會通知您訂單成立。")


def void(draft_id: int) -> None:
    with db.tx() as c:
        c.execute("UPDATE drafts SET status='已作廢', updated_at=? WHERE id=?", (db.now_iso(), draft_id))
    notify.resolve_prefix(f"draft:{draft_id}:")


# ---------- approval (spec 6.3) ----------

def next_order_id(retail: bool = False) -> str:
    prefix = f"{'R' if retail else 'W'}{db.today():%Y%m}-"
    rows = db.q("SELECT id FROM orders WHERE id LIKE ?", (prefix + "%",))
    n = max([int(r["id"].split("-")[1]) for r in rows] or [0]) + 1
    return f"{prefix}{n:03d}"


def _demand(c, product_id: str, day: str, exclude: str | None = None) -> int:
    r = c.execute("SELECT COALESCE(SUM(l.qty),0) FROM order_lines l JOIN orders o ON o.id=l.order_id "
                  "WHERE l.product_id=? AND o.pickup_date=? AND o.status NOT IN ('已取消') AND o.id IS NOT ?",
                  (product_id, day, exclude)).fetchone()
    return r[0]


def approve(draft_id: int, merge_into_parent: bool = False, send_summary: bool = True, discount: str = "",
            discount_reason: str = "") -> tuple[str, int]:
    draft = db.q1("SELECT * FROM drafts WHERE id=?", (draft_id,))
    lines = lines_of(draft_id)
    bl = blockers(draft, lines)
    if bl:
        raise WorkflowError("；".join(bl))
    discount = (discount or draft.get("discount") or "").strip()
    discount_reason = discount_reason or draft.get("discount_reason") or ""
    if discount and not discount_reason.strip():
        raise WorkflowError("輸入折讓時原因必填（規格書 6.4）")
    cat = Catalog()
    cust = cat.customers[draft["customer_id"]]
    retail = cust["type"] == "零售"
    act = active(lines)
    day = draft["pickup_date"]
    changes = []
    ts = db.now_iso()
    with db.tx() as c:
        if merge_into_parent and draft["parent_order_id"]:
            oid = draft["parent_order_id"]
            c.execute("UPDATE orders SET version=version+1 WHERE id=?", (oid,))
            day = c.execute("SELECT pickup_date FROM orders WHERE id=?", (oid,)).fetchone()[0]
            did = f"追加草稿併入訂單 {oid}（新版本）"
        else:
            oid = next_order_id(retail)
            c.execute("INSERT INTO orders(id,customer_id,order_date,pickup_date,delivery,status,source,draft_id,created_at)"
                      " VALUES (?,?,?,?,?,?,?,?,?)",
                      (oid, cust["id"], db.today().isoformat(), day, cust["delivery"], "已成立",
                       "LINE" if draft["source"] == "line" else "表單", draft_id, ts))
            did = f"訂單 {oid} 成立：{cust['name']}，{db.fmt_date(day)}{cust['delivery']}，共 {len(act)} 項"
        subtotal = 0.0
        for ln in act:
            before = _demand(c, ln["product_id"], day)
            price = cat.product(ln["product_id"])["retail" if retail else "wholesale"] or 0
            subtotal += price * ln["qty_base"]
            c.execute("INSERT INTO order_lines(order_id,product_id,qty,unit,price) VALUES (?,?,?,?,?)",
                      (oid, ln["product_id"], ln["qty_base"], ln["unit"], price))
            p = cat.product(ln["product_id"])
            if retail:
                changes.append(f"{p['name']}（{extract.short_supplier(p['supplier'])}，{p['id']}）保留 {ln['qty_base']} "
                               f"{ln['unit']} 到 {db.fmt_date(day)}（零售預訂：不另加需求）")
            else:
                changes.append(f"{db.fmt_date(day)} {p['name']}（{extract.short_supplier(p['supplier'])}，{p['id']}）"
                               f"批發需求：{before} → {before + ln['qty_base']} {ln['unit']}")
        if discount:
            amt = subtotal * float(discount[:-1]) / 100 if discount.endswith("%") else float(discount)
            c.execute("UPDATE orders SET discount=COALESCE(discount,0)+?, discount_reason=? WHERE id=?",
                      (amt, discount_reason, oid))
            changes.append(f"折讓 NT${amt:,.0f}（{discount_reason}），應收 NT${subtotal - amt:,.0f}")
        c.execute("UPDATE drafts SET status='已核准', order_id=?, updated_at=? WHERE id=?", (oid, ts, draft_id))
    closed = notify.resolve_prefix(f"draft:{draft_id}:")
    effects = [f"結案通知 {closed} 則" if closed else "沒有要結案的通知",
               "零售預訂：貨先保留，客人來拿時在門市 POS 結帳；需求仍以零售日均計算" if retail else
               "這張單的數量已加進取貨日當天的需求；補貨建議與冷凍庫占用已重算（看「補貨建議」「冷凍庫」）"]
    if send_summary:
        summary = "\n".join(f"{i}. {cat.product(ln['product_id'])['name']}"
                            f"（{extract.short_supplier(cat.product(ln['product_id'])['supplier'])}）"
                            f" {ln['qty_base']} {ln['unit']}" for i, ln in enumerate(act, 1))
        edited = bool(draft["edited_by_store"])
        pipeline.send_out(cust["id"], "text", f"您的訂單 {oid} 已成立（{db.fmt_date(day)}）：\n{summary}\n"
                          + ("內容有經過何小姐調整，如有問題請直接回覆。" if edited else "謝謝您！"))
        effects.append("已通知客戶訂單成立" + ("（含何小姐修改的內容）" if edited else ""))
    card = notify.action_card("核准訂單", did, changes, effects)
    return oid, card


# ---------- form (spec 6.2) ----------

def create_form_draft(customer_id: str, items: list[tuple[str, int]], pickup_iso: str | None) -> int:
    cat = Catalog()
    ts = db.now_iso()
    with db.tx() as c:
        cur = c.execute("INSERT INTO drafts(customer_id,version,status,source,ai_status,pickup_date,notes,created_at,updated_at)"
                        " VALUES (?,1,'客戶已確認','form','form',?,?,?,?)",
                        (customer_id, pickup_iso, db.jdump(["客戶從手機表單送出，品項都是從主檔選的，不經過 AI"]), ts, ts))
        c.execute("UPDATE drafts SET submitted_at=? WHERE id=?", (ts, cur.lastrowid))
        did = cur.lastrowid
        for i, (pid, qty) in enumerate(items, 1):
            p = cat.product(pid)
            c.execute("INSERT INTO draft_lines(draft_id,seq,product_text,product_name,product_id,level,level_reason,"
                      "candidates,supplier_options,needs_supplier,qty,unit_text,qty_base,unit,flags,evidence_quote,issues)"
                      " VALUES (?,?,?,?,?,0,'客戶從表單選取','[]','[]',0,?,?,?,?,'[]','','[]')",
                      (did, i, p["name"], p["name"], pid, qty, p["unit"], qty, p["unit"]))
    cust = cat.customers[customer_id]
    notify.notify(f"draft:{did}:confirmed", "客戶已送出訂單", "需處理", f"{cust['name']} 從表單送出訂單，請確認",
                  f"{len(items)} 項，取貨日 {db.fmt_date(pickup_iso)}。", f"/drafts/{did}")
    return did


def fmt_ts(iso: str | None) -> str:
    if not iso:
        return ""
    d = datetime.fromisoformat(iso)
    return f"{d.month}/{d.day} {d:%H:%M}"
