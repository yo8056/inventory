"""Purchase orders, sending, in-transit, delays and the three remedies (spec ch.12)."""
from __future__ import annotations

import math
import secrets
from datetime import date, timedelta

from .. import db, notify
from . import excelout, mailer, store
from .engine import Context, D
from .ops import OpsError, audit
from .replenish import md, suggestions

REASONS = ("供應商延誤", "我方要求延後", "我方要求分批")


def po_lines(po_id: str) -> list[dict]:
    return db.q("SELECT l.*, p.name, p.unit, p.storage, p.category FROM po_lines l JOIN products p ON p.id=l.product_id "
                "WHERE l.po_id=? ORDER BY l.id", (po_id,))


def next_po_id(code: str) -> str:
    base = f"PO{db.today():%m%d}{code}"
    n = db.q1("SELECT COUNT(*) AS n FROM purchase_orders WHERE id LIKE ?", (base + "%",))["n"]
    return base if n == 0 else f"{base}{n + 1}"


def drafts_from_suggestions(codes: list[str] | None = None, actor: str = "何小姐") -> list[str]:
    """「用目前建議建立採購單」：依供應商各產生一張草稿 (spec 11.6, 12.1)."""
    ctx = Context()
    sugs = [s for s in suggestions(ctx) if s.cases > 0 and (not codes or s.supplier_code in codes)]
    by: dict[str, list] = {}
    for s in sugs:
        by.setdefault(s.supplier_code, []).append(s)
    made = []
    ts = db.now_iso()
    with db.tx() as c:
        for code, items in by.items():
            pid = next_po_id(code)
            eta = max(s.arrive for s in items).isoformat()
            c.execute("INSERT INTO purchase_orders(id,supplier_code,order_date,eta,status,version,source,created_at,note) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", (pid, code, db.today().isoformat(), eta, "草稿", 1, "補貨建議", ts,
                                                     "由補貨建議產生"))
            for s in items:
                c.execute("INSERT INTO po_lines(po_id,product_id,cases,case_qty,unit_cost,eta) VALUES (?,?,?,?,?,?)",
                          (pid, s.pid, s.cases, s.case_qty, s.unit_cost, s.arrive.isoformat()))
            audit(c, actor, "建立採購草稿", pid, None, [(s.pid, s.cases) for s in items])
            made.append(pid)
    return made


def edit_line(po_id: str, line_id: int, cases: float | None, actor: str = "何小姐") -> None:
    po = db.q1("SELECT * FROM purchase_orders WHERE id=?", (po_id,))
    if po["status"] not in ("草稿", "已核准"):
        raise OpsError("已寄出的採購單不能直接修改，請用「改到貨日」或另開一張")
    with db.tx() as c:
        if cases is None or cases <= 0:
            c.execute("DELETE FROM po_lines WHERE id=? AND po_id=?", (line_id, po_id))
        else:
            c.execute("UPDATE po_lines SET cases=? WHERE id=? AND po_id=?", (cases, line_id, po_id))
        # 草稿一修改，原本的核准就失效 (spec 12.1)
        c.execute("UPDATE purchase_orders SET version=version+1, status='草稿', approved_version=NULL WHERE id=?", (po_id,))
        audit(c, actor, "修改採購草稿", po_id, None, {"line": line_id, "cases": cases})


def set_eta(po_id: str, eta: str, actor: str = "何小姐") -> None:
    with db.tx() as c:
        c.execute("UPDATE purchase_orders SET eta=?, version=version+1, status='草稿', approved_version=NULL "
                  "WHERE id=? AND status IN ('草稿','已核准')", (eta, po_id))
        c.execute("UPDATE po_lines SET eta=? WHERE po_id=?", (eta, po_id))


def capacity_check(po_id: str) -> dict:
    """Would this PO push the freezer over 90 boxes? (spec 9.2)"""
    ctx = Context()
    lines = po_lines(po_id)
    over = {}
    for l in lines:
        if l["storage"] != "冷凍":
            continue
        over[l["product_id"]] = ctx.sim(l["product_id"], extra_arrivals={D(l["eta"]): l["cases"] * l["case_qty"]})
    before = ctx.freezer(14)
    after = ctx.freezer(14, over)
    cap = int(store.get("freezer")["capacity"])
    worst = max(after, key=lambda r: r["peak"]) if after else None
    worse = [a for a, b in zip(after, before) if a["peak"] > cap and a["peak"] > b["peak"]]
    return {"over": worse, "worst": worst, "before": before, "after": after, "cap": cap,
            "already": [b for b in before if b["peak"] > cap]}


