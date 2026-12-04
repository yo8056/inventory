"""LINE 官方帳號：簽章、加好友先當零售、何小姐指認、收發訊息（用假的 LINE API）。"""
import base64
import hashlib
import hmac
import json

import pytest

from app import db, line
from app.intake import pipeline, tokens

SECRET = "test-secret"


@pytest.fixture()
def fake_line():
    calls = []

    def http(method, url, body):
        calls.append((method, url, body))
        if url.endswith("/profile/U_miao"):
            return {"displayName": "陳老闆", "pictureUrl": "https://example.com/p.png"}
        if url.endswith("/profile/U_lin"):
            return {"displayName": "林小姐"}
        if url.endswith("/profile/U_staff"):
            return {"displayName": "何小姐"}
        if "/content" in url:
            return b"fake-audio"
        return {}

    db.set_setting("line_channel_secret", SECRET)
    db.set_setting("line_access_token", "test-token")
    db.set_setting("public_base_url", "https://moho.example.com")
    db.set_setting("intake_debounce_sec", "600")   # 測試中不讓 AI 自動跑
    line.http = http
    yield calls
    line.http = None
    db.set_setting("line_channel_secret", "")
    db.set_setting("line_access_token", "")
    db.set_setting("public_base_url", "")


def _ev(uid, typ, **kw):
    return dict({"type": typ, "source": {"type": "user", "userId": uid}, "replyToken": f"rt-{uid}-{typ}"}, **kw)


def test_signature_check(fake_line):
    body = b'{"events":[]}'
    sig = base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()
    assert line.verify_signature(body, sig)
    assert not line.verify_signature(body, "forged")
    assert not line.verify_signature(b'{"events":[1]}', sig)


def test_new_friend_is_retail_and_owner_is_told(fake_line):
    line.handle_event(_ev("U_lin", "follow"))
    u = db.q1("SELECT * FROM line_users WHERE user_id='U_lin'")
    cust = db.q1("SELECT * FROM customers WHERE id=?", (u["customer_id"],))
    assert cust["type"] == "零售" and cust["name"] == "林小姐"
    assert db.q1("SELECT 1 AS x FROM notifications WHERE dedup_key='line:new:U_lin' AND status='open'")
    replied = [b for m, url, b in fake_line if url.endswith("/message/reply")]
    assert replied and "歡迎" in replied[0]["messages"][0]["text"]       # 加好友用 reply token 回，不計費


def test_owner_binds_friend_to_wholesale_customer(fake_line):
    line.handle_event(_ev("U_miao", "follow"))
    temp = db.q1("SELECT customer_id FROM line_users WHERE user_id='U_miao'")["customer_id"]
    line.handle_event(_ev("U_miao", "message", message={"type": "text", "id": "m1", "text": "香姑丸3包 明天拿"}))
    assert db.q1("SELECT customer_id FROM messages WHERE ext_id='line:m1'")["customer_id"] == temp
    assert line.bind("U_miao", "K06") == "妙香素食麵店"
    assert db.q1("SELECT customer_id FROM messages WHERE ext_id='line:m1'")["customer_id"] == "K06"   # 已收的訊息一起移過去
    assert not db.q1("SELECT 1 AS x FROM customers WHERE id=?", (temp,))                            # 暫時的零售紀錄刪掉
    assert not db.q1("SELECT 1 AS x FROM notifications WHERE dedup_key='line:new:U_miao' AND status='open'")
    line.handle_event(_ev("U_miao", "message", message={"type": "sticker", "id": "m2"}))
    m = db.q1("SELECT * FROM messages WHERE ext_id='line:m2'")
    assert (m["customer_id"], m["kind"]) == ("K06", "sticker")
    line.handle_event(_ev("U_miao", "message", message={"type": "text", "id": "m1", "text": "香姑丸3包 明天拿"}))
    assert db.q1("SELECT COUNT(*) n FROM messages WHERE ext_id='line:m1'")["n"] == 1             # LINE 重送不重複


