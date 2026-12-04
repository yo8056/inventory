"""Message inbox → (voice: STT + echo) → debounce → LLM → checks → draft (local plan ch.3)."""
from __future__ import annotations

import threading
import traceback
from pathlib import Path

from .. import db, notify
from . import extract, llm, stt, tokens
from .catalog import Catalog

ORDER_INTENTS = {"下單", "補單", "改單"}
OPEN_STATUSES = ("整理中", "待確認", "已送確認", "客戶已確認", "客戶要修改")

_timers: dict[str, threading.Timer] = {}
_busy: set[str] = set()
_lock = threading.Lock()


def is_busy(customer_id: str) -> bool:
    return customer_id in _busy or customer_id in _timers


def pending_seconds(customer_id: str) -> bool:
    return customer_id in _timers


# ---------- outbound (store → customer) ----------

def send_out(customer_id: str, kind: str, text: str, payload: dict | None = None,
             draft_id: int | None = None) -> int:
    with db.tx() as c:
        cur = c.execute("INSERT INTO messages(customer_id,direction,source,kind,text,payload,draft_id,state,created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (customer_id, "out", "system", kind, text, db.jdump(payload) if payload else None,
                         draft_id, "processed", db.now_iso()))
        mid = cur.lastrowid
    from .. import line   # 綁了 LINE 的客戶同步送到 LINE；沒設定金鑰時什麼都不做
    try:
        line.deliver(mid, customer_id, kind, text, payload)
    except Exception:  # noqa: BLE001 - LINE 失敗不影響本機流程（deliver 自己會記錄與通知）
        traceback.print_exc()
    return mid


# ---------- inbound ----------

def receive(customer_id: str, kind: str, text: str | None = None, *, source: str = "simulator",
            created_at: str | None = None, audio_path: str | None = None, manual_transcript: str | None = None,
            ext_id: str | None = None, schedule_now: bool = True) -> int | None:
    state = "stt" if kind == "voice" else "new"
    with db.tx() as c:
        if ext_id and c.execute("SELECT 1 FROM messages WHERE ext_id=?", (ext_id,)).fetchone():
            return None  # same message received twice
        cur = c.execute("INSERT INTO messages(customer_id,direction,source,ext_id,kind,text,audio_path,state,created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (customer_id, "in", source, ext_id, kind, text, audio_path, state,
                         created_at or db.now_iso()))
        mid = cur.lastrowid
    if kind == "voice":
        threading.Thread(target=_voice_worker, args=(mid, manual_transcript), daemon=True).start()
    elif schedule_now:
        schedule(customer_id)
    return mid


def _voice_worker(mid: int, manual: str | None) -> None:
    msg = db.q1("SELECT * FROM messages WHERE id=?", (mid,))
    names = [p["name"] for p in db.q("SELECT DISTINCT name FROM products WHERE active=1")]
    try:
        text, conf, segs = stt.transcribe(Path(msg["audio_path"]) if msg["audio_path"] else Path("/nonexistent"),
                                          manual, names)
    except Exception as e:  # STT failure → tell the customer and the owner (spec 6.7)
        with db.tx() as c:
            c.execute("UPDATE messages SET voice_status='failed', state='processed', intent='其他' WHERE id=?", (mid,))
        send_out(msg["customer_id"], "text", "語音聽不清楚，麻煩打字告訴我們，謝謝！")
        cust = db.q1("SELECT name FROM customers WHERE id=?", (msg["customer_id"],))
        notify.notify(f"voice:{mid}:failed", "語音無法辨識", "提醒", f"{cust['name']} 的語音無法辨識",
                      f"原因：{e}。已請客戶改用打字。", f"/sim?c={msg['customer_id']}")
        return
    threshold = 0.6
    shown = "".join(s["text"] + ("（？）" if s["confidence"] < threshold else "") for s in segs)
    with db.tx() as c:
        c.execute("UPDATE messages SET transcript=?, stt_confidence=?, stt_segments=?, voice_status='pending', "
                  "state='new' WHERE id=?", (text, conf, db.jdump(segs), mid))
    cid = msg["customer_id"]
    payload = {"type": "voice_echo", "msg_id": mid, "text": shown,
               "buttons": [{"label": "正確", "token": tokens.sign({"a": "voice_ok", "m": mid, "c": cid})},
                           {"label": "不正確", "token": tokens.sign({"a": "voice_no", "m": mid, "c": cid})}]}
    send_out(cid, "flex", f"收到您的語音，我們聽到的是：『{shown}』", payload)
    schedule(cid)


# ---------- debounce ----------

def schedule(customer_id: str, delay: float | None = None) -> None:
    if delay is None:
        delay = float(db.get_setting("intake_debounce_sec") or 20)
    with _lock:
        t = _timers.pop(customer_id, None)
        if t:
            t.cancel()
        t = threading.Timer(delay, _run, args=(customer_id, False))
        t.daemon = True
        _timers[customer_id] = t
        t.start()