def approve(po_id: str, actor: str = "何小姐", accept_over: bool = False) -> dict:
    po = db.q1("SELECT * FROM purchase_orders WHERE id=?", (po_id,))
    if po["status"] not in ("草稿", "已核准"):
        raise OpsError("這張單已經寄出")
    if not po_lines(po_id):
        raise OpsError("沒有任何品項")
    chk = capacity_check(po_id)
    if chk["over"] and not accept_over:
        days = "、".join(f"{md(r['day'])} {r['peak']} 箱" for r in chk["over"])
        raise OpsError(f"核准後冷凍庫會超過 {chk['cap']} 箱（{days}）。可以先看延後建議；確認仍要核准請勾選「已知超容」")
    with db.tx() as c:
        c.execute("UPDATE purchase_orders SET status='已核准', approved_version=version, approved_at=?, approved_by=?, "
                  "known_over_capacity=? WHERE id=?", (db.now_iso(), actor, 1 if chk["over"] else 0, po_id))
        audit(c, actor, "核准採購單", po_id, po["status"], {"version": po["version"], "已知超容": bool(chk["over"])})
    return chk


def reply_url(po_id: str) -> str:
    """這張採購單專用的回報連結（規格書 21.3）：不用 LINE、不用登入，只看得到、只能回報這一張。"""
    po = db.q1("SELECT reply_token FROM purchase_orders WHERE id=?", (po_id,))
    tok = po["reply_token"] if po and po["reply_token"] else None
    if not tok:
        tok = secrets.token_urlsafe(16)
        with db.tx() as c:
            c.execute("UPDATE purchase_orders SET reply_token=? WHERE id=?", (tok, po_id))
    base = (db.get_setting("public_base_url") or "").rstrip("/") or "http://127.0.0.1:8765"
    return f"{base}/s/{tok}"


def default_mail(po_id: str) -> tuple[str, str]:
    """系統產生的採購信（主旨、內文）；何小姐可以在寄出前修改。"""
    po = db.q1("SELECT * FROM purchase_orders WHERE id=?", (po_id,))
    sup = db.q1("SELECT * FROM suppliers WHERE code=?", (po["supplier_code"],))
    lines = po_lines(po_id)
    total = sum(l["cases"] * l["case_qty"] * (l["unit_cost"] or 0) for l in lines)
    body = (f"{sup['contact']} 您好：\n\n附件是睦和素食商行的採購單 {po_id}，共 {len(lines)} 項、合計 NT${total:,.0f}，"
            f"希望 {po['eta']} 到貨。\n" + "\n".join(f"・{l['name']} {l['cases']:g} 箱（{l['cases'] * l['case_qty']:g}"
                                                 f"{l['unit']}）" for l in lines) +
            "\n\n如果交期有變動，請回信、來電，或用下面的連結回報，謝謝！\n睦和素食商行 何小姐")
    return f"【睦和素食商行】採購單 {po_id}", body


def mail_draft(po_id: str) -> dict:
    po = db.q1("SELECT * FROM purchase_orders WHERE id=?", (po_id,))
    subject, body = default_mail(po_id)
    return {"subject": po["mail_subject"] or subject, "body": po["mail_body"] or body,
            "edited": bool(po["mail_subject"] or po["mail_body"]), "reply_url": reply_url(po_id)}


def save_mail_draft(po_id: str, subject: str, body: str, actor: str = "何小姐") -> None:
    po = db.q1("SELECT status FROM purchase_orders WHERE id=?", (po_id,))
    if po["status"] not in ("草稿", "已核准"):
        raise OpsError("已寄出的採購信不能再改")
    if not subject.strip() or not body.strip():
        raise OpsError("主旨和內文都要填")
    d_subject, d_body = default_mail(po_id)
    with db.tx() as c:
        c.execute("UPDATE purchase_orders SET mail_subject=?, mail_body=? WHERE id=?",
                  (None if subject.strip() == d_subject else subject.strip(),
                   None if body.strip() == d_body.strip() else body.strip(), po_id))
        audit(c, actor, "編輯採購信", po_id, None, {"subject": subject.strip()})


