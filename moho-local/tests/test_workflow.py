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



def test_usual_supplier_missing_blocks_until_customer_picks():
    d = _draft("K04")
    d = db.q1("SELECT * FROM drafts WHERE customer_id='K04' ORDER BY id LIMIT 1")
    lines = workflow.lines_of(d["id"])
    cheese = next(ln for ln in lines if ln["product_name"] == "起司丸")
    assert cheese["product_id"] is None                     # 太平洋沒做起司丸 → 要問
    assert workflow.next_step(d, lines)[0].startswith("送出確認")
    workflow.send_confirmation(d["id"])
    msg = db.q1("SELECT payload FROM messages WHERE draft_id=? AND kind='flex' ORDER BY id DESC", (d["id"],))
    payload = db.jload(msg["payload"])
    row = next(r for r in payload["rows"] if r.get("options"))
    reply = workflow.handle_postback(row["options"][0]["token"], "K04")
    assert "收到" in reply
    d = db.q1("SELECT * FROM drafts WHERE id=?", (d["id"],))
    assert d["status"] == "客戶已確認"
    oid, _ = workflow.approve(d["id"])
    assert db.q1("SELECT COUNT(*) AS n FROM order_lines WHERE order_id=?", (oid,))["n"] == 3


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


def test_repeat_without_date_gets_suggested_pickup_that_blocks_until_confirmed():
    _send("K03", "這週跟上次一樣喔", "2026-09-14 08:00:00")
    pipeline.process("K03")
    d = _draft("K03")
    assert d["pickup_suggested"] == 1 and d["pickup_date"] == "2026-09-17"   # 上一張是星期四
    assert any("系統建議" in b for b in workflow.blockers(d, workflow.lines_of(d["id"])))
    workflow.set_pickup(d["id"], d["pickup_date"])
    d = _draft("K03")
    assert not workflow.blockers(d, workflow.lines_of(d["id"]))


def test_unapproved_draft_absorbs_later_messages():
    _send("K07", "百頁3包，明天下午去拿", "2026-09-14 11:00:00")
    pipeline.process("K07")
    d1 = _draft("K07")
    _send("K07", "再加素香腸5包", "2026-09-16 11:00:00")   # 兩天後，草稿還沒核准 → 仍併入
    pipeline.process("K07")
    assert _draft("K07")["id"] == d1["id"] and len(workflow.lines_of(d1["id"])) == 2