def process_now(customer_id: str, force: bool = False) -> None:
    with _lock:
        t = _timers.pop(customer_id, None)
        if t:
            t.cancel()
    threading.Thread(target=_run, args=(customer_id, force, True), daemon=True).start()


def _run(customer_id: str, force: bool, manual: bool = False) -> None:
    with _lock:
        if not manual:
            _timers.pop(customer_id, None)
        if customer_id in _busy:
            # someone is already organising this customer's messages; try again shortly
            t = threading.Timer(3, _run, args=(customer_id, force))
            t.daemon = True
            _timers[customer_id] = t
            t.start()
            return
        _busy.add(customer_id)
    try:
        process(customer_id, force)
    except Exception:
        traceback.print_exc()
    finally:
        with _lock:
            _busy.discard(customer_id)


def open_draft(customer_id: str) -> dict | None:
    return db.q1(f"SELECT * FROM drafts WHERE customer_id=? AND status IN ({','.join('?' * len(OPEN_STATUSES))}) "
                 "ORDER BY id DESC LIMIT 1", (customer_id, *OPEN_STATUSES))


def _llm_text(m: dict) -> str:
    if m["kind"] == "voice":
        return m["transcript"] or ""
    if m["kind"] == "sticker":
        return "[貼圖]"
    if m["kind"] == "photo":
        return "[照片]"
    return m["text"] or ""