def send(po_id: str, actor: str = "何小姐") -> dict:
    """Only the approved version can be sent; key = PO + approved version, so a second click sends nothing."""
    po = db.q1("SELECT * FROM purchase_orders WHERE id=?", (po_id,))
    if po["status"] in ("在途", "部分到貨", "結案"):
        return {"sent": False, "already": True, "mail_id": po["mail_id"]}
    if po["status"] != "已核准" or po["approved_version"] != po["version"]:
        raise OpsError("只有核准過的版本才能寄出")
    sup = db.q1("SELECT * FROM suppliers WHERE code=?", (po["supplier_code"],))
    lines = po_lines(po_id)
    path, _ = excelout.purchase_order_xlsx(po, lines, sup)
    total = sum(l["cases"] * l["case_qty"] * (l["unit_cost"] or 0) for l in lines)
    draft = mail_draft(po_id)
    body = draft["body"]
    if draft["reply_url"] not in body:  # 回報連結一定附上（何小姐改內文時刪掉也會補回）
        body += f"\n\n交期有變動請按這裡回報（不用登入）：\n{draft['reply_url']}"
    mid, sent = mailer.send_mail(f"po:{po_id}:v{po['approved_version']}", draft["subject"], body,
                                 [str(path)], intended_to=sup["email"])
    out = db.q1("SELECT status FROM outbox WHERE id=?", (mid,))
    if out["status"] == "寄送失敗":
        raise OpsError("寄信失敗，已進通知中心；請稍後重試")
    with db.tx() as c:
        c.execute("UPDATE purchase_orders SET status='在途', sent_at=?, mail_id=? WHERE id=? AND status='已核准'",
                  (db.now_iso(), mid, po_id))
        audit(c, actor, "寄出採購單", po_id, "已核准", "在途")
    return {"sent": sent, "mail_id": mid, "total": total, "path": str(path)}


# ---------------- supplier reports (21.3) ----------------

def po_by_reply_token(token: str) -> dict | None:
    if not token:
        return None
    return db.q1("SELECT o.*, s.name AS supplier, s.contact FROM purchase_orders o JOIN suppliers s "
                 "ON s.code=o.supplier_code WHERE o.reply_token=?", (token,))


def supplier_report(token: str, product_id: str | None, new_eta: str, first_qty: float | None,
                    first_date: str | None, note: str) -> int:
    po = po_by_reply_token(token)
    if not po or po["status"] not in ("在途", "部分到貨"):
        raise OpsError("這個連結已經失效（採購單已結案或取消）")
    left = [l for l in po_lines(po["id"]) if l["cases"] * l["case_qty"] - l["received_qty"] > 1e-9]
    if product_id and product_id not in {l["product_id"] for l in left}:
        raise OpsError("這張單沒有這個還沒交的品項")
    if not new_eta:
        raise OpsError("請填新的到貨日")
    if first_qty and not first_date:
        raise OpsError("可以先送的話，請填先送的日期")
    with db.tx() as c:
        cur = c.execute("INSERT INTO supplier_reports(po_id,product_id,new_eta,first_qty,first_date,note,status,created_at) "
                        "VALUES (?,?,?,?,?,?,'待處理',?)", (po["id"], product_id or None, new_eta, first_qty or None,
                                                         first_date or None, note.strip(), db.now_iso()))
        rid = cur.lastrowid
    what = next((l["name"] for l in left if l["product_id"] == product_id), "整張單")
    notify.notify(f"supreport:{rid}", "供應商回報交期", "需處理", f"{po['supplier']} 回報 {po['id']} {what} 改到 {new_eta}",
                  (f"可以先送 {first_qty:g}（{first_date}）。" if first_qty else "") + (note.strip() or "") +
                  " 預覽影響後再決定要不要採納。", f"/po/{po['id']}#report")
    return rid


def report_preview(rep: dict) -> list[dict]:
    """採納前預覽：每個受影響品項，原到貨日 → 新到貨日，以及新到貨日前會不會賣光（不改任何資料）。"""
    ctx = Context()
    new = D(rep["new_eta"])
    out = []
    for l in po_lines(rep["po_id"]):
        left = l["cases"] * l["case_qty"] - l["received_qty"]
        if left <= 1e-9 or (rep["product_id"] and l["product_id"] != rep["product_id"]):
            continue
        before = sum(r.short for r in ctx.sim(l["product_id"]).rows if r.day < max(D(l["eta"]), ctx.today))
        after = sum(r.short for r in ctx.sim(l["product_id"], shift=(l["id"], new)).rows if r.day < max(new, ctx.today))
        out.append({"name": l["name"], "pid": l["product_id"], "old": l["eta"], "new": rep["new_eta"],
                    "days": (new - D(l["eta"])).days, "short_before": before, "short_after": after,
                    "unit": l["unit"]})
    return out


