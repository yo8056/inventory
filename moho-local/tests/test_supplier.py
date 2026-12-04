"""採購信：寄出前可編輯、經 Gmail 寄出、供應商回報連結（規格書 21.3）；錯字修正建議。"""
import pytest

from app import db
from app.domain import mailer, purchasing, store
from app.domain.ops import OpsError


@pytest.fixture()
def po_id():
    ids = purchasing.drafts_from_suggestions()
    assert ids, "教學資料 9/14 應該有補貨建議"
    pid = ids[0]
    purchasing.approve(pid, accept_over=True)
    return pid


def test_edit_mail_then_send_through_gmail(po_id, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            sent.append(("tls",))

        def login(self, u, p):
            sent.append(("login", u, p))

        def send_message(self, msg):
            sent.append(("msg", msg))

    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    db.set_setting("gmail_user", "moho.shop@gmail.com")
    db.set_setting("gmail_app_password", "abcd efgh ijkl mnop")
    store.put("test_inbox", "inbox@example.com")
    try:
        d = purchasing.mail_draft(po_id)
        purchasing.save_mail_draft(po_id, d["subject"] + "（請確認）", "陳先生您好，這週麻煩了。")
        assert purchasing.mail_draft(po_id)["edited"]
        purchasing.send(po_id)
    finally:
        db.set_setting("gmail_app_password", "")
    assert ("connect", "smtp.gmail.com", 587) in sent and ("tls",) in sent
    assert ("login", "moho.shop@gmail.com", "abcdefghijklmnop") in sent
    msg = next(x[1] for x in sent if x[0] == "msg")
    assert msg["To"] == "inbox@example.com"                              # 教學設定：一律寄測試信箱
    assert msg["From"].endswith("<moho.shop@gmail.com>") and "（請確認）" in msg["Subject"]
    body = msg.get_body().get_content()
    assert "這週麻煩了" in body and "/s/" in body                         # 編輯過的內文，且一定附回報連結
    with pytest.raises(OpsError):
        purchasing.save_mail_draft(po_id, "x", "y")                       # 寄出後不能再改


def test_supplier_reports_delay_and_owner_adopts(po_id):
    po = db.q1("SELECT * FROM purchase_orders WHERE id=?", (po_id,))
    if po["status"] != "在途":
        purchasing.send(po_id)
    token = purchasing.reply_url(po_id).rsplit("/", 1)[1]
    line = purchasing.po_lines(po_id)[0]
    with pytest.raises(OpsError):
        purchasing.supplier_report("wrong-token", None, "2026-09-25", None, None, "")
    rid = purchasing.supplier_report(token, line["product_id"], "2026-09-25", None, None, "原料晚到")
    assert db.q1("SELECT 1 AS x FROM notifications WHERE dedup_key=? AND status='open'", (f"supreport:{rid}",))
    rep = db.q1("SELECT * FROM supplier_reports WHERE id=?", (rid,))
    prev = purchasing.report_preview(rep)
    assert prev[0]["new"] == "2026-09-25" and prev[0]["old"] == line["eta"]
    assert db.q1("SELECT eta FROM po_lines WHERE id=?", (line["id"],))["eta"] == line["eta"]   # 預覽不改資料
    purchasing.decide_report(rid, True, "供應商延誤")
    assert db.q1("SELECT eta FROM po_lines WHERE id=?", (line["id"],))["eta"] == "2026-09-25"
    assert db.q1("SELECT reason FROM po_changes WHERE po_id=? ORDER BY id DESC", (po_id,))["reason"] == "供應商延誤"
    with pytest.raises(OpsError):
        purchasing.decide_report(rid, True)                                # 不能處理兩次


def test_reply_link_dies_when_po_closed(po_id):
    token = purchasing.reply_url(po_id).rsplit("/", 1)[1]
    with db.tx() as c:
        c.execute("UPDATE purchase_orders SET status='結案' WHERE id=?", (po_id,))
    with pytest.raises(OpsError):
        purchasing.supplier_report(token, None, "2026-09-30", None, None, "")


def test_typo_suggestions_accumulate_without_customer():
    from app.intake import workflow
    from app.main import typo_suggestions
    ln = {"removed": 0, "product_name": "素貢丸", "level": 2, "flags": [], "product_text": "素公丸",
          "evidence_quote": "素公丸10包"}
    workflow.record_typo_suggestions([ln])
    workflow.record_typo_suggestions([dict(ln, evidence_quote="素公丸5包")])
    workflow.record_typo_suggestions([dict(ln, product_text="香菇", product_name="香菇素蠔油", level=3)])
    rows = {(r["written"], r["product_name"]): r for r in typo_suggestions()}
    assert rows[("素公丸", "素貢丸")]["count"] == 2 and not rows[("素公丸", "素貢丸")]["blocked"]
    assert "香菇丸" in rows[("香菇", "香菇素蠔油")]["blocked"]               # 有歧義：不能加入
    cols = {r["name"] for r in db.q("PRAGMA table_info(typo_suggestions)")}
    assert "customer_id" not in cols                                      # 不記是哪位客戶
    workflow.record_typo_suggestions([dict(ln, product_text="香姑丸", product_name="香菇丸")])
    assert not db.q1("SELECT 1 AS x FROM typo_suggestions WHERE written='香姑丸'")   # 已在常見錯字表的不再建議