def process(customer_id: str, force: bool = False) -> int | None:
    draft = open_draft(customer_id)
    new_msgs = db.q("SELECT * FROM messages WHERE customer_id=? AND direction='in' AND state='new' "
                    "ORDER BY created_at, id", (customer_id,))
    if not new_msgs and not force:
        return None
    seg = []
    if draft:
        seg = db.q("SELECT * FROM messages WHERE draft_id=? AND direction='in' ORDER BY created_at, id", (draft["id"],))
    seg_ids = {m["id"] for m in seg}
    seg += [m for m in new_msgs if m["id"] not in seg_ids]
    if not seg:
        return None
    for m in seg:
        m["llm_text"] = _llm_text(m)
    usable = [m for m in seg if m["voice_status"] != "rejected"]  # customer said the transcript was wrong
    msgs = {m["id"]: m for m in usable}

    cat = Catalog()
    customer = db.q1("SELECT * FROM customers WHERE id=?", (customer_id,))
    usual = {"冷凍品": customer["usual_frozen"] or "無", "豆製品": customer["usual_soy"] or "無",
             "素三牲": customer["usual_sanseng"] or "無"}
    prev_lines = []
    if draft:
        prev_lines = [dict(r, flags=db.jload(r["flags"], []), issues=db.jload(r["issues"], []))
                      for r in db.q("SELECT * FROM draft_lines WHERE draft_id=?", (draft["id"],))]

    ai_error = None
    try:
        result, provider = llm.extract(customer, usual, usable, cat.names, cat, draft["id"] if draft else None)
    except llm.LLMError as e:
        ai_error, provider = str(e), db.get_setting("llm_provider")
        result = {"messages": [], "items": [], "pickup_text": None, "pickup_msg_id": None,
                  "repeat_last": None, "price_requests": []}
    built = extract.build(result, msgs, customer_id, cat, prev_lines)
    intents = built["intents"]
    has_order = bool(built["lines"]) or any(intents.get(m["id"]) in ORDER_INTENTS for m in new_msgs)
    ts = db.now_iso()

    if not draft and not has_order and not ai_error:
        with db.tx() as c:
            for m in seg:
                c.execute("UPDATE messages SET state='processed', intent=? WHERE id=?",
                          (intents.get(m["id"], "閒聊" if m["voice_status"] != "rejected" else "其他"), m["id"]))
        _side_notifications(customer, seg, intents, built["suspicious"], None)
        return None

    notes = list(built["notes"])
    if ai_error:
        notes.insert(0, f"AI 未整理：{ai_error}。請依左側原文手動建單。")
    ai_status = "failed" if ai_error else ("mock" if provider == "mock" else "ok")
    with db.tx() as c:
        if draft is None:
            parent = c.execute("SELECT id FROM orders WHERE customer_id=? AND source='LINE' AND pickup_date>=? "
                               "ORDER BY pickup_date LIMIT 1", (customer_id, db.today().isoformat())).fetchone()
            cur = c.execute("INSERT INTO drafts(customer_id,version,status,source,ai_status,pickup_text,pickup_date,"
                            "pickup_issue,pickup_suggested,parent_order_id,notes,created_at,updated_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (customer_id, 1, "待確認", "line", ai_status, built["pickup_text"], built["pickup_date"],
                             built["pickup_issue"], int(built["pickup_suggested"]), parent["id"] if parent else None,
                             db.jdump(notes), ts, ts))
            draft_id = cur.lastrowid
        else:
            draft_id = draft["id"]
            keep_old = not built["pickup_text"] and draft["pickup_date"] and not draft["pickup_suggested"]
            c.execute("UPDATE drafts SET version=version+1, status='待確認', ai_status=?, pickup_text=?, pickup_date=?,"
                      " pickup_issue=?, pickup_suggested=?, notes=?, updated_at=? WHERE id=?",
                      (ai_status, built["pickup_text"] or draft["pickup_text"],
                       draft["pickup_date"] if keep_old else (built["pickup_date"] or draft["pickup_date"]),
                       draft["pickup_issue"] if keep_old else built["pickup_issue"],
                       0 if keep_old else int(built["pickup_suggested"]), db.jdump(notes), ts, draft_id))
            c.execute("DELETE FROM draft_lines WHERE draft_id=?", (draft_id,))
        for i, ln in enumerate(built["lines"], 1):
            c.execute("INSERT INTO draft_lines(draft_id,seq,product_text,ai_product_name,product_name,product_id,level,"
                      "level_reason,candidates,supplier_options,needs_supplier,qty,unit_text,qty_base,unit,flags,"
                      "evidence_msg_id,evidence_quote,issues,answered_by,removed) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (draft_id, i, ln["product_text"], ln.get("ai_product_name"), ln.get("product_name"),
                       ln.get("product_id"), ln["level"], ln.get("level_reason"), db.jdump(ln.get("candidates", [])),
                       db.jdump(ln.get("supplier_options", [])), ln.get("needs_supplier", 0), ln["qty"],
                       ln.get("unit_text"), ln.get("qty_base"), ln.get("unit"), db.jdump(ln.get("flags", [])),
                       ln["evidence_msg_id"], ln["evidence_quote"], db.jdump(ln.get("issues", [])),
                       ln.get("answered_by"), ln.get("removed", 0)))
        for m in seg:
            c.execute("UPDATE messages SET state='processed', draft_id=?, intent=? WHERE id=?",
                      (draft_id, intents.get(m["id"], m["intent"] or ("其他" if m["voice_status"] == "rejected" else "閒聊")),
                       m["id"]))

    lines = built["lines"]
    asks = sum(1 for ln in lines if not ln.get("product_id"))
    fixes = sum(1 for ln in lines if ln["level"] in (1, 2))
    sent = False
    if lines and not ai_error:
        # 店方決議：必要項目由 AI 和客戶補齊 → 整理完立刻把草稿傳給客戶（不用何小姐先按）
        from . import workflow
        try:
            workflow.send_confirmation(draft_id)
            sent = True
        except workflow.WorkflowError:
            pass
    if sent:
        body = (f"{len(lines)} 項；{fixes} 項錯字已更正、{asks} 項在問客戶" + ("、取貨日在問客戶" if not built["pickup_date"] else "")
                + "。草稿已傳給客戶，客戶送出後會再通知您。")
        notify.notify(f"draft:{draft_id}:new", "AI 正在和客戶確認", "資訊", f"{customer['name']} 的訂單草稿：AI 正在和客戶確認",
                      body, f"/drafts/{draft_id}")
    else:
        body = "AI 沒有整理出品項，請看原文。" if not lines else "AI 整理失敗，請依原文處理。"
        notify.notify(f"draft:{draft_id}:new", "訂單草稿要人工處理", "需處理", f"{customer['name']} 的訊息需要您看一下",
                      body, f"/drafts/{draft_id}")
    if ai_error:
        notify.notify(f"draft:{draft_id}:ai_failed", "AI 整理失敗", "提醒", f"{customer['name']}：AI 整理失敗",
                      ai_error, f"/drafts/{draft_id}")
    else:
        notify.resolve(f"draft:{draft_id}:ai_failed")
    _side_notifications(customer, seg, intents, built["suspicious"], draft_id)
    return draft_id


def _side_notifications(customer: dict, seg: list[dict], intents: dict, suspicious: list, draft_id) -> None:
    for m in seg:
        it = intents.get(m["id"])
        if it in ("改期", "取消"):
            notify.notify(f"msg:{m['id']}:reschedule", "客戶改期", "需處理", f"{customer['name']} 要求{it}",
                          f"「{m['llm_text']}」改期要何小姐核准後才生效（規格書 6.5）。", f"/sim?c={customer['id']}")
        if m["id"] in suspicious:
            notify.notify(f"msg:{m['id']}:suspicious", "可疑訊息", "提醒", f"{customer['name']} 的訊息含可疑指令",
                          f"「{m['llm_text'][:60]}」只保留原文，系統沒有執行。",
                          f"/drafts/{draft_id}" if draft_id else f"/sim?c={customer['id']}")
