"""LINE 官方帳號（Messaging API）：webhook、好友綁定（何小姐指認，店方決議 2026/12/4）、收發訊息。

流程：
- 客戶加好友 → 記下 LINE 代號與顯示名稱，先當零售客人，通知何小姐「是哪位批發客戶嗎？」。
- 何小姐在「客戶與 LINE 好友」頁選是哪一家 → 之後這個 LINE 的訊息都算那位客戶。
- 客戶傳的文字、貼圖、照片、語音照模擬器同一條路進 pipeline；按鈕（postback）交給 workflow。
- 系統要傳給客戶的訊息（pipeline.send_out）同步送到 LINE：一分鐘內有 reply token 就回覆（不計費），否則推播。
- 店家人員（何太太、何小姐）傳綁定碼綁定，晨報與通知才推得到 LINE。
沒有設定 Channel secret / access token 時，一切照舊只在本機模擬器。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
import traceback
import urllib.error
import urllib.request
from typing import Any, Callable

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import config, db, notify
from .domain import ops

router = APIRouter()
API = "https://api.line.me/v2/bot"
DATA_API = "https://api-data.line.me/v2/bot"
REPLY_TTL = 50  # reply token 要在一分鐘內用；保守一點

# 測試用：換成假的 HTTP 呼叫
http: Callable[[str, str, Any], Any] | None = None
_reply: dict[str, tuple[str, float]] = {}   # LINE 使用者 → (reply token, 收到時間)
_lock = threading.Lock()

COMMANDS = {"我的訂單": "/my", "下單表單": "/form", "跟上次一樣": "/form?repeat=1"}


# ---------- 設定 ----------

def settings() -> dict:
    return {"secret": db.get_setting("line_channel_secret").strip(),
            "token": db.get_setting("line_access_token").strip(),
            "base": db.get_setting("public_base_url").strip().rstrip("/")}


def live() -> bool:
    s = settings()
    return bool(s["secret"] and s["token"])


def absolute(path: str) -> str | None:
    base = settings()["base"]
    return f"{base}{path}" if base.startswith("https://") else None


# ---------- HTTP ----------

def call(method: str, url: str, body: Any = None, raw: bool = False) -> Any:
    if http is not None:
        return http(method, url, body)
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {settings()['token']}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            out = r.read()
    except urllib.error.HTTPError as e:
        raise LineError(f"LINE API {e.code}：{e.read().decode(errors='replace')[:300]}") from e
    except urllib.error.URLError as e:
        raise LineError(f"連不到 LINE：{e.reason}") from e
    if raw:
        return out
    return json.loads(out) if out else {}


class LineError(Exception):
    pass


def verify_signature(body: bytes, signature: str) -> bool:
    secret = settings()["secret"]
    if not secret or not signature:
        return False
    good = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(good, signature)


# ---------- 好友與綁定 ----------

def _next_retail_id(c) -> str:
    nums = [int(r[0][1:]) for r in c.execute("SELECT id FROM customers WHERE id LIKE 'R%'").fetchall() if r[0][1:].isdigit()]
    return f"R{(max(nums) if nums else 0) + 1:02d}"


def ensure_user(uid: str) -> dict:
    """第一次看到這個 LINE（加好友或第一次傳訊）：建立好友紀錄，先當零售客人，通知何小姐指認。"""
    row = db.q1("SELECT * FROM line_users WHERE user_id=?", (uid,))
    if row:
        if row["status"] != "follow":
            with db.tx() as c:
                c.execute("UPDATE line_users SET status='follow', followed_at=? WHERE user_id=?", (db.now_iso(), uid))
        return db.q1("SELECT * FROM line_users WHERE user_id=?", (uid,))
    name, pic = "LINE 好友", None
    try:
        prof = call("GET", f"{API}/profile/{uid}")
        name, pic = prof.get("displayName") or name, prof.get("pictureUrl")
    except Exception:  # noqa: BLE001 - profile is nice to have
        pass
    from .seed import RETAIL
    ts = db.now_iso()
    with db.tx() as c:
        cid = _next_retail_id(c)
        c.execute("INSERT INTO customers VALUES (?,?,?,?,?,?,?,?)", (cid, name, RETAIL, "自取", None, None, None, name))
        c.execute("INSERT INTO line_users(user_id,display_name,picture_url,status,followed_at,last_seen,customer_id) "
                  "VALUES (?,?,?,?,?,?,?)", (uid, name, pic, "follow", ts, ts, cid))
    notify.notify(f"line:new:{uid}", "新的 LINE 好友", "提醒", f"新的 LINE 好友「{name}」加入",
                  "先當零售客人。如果是批發客戶，請在客戶頁選是哪一家，之後他的訊息就算那位客戶。", "/customers#line")
    return db.q1("SELECT * FROM line_users WHERE user_id=?", (uid,))


def bind(uid: str, customer_id: str, actor: str = "何小姐") -> str:
    """何小姐指認：把這個 LINE 綁到某位客戶。原本自動建立、沒有成立訂單的零售紀錄會併過去並刪除。"""
    u = db.q1("SELECT * FROM line_users WHERE user_id=?", (uid,))
    cust = db.q1("SELECT * FROM customers WHERE id=?", (customer_id,))
    if not u or not cust:
        raise LineError("找不到這個 LINE 好友或客戶")
    old = u["customer_id"]
    with db.tx() as c:
        if old and old != customer_id:
            c.execute("UPDATE messages SET customer_id=? WHERE customer_id=?", (customer_id, old))
            c.execute("UPDATE drafts SET customer_id=? WHERE customer_id=? AND status NOT IN ('已核准','已作廢')",
                      (customer_id, old))
            leftover = c.execute("SELECT (SELECT COUNT(*) FROM orders WHERE customer_id=?) + "
                                 "(SELECT COUNT(*) FROM drafts WHERE customer_id=?) + "
                                 "(SELECT COUNT(*) FROM line_users WHERE customer_id=? AND user_id<>?)",
                                 (old, old, old, uid)).fetchone()[0]
            if not leftover and old.startswith("R"):
                c.execute("DELETE FROM customers WHERE id=? AND type='零售'", (old,))
        c.execute("UPDATE line_users SET customer_id=?, staff_name=NULL, bound_at=?, bound_by=? WHERE user_id=?",
                  (customer_id, db.now_iso(), actor, uid))
        ops.audit(c, actor, "LINE 綁定", uid, old or "", customer_id)
    notify.resolve(f"line:new:{uid}")
    return cust["name"]


def make_retail(uid: str, actor: str = "何小姐") -> str:
    """解除批發綁定：改回這個人自己的零售紀錄。"""
    u = db.q1("SELECT * FROM line_users WHERE user_id=?", (uid,))
    if not u:
        raise LineError("找不到這個 LINE 好友")
    from .seed import RETAIL
    cur = db.q1("SELECT type FROM customers WHERE id=?", (u["customer_id"] or "",))
    if cur and cur["type"] == RETAIL:
        return u["customer_id"]
    with db.tx() as c:
        cid = _next_retail_id(c)
        c.execute("INSERT INTO customers VALUES (?,?,?,?,?,?,?,?)",
                  (cid, u["display_name"], RETAIL, "自取", None, None, None, u["display_name"]))
        c.execute("UPDATE line_users SET customer_id=?, bound_at=?, bound_by=? WHERE user_id=?",
                  (cid, db.now_iso(), actor, uid))
        ops.audit(c, actor, "LINE 改成零售", uid, u["customer_id"] or "", cid)
    notify.resolve(f"line:new:{uid}")
    return cid


def _bind_staff(uid: str, code: str) -> str | None:
    row = db.q1("SELECT * FROM bindings WHERE code=?", (code.strip(),))
    if not row:
        return None
    u = ensure_user(uid)
    with db.tx() as c:
        c.execute("UPDATE bindings SET bound=1 WHERE code=?", (row["code"],))
        old = u["customer_id"]
        c.execute("UPDATE line_users SET staff_name=?, customer_id=NULL, bound_at=?, bound_by='綁定碼' WHERE user_id=?",
                  (row["name"], db.now_iso(), uid))
        if old and old.startswith("R") and not c.execute(
                "SELECT (SELECT COUNT(*) FROM orders WHERE customer_id=?)+(SELECT COUNT(*) FROM drafts WHERE customer_id=?)",
                (old, old)).fetchone()[0]:
            c.execute("DELETE FROM messages WHERE customer_id=?", (old,))
            c.execute("DELETE FROM customers WHERE id=?", (old,))
    notify.resolve(f"line:new:{uid}")
    return row["name"]


# ---------- 收訊息 ----------

def handle_events(payload: dict) -> None:
    for ev in payload.get("events", []):
        try:
            handle_event(ev)
        except Exception:  # noqa: BLE001 - one bad event must not drop the others
            traceback.print_exc()


def _remember_reply(uid: str, token: str | None) -> None:
    if token:
        with _lock:
            _reply[uid] = (token, time.monotonic())


def _take_reply(uid: str) -> str | None:
    with _lock:
        tok = _reply.pop(uid, None)
    if tok and time.monotonic() - tok[1] < REPLY_TTL:
        return tok[0]
    return None


def handle_event(ev: dict) -> None:
    uid = (ev.get("source") or {}).get("userId")
    if not uid or (ev.get("source") or {}).get("type") != "user":
        return  # 店方決議：只做一對一，不處理群組
    kind = ev.get("type")
    if kind == "unfollow":
        with db.tx() as c:
            c.execute("UPDATE line_users SET status='unfollow' WHERE user_id=?", (uid,))
        return
    _remember_reply(uid, ev.get("replyToken"))
    u = ensure_user(uid)
    with db.tx() as c:
        c.execute("UPDATE line_users SET last_seen=? WHERE user_id=?", (db.now_iso(), uid))
    if kind == "follow":
        _send_to_user(uid, [{"type": "text", "text":
                             f"歡迎加入{config.STORE_NAME}！直接傳訊息就可以訂貨，例如「明天下午拿香菇丸3包」。"
                             "我們整理好會傳草稿給您確認。"}])
        return
    if u["staff_name"]:
        if kind == "message" and (ev.get("message") or {}).get("type") == "text":
            _send_to_user(uid, [{"type": "text", "text": f"這是店家人員帳號（{u['staff_name']}），晨報與通知會推到這裡。"}])
        return
    cid = u["customer_id"]
    from .intake import pipeline, workflow
    if kind == "postback":
        data = (ev.get("postback") or {}).get("data", "")
        workflow.handle_postback(data, cid)   # 回覆經由 send_out → 用剛剛的 reply token
        return
    if kind != "message":
        return
    m = ev.get("message") or {}
    mtype, mid = m.get("type"), f"line:{m.get('id')}"
    if mtype == "text":
        text = (m.get("text") or "").strip()
        staff = _bind_staff(uid, text) if text.isdigit() and len(text) >= 4 else None
        if staff:
            _send_to_user(uid, [{"type": "text", "text": f"已綁定為店家人員：{staff}。晨報與需處理的通知會推到這裡。"}])
            return
        if text in COMMANDS:
            from .intake import tokens
            sep = "&" if "?" in COMMANDS[text] else "?"
            url = absolute(f"{COMMANDS[text]}{sep}t={tokens.customer_token(cid)}")
            reply = (f"{text}：{url}" if url else "系統還沒設定公開網址，請直接傳訊息訂貨。")
            _send_to_user(uid, [{"type": "text", "text": reply}])
            return
        pipeline.receive(cid, "text", text, source="line", ext_id=mid)
    elif mtype == "sticker":
        pipeline.receive(cid, "sticker", "[貼圖]", source="line", ext_id=mid)
    elif mtype == "image":
        pipeline.receive(cid, "photo", "[照片]", source="line", ext_id=mid)
    elif mtype == "audio":
        path = config.AUDIO_DIR / f"line_{m.get('id')}.m4a"
        try:
            path.write_bytes(call("GET", f"{DATA_API}/message/{m.get('id')}/content", raw=True))
            pipeline.receive(cid, "voice", "[語音]", source="line", ext_id=mid, audio_path=str(path))
        except Exception as e:  # noqa: BLE001
            pipeline.receive(cid, "voice", "[語音]", source="line", ext_id=mid)
            notify.notify(f"line:audio:{mid}", "語音下載失敗", "提醒", "LINE 語音下載失敗", str(e), "/notifications")
    else:
        pipeline.receive(cid, "file", f"[檔案] {mtype}", source="line", ext_id=mid)


# ---------- 送訊息 ----------

def _btn(label: str, data: str, primary: bool = False) -> dict:
    return {"type": "button", "height": "sm", "style": "primary" if primary else "secondary",
            "action": {"type": "postback", "label": label[:20], "data": data, "displayText": label[:300]}}


def to_line(kind: str, text: str, payload: dict | None) -> dict:
    """把系統的訊息（模擬器格式）轉成 LINE 訊息。"""
    if kind != "flex" or not payload:
        return {"type": "text", "text": text[:5000]}
    body: list[dict] = []
    footer: list[dict] = []
    if payload.get("type") == "confirm":
        body.append({"type": "text", "text": payload["title"], "weight": "bold", "wrap": True})
        for i, r in enumerate(payload.get("rows", []), 1):
            box = [{"type": "text", "text": (f"{i}. " if r.get("line_id") else "") + r["text"], "wrap": True, "size": "sm"}]
            if r.get("wrote"):
                box.append({"type": "text", "text": f"您寫：{r['wrote']}", "size": "xs", "color": "#888888"})
            if r.get("question"):
                box.append({"type": "text", "text": r["question"], "size": "xs", "color": "#b45309"})
                box += [_btn(o["label"], o["token"]) for o in r.get("options", [])]
            body.append({"type": "box", "layout": "vertical", "spacing": "xs", "margin": "md", "contents": box})
        if payload.get("note"):
            body.append({"type": "text", "text": payload["note"], "wrap": True, "size": "xs", "color": "#666666",
                         "margin": "md"})
        footer = [_btn(b["label"], b["token"], primary=i == 0) for i, b in enumerate(payload.get("footer", []))]
        link = payload.get("link") or {}
        url = absolute(link.get("url", "")) if link else None
        if url:
            footer.append({"type": "button", "height": "sm", "style": "link",
                           "action": {"type": "uri", "label": link["label"][:20], "uri": url}})
    else:  # voice_echo 等：文字＋按鈕
        body.append({"type": "text", "text": text, "wrap": True})
        footer = [_btn(b["label"], b["token"]) for b in payload.get("buttons", [])]
    bubble = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": body}}
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return {"type": "flex", "altText": text[:400] or "訂單草稿", "contents": bubble}


def _send_to_user(uid: str, messages: list[dict]) -> str:
    """有新的 reply token 就回覆（不計費），否則推播。回傳實際用的方式。"""
    tok = _take_reply(uid)
    if tok:
        try:
            call("POST", f"{API}/message/reply", {"replyToken": tok, "messages": messages})
            return "回覆"
        except LineError:
            pass  # token 過期 → 改推播
    call("POST", f"{API}/message/push", {"to": uid, "messages": messages})
    return "推播"


def deliver(message_id: int, customer_id: str, kind: str, text: str, payload: dict | None) -> None:
    """pipeline.send_out 之後呼叫：這位客戶綁了 LINE 就同步送出，結果記在寄件匣。"""
    if not live():
        return
    users = db.q("SELECT * FROM line_users WHERE customer_id=? AND status='follow'", (customer_id,))
    msg = to_line(kind, text, payload)
    for u in users:
        try:
            how = _send_to_user(u["user_id"], [msg])
            status, err = f"已{how}", None
        except Exception as e:  # noqa: BLE001
            status, err = "LINE 傳送失敗", str(e)
            notify.notify(f"line:fail:{message_id}", "LINE 傳送失敗", "需處理", f"傳給 {u['display_name']} 的訊息沒送出",
                          str(e)[:300], "/outbox")
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO outbox(channel,dedup_key,to_addr,subject,body,attachments,status,error,"
                      "created_at,sent_at) VALUES ('line',?,?,?,?,?,?,?,?,?)",
                      (f"linemsg:{message_id}:{u['user_id']}", u["display_name"], "LINE 客戶訊息", text, "[]",
                       status, err, db.now_iso(), db.now_iso()))


def push_staff(name: str, text: str) -> str:
    """晨報與通知推給綁定過的店家人員。回傳狀態文字。"""
    users = db.q("SELECT * FROM line_users WHERE staff_name=? AND status='follow'", (name,))
    if not live() or not users:
        return ""
    for u in users:
        call("POST", f"{API}/message/push", {"to": u["user_id"], "messages": [{"type": "text", "text": text[:5000]}]})
    return "已推送到 LINE"


# ---------- 網頁 ----------

@router.post("/line/webhook")
async def webhook(request: Request):
    body = await request.body()
    if not verify_signature(body, request.headers.get("x-line-signature", "")):
        return PlainTextResponse("bad signature", status_code=401)
    payload = json.loads(body or b"{}")
    threading.Thread(target=handle_events, args=(payload,), daemon=True).start()
    return JSONResponse({"ok": True})


def _mask(v: str) -> str:
    return f"已設定（結尾 …{v[-4:]}）" if v else "尚未設定"


@router.get("/connect", response_class=HTMLResponse)
def connect_page(request: Request):
    from .main import render
    from .domain import mailer
    s = settings()
    base = s["base"]
    return render(request, "connect.html", line=s, line_secret=_mask(s["secret"]), line_token=_mask(s["token"]),
                  webhook=f"{base}/line/webhook" if base else "", live=live(),
                  friends=db.q("SELECT COUNT(*) n FROM line_users WHERE status='follow'")[0]["n"],
                  dev_switch=db.get_setting("dev_customer_switch") or "on", mail=mailer.settings_view())


@router.post("/connect/line")
def connect_line(request: Request, secret: str = Form(""), token: str = Form(""), base: str = Form(""),
                 dev_switch: str = Form("")):  # 沒勾選時瀏覽器不會送這個欄位
    from .main import back
    if (db.get_setting("role") or "店主") != "店主":
        return back("/connect", err="只有店主可以修改連線設定")
    if secret.strip():
        db.set_setting("line_channel_secret", secret.strip())
    if token.strip():
        db.set_setting("line_access_token", token.strip())
    base = base.strip().rstrip("/")
    if base and not base.startswith("https://"):
        return back("/connect", err="公開網址要用 https:// 開頭（LINE 只接受 https）")
    db.set_setting("public_base_url", base)
    db.set_setting("dev_customer_switch", "on" if dev_switch == "on" else "off")
    return back("/connect", msg="已儲存 LINE 設定")


@router.post("/connect/line/clear")
def connect_line_clear(request: Request):
    from .main import back
    if (db.get_setting("role") or "店主") != "店主":
        return back("/connect", err="只有店主可以修改連線設定")
    db.set_setting("line_channel_secret", "")
    db.set_setting("line_access_token", "")
    return back("/connect", msg="已清除 LINE 金鑰")


@router.post("/connect/line/check")
def connect_line_check(request: Request):
    from .main import back
    if not live():
        return back("/connect", err="請先填 Channel secret 和 Channel access token")
    try:
        info = call("GET", f"{API}/info")
    except LineError as e:
        return back("/connect", err=f"連線失敗：{e}")
    return back("/connect", msg=f"連線成功：官方帳號「{info.get('displayName', '?')}」（{info.get('basicId', '')}）")


@router.post("/line/bind")
def line_bind(request: Request, uid: str = Form(...), customer_id: str = Form(...)):
    from .main import back
    if (db.get_setting("role") or "店主") != "店主":
        return back("/customers#line", err="只有店主可以綁定 LINE")
    try:
        if customer_id == "__retail__":
            cid = make_retail(uid)
            return back("/customers#line", msg=f"已改成零售客人（{cid}）")
        name = bind(uid, customer_id)
    except LineError as e:
        return back("/customers#line", err=str(e))
    return back("/customers#line", msg=f"已綁定：之後這個 LINE 的訊息都算「{name}」")


@router.post("/connect/mail")
def connect_mail(request: Request, gmail: str = Form(""), password: str = Form(""), test_inbox: str = Form("")):
    from .main import back
    from .domain import store
    if (db.get_setting("role") or "店主") != "店主":
        return back("/connect#mail", err="只有店主可以修改連線設定")
    gmail = gmail.strip()
    if gmail and not gmail.endswith("@gmail.com"):
        return back("/connect#mail", err="請填 @gmail.com 的帳號")
    db.set_setting("gmail_user", gmail)
    if password.strip():
        db.set_setting("gmail_app_password", password.replace(" ", "").strip())
    if test_inbox.strip():
        if "@" not in test_inbox:
            return back("/connect#mail", err="測試信箱格式不對")
        store.put("test_inbox", test_inbox.strip())
    return back("/connect#mail", msg="已儲存 Email 設定")


@router.post("/connect/mail/clear")
def connect_mail_clear(request: Request):
    from .main import back
    if (db.get_setting("role") or "店主") != "店主":
        return back("/connect#mail", err="只有店主可以修改連線設定")
    db.set_setting("gmail_app_password", "")
    return back("/connect#mail", msg="已清除 Gmail 應用程式密碼")


@router.post("/connect/mail/test")
def connect_mail_test(request: Request):
    from .main import back
    from .domain import mailer
    status, err = mailer.send_test()
    if err:
        return back("/connect#mail", err=f"測試信{status}：{err[:200]}")
    return back("/connect#mail", msg=f"測試信{status}（收件人：測試信箱）")