def test_outgoing_card_becomes_flex_with_postback_and_private_link(fake_line):
    fake_line.clear()
    payload = {"type": "confirm", "title": "妙香素食麵店您好，這是您的訂單草稿：",
               "rows": [{"line_id": 1, "text": "香菇丸 3 包", "wrote": "香姑丸", "question": "要哪一家？",
                         "options": [{"label": "楓雅", "token": "tok-a"}, {"label": "太平洋", "token": "tok-b"}]}],
               "note": "選好後按「送出訂單」。", "link": {"label": "查看／修改草稿", "url": "/my?t=abc"},
               "footer": [{"label": "送出訂單", "token": "tok-ok"}, {"label": "我要修改", "token": "tok-no"}]}
    pipeline.send_out("K06", "flex", "妙香素食麵店您好，這是您的訂單草稿", payload)
    sent = [b for m, url, b in fake_line if "/message/" in url]
    assert sent, "綁定過的客戶要送到 LINE"
    msg = sent[-1]["messages"][0]
    assert msg["type"] == "flex"
    dump = json.dumps(msg, ensure_ascii=False)
    assert "您寫：香姑丸" in dump and '"data": "tok-a"' in dump and "https://moho.example.com/my?t=abc" in dump
    assert db.q1("SELECT status FROM outbox WHERE dedup_key LIKE 'linemsg:%' ORDER BY id DESC")["status"].startswith("已")


def test_reply_token_is_used_once_then_push(fake_line):
    fake_line.clear()
    line.handle_event(_ev("U_miao", "message", message={"type": "text", "id": "m3", "text": "我的訂單"}))
    reply = [b for m, url, b in fake_line if url.endswith("/message/reply")][-1]
    link = reply["messages"][0]["text"].split("：", 1)[1]
    assert link.startswith("https://moho.example.com/my?t=")
    assert tokens.customer_from(link.split("t=", 1)[1]) == "K06"         # 專屬連結只對應妙香
    assert not db.q1("SELECT 1 AS x FROM messages WHERE ext_id='line:m3'")  # 指令不交給 AI
    fake_line.clear()
    pipeline.send_out("K06", "text", "您的訂單已成立")                      # 沒有新的 reply token → 推播
    assert [url for m, url, b in fake_line][-1].endswith("/message/push")


def test_postback_goes_to_workflow(fake_line, monkeypatch):
    seen = {}
    from app.intake import workflow
    monkeypatch.setattr(workflow, "handle_postback", lambda data, cid: seen.update(data=data, cid=cid) or "ok")
    line.handle_event(_ev("U_miao", "postback", postback={"data": "tok-ok"}))
    assert seen == {"data": "tok-ok", "cid": "K06"}


def test_staff_binds_with_code_and_gets_pushes(fake_line):
    code = db.q1("SELECT code FROM bindings WHERE name='何小姐'")["code"]
    line.handle_event(_ev("U_staff", "follow"))
    line.handle_event(_ev("U_staff", "message", message={"type": "text", "id": "s1", "text": code}))
    u = db.q1("SELECT * FROM line_users WHERE user_id='U_staff'")
    assert u["staff_name"] == "何小姐" and u["customer_id"] is None
    fake_line.clear()
    from app.domain import mailer
    mailer.push_line("test:staff:1", "何小姐", "晨報：今天有 3 項要叫")
    assert any(url.endswith("/message/push") and b["to"] == "U_staff" for m, url, b in fake_line)


def test_group_messages_are_ignored(fake_line):
    line.handle_event({"type": "message", "source": {"type": "group", "groupId": "G1", "userId": "U_x"},
                       "message": {"type": "text", "id": "g1", "text": "貢丸10包"}})
    assert not db.q1("SELECT 1 AS x FROM messages WHERE ext_id='line:g1'")   # 店方決議：只做一對一


def test_customer_link_expires():
    tok = tokens.customer_token("K06")
    assert tokens.customer_from(tok) == "K06"
    assert tokens.customer_from(tokens.customer_token("K06", days=-1)) is None
    assert tokens.customer_from(tok[:-2] + "xx") is None