def decide_report(rid: int, adopt: bool, reason: str = "供應商延誤", actor: str = "何小姐") -> dict:
    rep = db.q1("SELECT * FROM supplier_reports WHERE id=?", (rid,))
    if not rep or rep["status"] != "待處理":
        raise OpsError("這筆回報已經處理過了")
    r = {"gaps": []}
    if adopt:
        r = change_eta(rep["po_id"], rep["new_eta"], reason, rep["product_id"], rep["first_qty"], rep["first_date"], actor)
    with db.tx() as c:
        c.execute("UPDATE supplier_reports SET status=?, decided_at=?, decided_by=?, reason=? WHERE id=?",
                  ("已採納" if adopt else "不採納", db.now_iso(), actor, reason if adopt else None, rid))
        audit(c, actor, "採納供應商回報" if adopt else "不採納供應商回報", rep["po_id"], None,
              {"report": rid, "new_eta": rep["new_eta"], "reason": reason})
    notify.resolve(f"supreport:{rid}")
    return r


# ---------------- in transit & delays (12.3) ----------------

def overdue(ctx_today: date | None = None) -> list[dict]:
    today = ctx_today or db.today()
    rows = db.q("SELECT o.id, o.supplier_code, s.name AS supplier, l.eta, SUM(l.cases) AS cases, "
                "SUM(l.cases*l.case_qty - l.received_qty) AS left_qty FROM purchase_orders o "
                "JOIN po_lines l ON l.po_id=o.id JOIN suppliers s ON s.code=o.supplier_code "
                "WHERE o.status IN ('在途','部分到貨') AND l.cases*l.case_qty - l.received_qty > 0.0001 AND l.eta < ? "
                "GROUP BY o.id, l.eta ORDER BY l.eta", (today.isoformat(),))
    for r in rows:
        r["days_late"] = (today - D(r["eta"])).days
    return rows


def change_eta(po_id: str, new_eta: str, reason: str, product_id: str | None = None, first_qty: float | None = None,
               first_date: str | None = None, actor: str = "何小姐") -> dict:
    """「改到貨日」. first_qty/first_date = 可以先送的數量（分批）."""
    if reason not in REASONS:
        raise OpsError("請選原因")
    lines = [l for l in po_lines(po_id) if l["cases"] * l["case_qty"] - l["received_qty"] > 1e-9
             and (product_id is None or l["product_id"] == product_id)]
    if not lines:
        raise OpsError("沒有還在路上的品項")
    with db.tx() as c:
        for l in lines:
            left = l["cases"] * l["case_qty"] - l["received_qty"]
            if first_qty and first_date and product_id:
                if first_qty >= left:
                    raise OpsError("先送的數量要小於還沒交的量")
                # split: first part keeps a line, the rest gets a new line
                first_cases = first_qty / l["case_qty"]
                c.execute("UPDATE po_lines SET cases=?, eta=? WHERE id=?",
                          (l["received_qty"] / l["case_qty"] + first_cases, first_date, l["id"]))
                c.execute("INSERT INTO po_lines(po_id,product_id,cases,case_qty,unit_cost,eta) VALUES (?,?,?,?,?,?)",
                          (po_id, l["product_id"], (left - first_qty) / l["case_qty"], l["case_qty"], l["unit_cost"],
                           new_eta))
            else:
                c.execute("UPDATE po_lines SET eta=? WHERE id=?", (new_eta, l["id"]))
            c.execute("INSERT INTO po_changes(po_id,product_id,old_eta,new_eta,reason,first_qty,created_at,actor) "
                      "VALUES (?,?,?,?,?,?,?,?)", (po_id, l["product_id"] if product_id else None, l["eta"], new_eta,
                                                   reason, first_qty, db.now_iso(), actor))
            if product_id is None:
                break  # one change row per PO is enough when the whole PO moves
        if product_id is None:
            c.execute("UPDATE po_lines SET eta=? WHERE po_id=? AND cases*case_qty - received_qty > 0.0001",
                      (new_eta, po_id))
        audit(c, actor, "改到貨日", po_id, None, {"new": new_eta, "reason": reason, "product": product_id,
                                                  "first": first_qty})
    notify.resolve(f"po:{po_id}:overdue")
    return {"gaps": gaps_for_po(po_id)}


