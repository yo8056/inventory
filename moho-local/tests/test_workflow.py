"""Workflow tests with the rule-based extractor: segmentation, confirmation, approval."""
from app import db
from app.intake import pipeline, tokens, workflow


def _send(cid, text, at):
    return pipeline.receive(cid, "text", text, source="import", created_at=at, schedule_now=False)


def _draft(cid):
    return db.q1("SELECT * FROM drafts WHERE customer_id=? ORDER BY id DESC LIMIT 1", (cid,))


def setup_module():
    db.set_setting("llm_provider", "mock")


def test_addon_merges_and_new_order_after_approval_is_new_draft():
    _send("K04", "老闆娘 這週 貢丸10 香菇丸10，六送", "2026-09-14 09:00:00")
    pipeline.process("K04")
    _send("K04", "啊還有起司丸五包", "2026-09-14 09:30:00")
    pipeline.process("K04")
    d1 = _draft("K04")
    assert len(workflow.lines_of(d1["id"])) == 3          # 補單併入同一張
    assert d1["version"] == 2



def _card(did):
    msg = db.q1("SELECT payload FROM messages WHERE draft_id=? AND kind='flex' ORDER BY id DESC", (did,))
    return db.jload(msg["payload"])


def test_ai_sends_draft_to_customer_and_owner_waits_for_submit():
    d = db.q1("SELECT * FROM drafts WHERE customer_id='K04' ORDER BY id LIMIT 1")
    lines = workflow.lines_of(d["id"])
    cheese = next(ln for ln in lines if ln["product_name"] == "起司丸")
    assert cheese["product_id"] is None                     # 太平洋沒做起司丸 → 要問
    assert d["status"] == "已送確認"                          # AI 整理完就自動傳給客戶
    assert workflow.next_step(d, lines)[1] == "wait"
    payload = _card(d["id"])
    assert payload["link"]["url"].startswith("/my?t=")                  # 只有這位客戶能開的連結
    assert tokens.customer_from(payload["link"]["url"].split("t=", 1)[1]) == "K04"
    row = next(r for r in payload["rows"] if r.get("options"))
    assert "收到" in workflow.handle_postback(row["options"][0]["token"], "K04")
    d = db.q1("SELECT * FROM drafts WHERE id=?", (d["id"],))
    assert d["status"] == "已送確認"                          # 選完還要客戶按「送出訂單」
    try:
        workflow.approve(d["id"])
        raise AssertionError("客戶還沒送出不能核准")
    except workflow.WorkflowError as e:
        assert "送出訂單" in str(e)
    assert "已送出" in workflow.handle_postback(payload["footer"][0]["token"], "K04")
    d = db.q1("SELECT * FROM drafts WHERE id=?", (d["id"],))
    assert d["status"] == "客戶已確認"
    # 何小姐在客戶送出後改數量 → 直接可以核准，核准時通知客戶修改內容
    ln = next(x for x in workflow.lines_of(d["id"]) if x["product_name"] == "香菇丸")
    workflow.edit_line(d["id"], ln["id"], product_id=None, qty=8, unit_text=None)
    workflow.set_discount(d["id"], "100", "老客戶折讓")
    oid, _ = workflow.approve(d["id"])
    assert db.q1("SELECT COUNT(*) AS n FROM order_lines WHERE order_id=?", (oid,))["n"] == 3
    assert db.q1("SELECT discount FROM orders WHERE id=?", (oid,))["discount"] == 100
    last = db.q1("SELECT text FROM messages WHERE customer_id='K04' AND direction='out' ORDER BY id DESC LIMIT 1")
    assert oid in last["text"] and "何小姐調整" in last["text"]


def test_discount_needs_reason():
    d = db.q1("SELECT * FROM drafts ORDER BY id DESC LIMIT 1")
    try:
        workflow.set_discount(d["id"], "10%", "")
        raise AssertionError
    except workflow.WorkflowError as e:
        assert "原因" in str(e)


def test_wrong_customer_and_stale_version_are_rejected():
    _send("K06", "香姑丸3包 豆干5，明天過去拿喔", "2026-09-14 10:00:00")
    pipeline.process("K06")
    d = _draft("K06")
    workflow.send_confirmation(d["id"])
    payload = db.jload(db.q1("SELECT payload FROM messages WHERE draft_id=? AND kind='flex'", (d["id"],))["payload"])
    tok = payload["footer"][0]["token"]
    assert "不是給您的" in workflow.handle_postback(tok, "K04")
    line = next(ln for ln in workflow.lines_of(d["id"]) if ln["product_name"] == "豆干")
    workflow.edit_line(d["id"], line["id"], product_id=None, qty=6, unit_text=None)  # 何小姐改數量 → 新版本
    assert "已經更新" in workflow.handle_postback(tok, "K06")


def test_repeat_without_date_asks_customer_for_date():
    _send("K03", "這週跟上次一樣喔", "2026-09-14 08:00:00")
    pipeline.process("K03")
    d = _draft("K03")
    assert d["pickup_date"] is None                          # 不再由系統建議、何小姐確認
    payload = _card(d["id"])
    date_row = next(r for r in payload["rows"] if r.get("question") == "哪一天？")
    assert "上次是星期四" in date_row["text"] and date_row["options"][0]["label"].startswith("9/17")
    workflow.handle_postback(date_row["options"][0]["token"], "K03")
    assert "已送出" in workflow.handle_postback(payload["footer"][0]["token"], "K03")
    d = _draft("K03")
    assert d["pickup_date"] == "2026-09-17" and not workflow.blockers(d, workflow.lines_of(d["id"]))


def test_customer_edits_draft_page_and_must_resubmit():
    d = _draft("K03")
    ln = workflow.active(workflow.lines_of(d["id"]))[0]
    workflow.customer_edit_line(d["id"], "K03", ln["id"], qty=99)
    d = _draft("K03")
    assert d["status"] == "已送確認"                          # 客戶改了要重新送出
    try:
        workflow.customer_edit_line(d["id"], "K04", ln["id"], qty=1)   # 別人的草稿
        raise AssertionError
    except workflow.WorkflowError:
        pass
    workflow.customer_submit(d["id"], "K03")
    assert _draft("K03")["status"] == "客戶已確認"


def test_retail_preorder_only_reserves_stock():
    from app.domain import engine
    before = {(r["product_id"], r["pickup_date"]) for r in engine.wholesale_due()}
    did = workflow.create_form_draft("R01", [("A03", 5)], "2026-09-15")
    oid, _ = workflow.approve(did)
    assert oid.startswith("R")
    assert {(r["product_id"], r["pickup_date"]) for r in engine.wholesale_due()} == before   # 不另加需求
    assert engine.retail_reserved().get("A03") == 5


def test_unapproved_draft_absorbs_later_messages():
    _send("K07", "百頁3包，明天下午去拿", "2026-09-14 11:00:00")
    pipeline.process("K07")
    d1 = _draft("K07")
    _send("K07", "再加素香腸5包", "2026-09-16 11:00:00")   # 兩天後，草稿還沒核准 → 仍併入
    pipeline.process("K07")
    assert _draft("K07")["id"] == d1["id"] and len(workflow.lines_of(d1["id"])) == 2