def gaps_for_po(po_id: str) -> list[dict]:
    """After a delay: which items now run out before their (new) arrival (spec 12.4 觸發條件)."""
    ctx = Context()
    out = []
    for l in po_lines(po_id):
        left = l["cases"] * l["case_qty"] - l["received_qty"]
        if left <= 1e-9:
            continue
        s = ctx.sim(l["product_id"])
        eta = max(D(l["eta"]), ctx.today)
        short = sum(r.short for r in s.rows if r.day < eta)
        first_out = next((r.day for r in s.rows if r.day < eta and r.short > 1e-9), None)
        if short > 1e-9:
            out.append({"pid": l["product_id"], "name": l["name"], "eta": eta, "short": short, "first_out": first_out,
                        "line_id": l["id"], "left": left})
    return out


def remedies(po_id: str, pid: str) -> dict:
    """Compare the three ways out (spec 12.4) and mark the recommended one."""
    ctx = Context()
    p = ctx.products[pid]
    line = next(l for l in po_lines(po_id) if l["product_id"] == pid and l["cases"] * l["case_qty"] - l["received_qty"] > 1e-9)
    left = line["cases"] * line["case_qty"] - line["received_qty"]
    eta = max(D(line["eta"]), ctx.today)
    base = ctx.sim(pid)
    gap = sum(r.short for r in base.rows if r.day < eta)
    warn = int(store.get("freezer")["warn"])
    affected = []
    for w in ctx.whole.get(pid, []):
        pd = D(w["pickup_date"])
        if pd < eta:
            o = db.q1("SELECT o.*, c.name AS customer, c.usual_frozen, c.usual_soy, c.usual_sanseng FROM orders o "
                      "JOIN customers c ON c.id=o.customer_id WHERE o.id=?", (w["order_id"],))
            affected.append({"order_id": w["order_id"], "customer": o["customer"], "customer_id": o["customer_id"],
                             "date": pd, "qty": w["qty"],
                             "usual": [o["usual_frozen"], o["usual_soy"], o["usual_sanseng"]]})
    options = []
    # 1) 改叫另一家同款：品名相同、單位相同、供應商不同
    subs = [q for q in ctx.products.values() if q["name"] == p["name"] and q["unit"] == p["unit"] and q["id"] != pid]
    if not subs:
        options.append({"key": "substitute", "title": "改叫另一家同款", "available": False,
                        "detail": f"沒有其他供應商做{p['name']}", "fills": 0, "remain": gap})
    for q in subs:
        lead = ctx.leads[q["supplier_code"]].days
        arr = ctx.today + timedelta(lead)
        earlier = arr < eta
        need_ok = [a for a in affected if p["supplier"] in a["usual"]]
        if earlier:
            alt = ctx.sim(pid, extra_arrivals={arr: math.ceil(gap / q["case_qty"]) * q["case_qty"]}) if gap > 0 else base
            # the substitute is a different product id; model its contribution as covering the same demand
            fills = gap - sum(r.short for r in alt.rows if r.day < eta)
        else:
            fills = 0.0
        options.append({"key": "substitute", "title": "改叫另一家同款", "available": earlier,
                        "sub": q, "arrive": arr, "lead": lead,
                        "detail": (f"改叫{q['supplier']} {q['id']}，今天下單、前置 {lead} 天，{md(arr)} 到"
                                   + ("" if earlier else f"；不比延誤後的 {md(eta)} 早，無法更早到")),
                        "needs_consent": [a["customer"] for a in need_ok],
                        "fills": fills, "remain": max(0.0, gap - fills),
                        "cases": math.ceil(gap / q["case_qty"]) if gap > 0 else 0})
    # 2) 請供應商先送一部分：預設以缺口整箱、原本的預計到貨日先送
    first_date = max(D(db.q1("SELECT eta FROM purchase_orders WHERE id=?", (po_id,))["eta"]), ctx.today)
    if first_date >= eta:
        first_date = ctx.today + timedelta(1)
    first_qty = min(left - line["case_qty"], math.ceil(gap / line["case_qty"]) * line["case_qty"]) if gap > 0 else 0
    part_ok = first_qty > 0 and first_date < eta
    if part_ok:
        alt = ctx.sim(pid, shift=(line["id"], ctx.today + timedelta(90)),
                      extra_arrivals={first_date: first_qty, eta: left - first_qty})
        fills = gap - sum(r.short for r in alt.rows if r.day < eta)
        fz = ctx.freezer(14, {pid: alt}) if p["storage"] == "冷凍" else []
        peak = max((r["peak"] for r in fz), default=0)
    else:
        fills, peak = 0.0, 0
    options.append({"key": "partial", "title": "請供應商先送一部分", "available": part_ok, "first_qty": first_qty,
                    "first_date": first_date, "rest_date": eta,
                    "detail": (f"請{p['supplier']} {md(first_date)} 先送 {first_qty:g}{p['unit']}，其餘 "
                               f"{left - first_qty:g}{p['unit']} {md(eta)} 到" if part_ok else "整張還沒交的量不到兩箱，無法分批"),
                    "fills": fills, "remain": max(0.0, gap - fills), "freezer_peak": peak,
                    "freezer_ok": peak <= warn if p["storage"] == "冷凍" else True})
    # 3) 跟客戶調整交期
    moved = sum(a["qty"] for a in affected)
    if affected:
        # moving the wholesale demand to the new eta frees that much stock before eta
        fills = min(gap, moved)
    options.append({"key": "customer", "title": "跟客戶調整交期", "available": bool(affected), "affected": affected,
                    "detail": ("受影響：" + "、".join(f"{a['customer']} {a['order_id']}（{md(a['date'])}，{a['qty']:g}）"
                                                     for a in affected)) if affected else "沒有受影響的批發單",
                    "fills": min(gap, moved) if affected else 0.0,
                    "remain": max(0.0, gap - (min(gap, moved) if affected else 0))})
    # recommendation (spec 12.4)
    pref = {"partial": 0, "substitute": 1, "customer": 2}
    ok = [o for o in options if o["available"]]
    full = [o for o in ok if o["remain"] <= 1e-9 and o.get("freezer_ok", True)]
    pick = None
    if full:
        no_consent = [o for o in full if not o.get("needs_consent")]
        pick = sorted(no_consent or full, key=lambda o: pref[o["key"]])[0]
    elif ok:
        pick = sorted(ok, key=lambda o: (o["remain"], pref[o["key"]]))[0]
    for o in options:
        o["recommended"] = o is pick
    return {"product": p, "po": po_id, "eta": eta, "gap": gap, "left": left, "options": options, "affected": affected}


def adopt_partial(po_id: str, pid: str, first_qty: float, first_date: str, actor: str = "何小姐") -> None:
    line = next(l for l in po_lines(po_id) if l["product_id"] == pid and l["cases"] * l["case_qty"] - l["received_qty"] > 1e-9)
    left = line["cases"] * line["case_qty"] - line["received_qty"]
    rest_date = line["eta"]
    if first_qty <= 0 or first_qty >= left:
        raise OpsError(f"兩批合計必須等於還沒交的 {left:g}；第一批要大於 0、小於全部")
    change_eta(po_id, rest_date, "我方要求分批", product_id=pid, first_qty=first_qty, first_date=first_date, actor=actor)
    with db.tx() as c:
        c.execute("UPDATE po_changes SET remedy='請供應商先送一部分' WHERE id=(SELECT MAX(id) FROM po_changes WHERE po_id=?)",
                  (po_id,))


def adopt_substitute(po_id: str, pid: str, sub_id: str, cases: int, actor: str = "何小姐") -> str:
    q = db.q1("SELECT * FROM products WHERE id=?", (sub_id,))
    ctx = Context()
    arr = ctx.today + timedelta(ctx.leads[q["supplier_code"]].days)
    new_id = next_po_id(q["supplier_code"])
    with db.tx() as c:
        c.execute("INSERT INTO purchase_orders(id,supplier_code,order_date,eta,status,version,source,created_at,note) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (new_id, q["supplier_code"], db.today().isoformat(), arr.isoformat(),
                                                 "草稿", 1, "延誤替代", db.now_iso(), f"替代 {po_id} 的 {pid}"))
        c.execute("INSERT INTO po_lines(po_id,product_id,cases,case_qty,unit_cost,eta) VALUES (?,?,?,?,?,?)",
                  (new_id, sub_id, cases, q["case_qty"], q["cost"], arr.isoformat()))
        c.execute("INSERT INTO po_changes(po_id,product_id,old_eta,new_eta,reason,remedy,created_at,actor) "
                  "VALUES (?,?,?,?,?,?,?,?)", (po_id, pid, None, None, "採用處理方式", f"改叫另一家同款：{new_id}",
                                               db.now_iso(), actor))
        audit(c, actor, "建立替代採購草稿", new_id, None, {"for": po_id, "product": sub_id, "cases": cases})
    return new_id
