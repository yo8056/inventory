"""Inventory events and the daily operations that create them (spec ch.7, 8, 12.2, 13).

Every change is an event with a unique id written in one transaction, so pressing a
button twice never books twice. Stock is never edited directly.
"""
from __future__ import annotations

import math
from datetime import date, timedelta

from .. import db, notify
from . import store
from .engine import D


class OpsError(Exception):
    pass


def audit(c, actor: str, action: str, target: str, before=None, after=None) -> None:
    c.execute("INSERT INTO audit(ts,actor,action,target,before,after) VALUES (?,?,?,?,?,?)",
              (db.now_iso(), actor, action, target, db.jdump(before) if before is not None else None,
               db.jdump(after) if after is not None else None))


def event(c, uid: str, day: str, typ: str, pid: str, batch_id: int | None, qty: float, ref: str = "",
          actor: str = "系統", note: str = "", cost: float | None = None) -> bool:
    cur = c.execute("INSERT OR IGNORE INTO inv_events(uid,date,ts,type,product_id,batch_id,qty,ref,actor,note,cost) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (uid, day, db.now_iso(), typ, pid, batch_id, qty, ref, actor, note,
                                                       cost))
    return cur.rowcount == 1


def batches_of(pid: str, c=None) -> list[dict]:
    sql = ("SELECT b.*, COALESCE(SUM(e.qty),0) AS qty FROM batches b LEFT JOIN inv_events e ON e.batch_id=b.id "
           "WHERE b.product_id=? GROUP BY b.id HAVING qty > 0.0001 "
           "ORDER BY b.expiry IS NULL, b.expiry, b.arrival, b.id")
    if c is not None:
        cur = c.execute(sql, (pid,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    return db.q(sql, (pid,))


def held_by_batch(c=None) -> dict[int, float]:
    return {}


def fefo(c, pid: str, qty: float, day: str) -> tuple[list[tuple[int, float]], float]:
    """Allocate from the earliest-expiring sellable batch first; same expiry → earlier arrival (spec 8.2).
    Expired batches and batches without an expiry date are skipped (paused, spec 13.1)."""
    out, need = [], qty
    for b in batches_of(pid, c):
        if need <= 1e-9:
            break
        if not b["expiry"] or b["expiry"] < day:
            continue
        take = min(b["qty"], need)
        out.append((b["id"], take))
        need -= take
    return out, need


def batch_status(b: dict, product: dict, today: date) -> str:
    if not b.get("expiry"):
        return "缺效期"
    exp = D(b["expiry"])
    if exp < today:
        return "過期"
    thr, need_input = store.threshold_for(product)
    if thr is not None and not need_input and (exp - today).days <= thr:
        return "即期"
    return "正常"


# ---------------- retail (POS) posting at close ----------------

def post_retail(c, day: str, actor: str = "打烊作業") -> dict:
    rows = c.execute("SELECT product_id, SUM(qty) FROM pos_lines WHERE date=? GROUP BY product_id", (day,)).fetchall()
    posted, short = 0, []
    for pid, q in rows:
        if q is None or abs(q) < 1e-9:
            continue
        if c.execute("SELECT 1 FROM inv_events WHERE uid LIKE ?", (f"pos:{day}:{pid}:%",)).fetchone():
            continue  # already booked (re-import / second click)
        if q > 0:
            alloc, left = fefo(c, pid, q, day)
            for i, (bid, take) in enumerate(alloc):
                event(c, f"pos:{day}:{pid}:{i}", day, "零售出貨", pid, bid, -take, f"POS {day}", actor)
            if left > 1e-9:
                event(c, f"pos:{day}:{pid}:short", day, "零售出貨（帳上不足）", pid, None, 0, f"POS {day}", actor,
                      f"POS 賣出比帳上多 {left:g}，請盤點")
                short.append((pid, left))
        else:  # net return → back to the latest batch
            bs = batches_of(pid, c)
            bid = bs[-1]["id"] if bs else None
            event(c, f"pos:{day}:{pid}:ret", day, "零售退貨", pid, bid, -q, f"POS {day}", actor)
        posted += 1
    return {"products": posted, "short": short}


# ---------------- pickups (spec 7) ----------------

def pickups_for(day: str) -> list[dict]:
    rows = db.q("SELECT o.*, c.name AS customer, c.type AS ctype FROM orders o JOIN customers c ON c.id=o.customer_id "
                "WHERE o.pickup_date=? AND o.status='已成立' ORDER BY o.delivery, c.name, o.id", (day,))
    for o in rows:
        o["lines"] = db.q("SELECT l.*, p.name, p.unit, p.supplier FROM order_lines l JOIN products p ON p.id=l.product_id "
                          "WHERE l.order_id=?", (o["id"],))
        o["pickup_status"] = o["pickup_status"] or "待取"
    return rows


def mark_pickup(order_id: str, status: str, picked: dict[int, float] | None = None, actor: str = "何小姐") -> None:
    """Mark an exception before close: 未取 / 部分取貨 (with quantities) / 待取 (undo)."""
    o = db.q1("SELECT * FROM orders WHERE id=?", (order_id,))
    if o["pickup_closed_at"]:
        raise OpsError("這張單已經打烊確認過了；要更正請用「補登未取」")
    with db.tx() as c:
        if status == "部分取貨":
            for lid, q in (picked or {}).items():
                c.execute("UPDATE order_lines SET picked=? WHERE id=? AND order_id=?", (q, lid, order_id))
        elif status in ("未取", "待取"):
            c.execute("UPDATE order_lines SET picked=NULL WHERE order_id=?", (order_id,))
        c.execute("UPDATE orders SET pickup_status=?, pickup_by=? WHERE id=?", (status, actor, order_id))
        audit(c, actor, f"標記{status}", order_id, o["pickup_status"], status)


def confirm_pickups(day: str, actor: str = "何小姐", default: bool = False) -> dict:
    """打烊確認 (or the 07:50 default). Unmarked orders become 已取 and stock is booked FEFO; 未取 becomes 寄放."""
    by = "系統預設" if default else "店員確認"
    done, held, partial, missed = [], [], [], []
    with db.tx() as c:
        orders = c.execute("SELECT o.id, o.customer_id, o.pickup_status, c.type FROM orders o JOIN customers c "
                           "ON c.id=o.customer_id WHERE o.pickup_date=? AND o.status='已成立' "
                           "AND o.pickup_closed_at IS NULL", (day,)).fetchall()
        for oid, cid, st, ctype in orders:
            st = st or "待取"
            if ctype == "零售":
                # 零售預訂：客人在門市結帳，POS 會扣庫存；這裡只結束保留，沒來拿的貨回到可售
                new = "未取" if st == "未取" else "已取"
                c.execute("UPDATE orders SET pickup_status=?, pickup_by=?, pickup_closed_at=? WHERE id=?",
                          (new, by if new == "已取" else actor, db.now_iso(), oid))
                (done if new == "已取" else missed).append(oid)
                continue
            lines = c.execute("SELECT id, product_id, qty, picked FROM order_lines WHERE order_id=?", (oid,)).fetchall()
            for lid, pid, qty, picked in lines:
                take = qty if st == "待取" else (picked or 0) if st == "部分取貨" else 0
                if take > 0:
                    alloc, left = fefo(c, pid, take, day)
                    for i, (bid, q) in enumerate(alloc):
                        event(c, f"pick:{oid}:{lid}:{i}", day, "批發出貨", pid, bid, -q, oid, actor, by)
                    if left > 1e-9:
                        event(c, f"pick:{oid}:{lid}:short", day, "批發出貨（帳上不足）", pid, None, 0, oid, actor,
                              f"帳上不足 {left:g}")
                rest = qty - take
                if rest > 1e-9:
                    c.execute("INSERT INTO holds(order_id,customer_id,product_id,qty,due_date,created_at,note) "
                              "VALUES (?,?,?,?,?,?,?)", (oid, cid, pid, rest, None, db.now_iso(),
                                                       "未取" if st == "未取" else "部分取貨餘量"))
                c.execute("UPDATE order_lines SET picked=? WHERE id=?", (take, lid))
            new = {"待取": "已取", "部分取貨": "部分取貨", "未取": "未取"}[st]
            c.execute("UPDATE orders SET pickup_status=?, pickup_by=?, pickup_closed_at=? WHERE id=?",
                      (new, by if new == "已取" else actor, db.now_iso(), oid))
            (done if new == "已取" else held if new == "未取" else partial).append(oid)
        audit(c, actor, "確認今日取貨" if not default else "系統預設已取", day, None,
              {"已取": done, "未取": held, "部分": partial})
    if default and done:
        notify.notify(f"pickup:{day}:default", "取貨未確認", "提醒", f"{day[5:]} 有 {len(done)} 張單由系統預設已取",
                      "打烊時沒有確認取貨，系統依預設轉成已取並扣庫存，請核對；客戶其實沒來可以補登未取。",
                      f"/pickups?day={day}")
    for oid in held:
        notify.notify(f"pickup:{oid}:held", "客戶未取", "提醒", f"{oid} 客戶沒來拿，貨轉為寄放",
                      "請聯絡客戶或安排改期；寄放的貨不能賣給別人，仍占庫位。", f"/pickups?day={day}")
    for oid in missed:
        notify.notify(f"pickup:{oid}:missed", "零售預訂未取", "資訊", f"{oid} 零售客人沒來拿",
                      "保留已取消，貨回到可售；需要的話請聯絡客人。", f"/pickups?day={day}")
    return {"done": done, "held": held, "partial": partial, "missed": missed}


def correct_not_picked(order_id: str, reason: str, actor: str = "何小姐") -> None:
    """事後更正：系統預設已取，其實沒來 → 加回庫存、轉寄放 (spec 7.2)."""
    if not reason.strip():
        raise OpsError("請寫原因")
    with db.tx() as c:
        o = c.execute("SELECT customer_id, pickup_status FROM orders WHERE id=?", (order_id,)).fetchone()
        evs = c.execute("SELECT uid, product_id, batch_id, qty, date FROM inv_events WHERE ref=? AND type='批發出貨'",
                        (order_id,)).fetchall()
        for uid, pid, bid, q, day in evs:
            event(c, f"undo:{uid}", db.today().isoformat(), "更正：補登未取", pid, bid, -q, order_id, actor, reason)
        for lid, pid, picked in c.execute("SELECT id, product_id, picked FROM order_lines WHERE order_id=?",
                                          (order_id,)).fetchall():
            if picked:
                c.execute("INSERT INTO holds(order_id,customer_id,product_id,qty,created_at,note) VALUES (?,?,?,?,?,?)",
                          (order_id, o[0], pid, picked, db.now_iso(), f"補登未取：{reason}"))
            c.execute("UPDATE order_lines SET picked=0 WHERE id=?", (lid,))
        c.execute("UPDATE orders SET pickup_status='未取', pickup_by=? WHERE id=?", (actor, order_id))
        audit(c, actor, "補登未取", order_id, o[1], {"status": "未取", "reason": reason})
    notify.resolve_prefix(f"pickup:")


def release_hold(hold_id: int, qty: float, actor: str = "何小姐") -> None:
    """客戶回來領走寄放的貨：實際領走才出庫."""
    with db.tx() as c:
        h = c.execute("SELECT order_id, product_id, qty, released FROM holds WHERE id=?", (hold_id,)).fetchone()
        qty = min(qty, h[2] - h[3])
        day = db.today().isoformat()
        n = c.execute("SELECT COUNT(*) FROM inv_events WHERE uid LIKE ?", (f"hold:{hold_id}:%",)).fetchone()[0]
        alloc, left = fefo(c, h[1], qty, day)
        for i, (bid, q) in enumerate(alloc):
            event(c, f"hold:{hold_id}:{n}:{i}", day, "寄放領回", h[1], bid, -q, h[0], actor)
        c.execute("UPDATE holds SET released=released+? WHERE id=?", (qty, hold_id))
        c.execute("UPDATE order_lines SET picked=COALESCE(picked,0)+? WHERE order_id=? AND product_id=?",
                  (qty, h[0], h[1]))
        audit(c, actor, "寄放領回", str(hold_id), None, qty)


# ---------------- receiving (spec 12.2) ----------------

def receive(po_id: str, lines: dict[int, tuple[float, str | None]], actor: str = "何小姐", note: str = "") -> dict:
    """lines: {po_line_id: (received packs, expiry ISO or None)}. Partial receipts keep the rest in transit."""
    day = db.today().isoformat()
    got = []
    with db.tx() as c:
        for lid, (qty, expiry) in lines.items():
            if qty <= 0:
                continue
            row = c.execute("SELECT product_id, cases*case_qty - received_qty, eta FROM po_lines WHERE id=? AND po_id=?",
                            (lid, po_id)).fetchone()
            if not row:
                continue
            pid, remaining, eta = row
            n = c.execute("SELECT COUNT(*) FROM batches WHERE product_id=? AND arrival=?", (pid, day)).fetchone()[0]
            lot = f"{pid}-{day[5:7]}{day[8:10]}" + (f"-{n + 1}" if n else "")
            cur = c.execute("INSERT INTO batches(product_id,lot,arrival,expiry,owner,source,created_at) "
                            "VALUES (?,?,?,?,?,?,?)", (pid, lot, day, expiry or None, "store", po_id, db.now_iso()))
            event(c, f"rcv:{po_id}:{lid}:{cur.lastrowid}", day, "實收", pid, cur.lastrowid, qty, po_id, actor, note)
            c.execute("UPDATE po_lines SET received_qty=received_qty+? WHERE id=?", (qty, lid))
            # arrival record for delay statistics
            sup = c.execute("SELECT s.name FROM purchase_orders o JOIN suppliers s ON s.code=o.supplier_code "
                            "WHERE o.id=?", (po_id,)).fetchone()[0]
            chg = c.execute("SELECT reason FROM po_changes WHERE po_id=? AND (product_id=? OR product_id IS NULL) "
                            "ORDER BY id DESC LIMIT 1", (po_id, pid)).fetchone()
            orig = c.execute("SELECT eta FROM purchase_orders WHERE id=?", (po_id,)).fetchone()[0]
            if day <= orig:
                cause = "ontime"
            elif chg and chg[0] in ("我方要求延後", "我方要求分批"):
                cause = "store"
            else:
                cause = "supplier"
            c.execute("INSERT INTO arrivals(rv,po,supplier,product_id,name,ordered_cases,received_cases,eta,actual,"
                      "actual_raw,remark,cause) VALUES (?,?,?,?,(SELECT name FROM products WHERE id=?),?,?,?,?,?,?,?)",
                      (f"RV-{po_id}-{day}", po_id, sup, pid, pid, None, None, orig, day, day, note, cause))
            got.append((pid, qty, lot))
        left = c.execute("SELECT COUNT(*) FROM po_lines WHERE po_id=? AND cases*case_qty - received_qty > 0.0001",
                         (po_id,)).fetchone()[0]
        status = "結案" if left == 0 else "部分到貨"
        c.execute("UPDATE purchase_orders SET status=? WHERE id=?", (status, po_id))
        audit(c, actor, "到貨登記", po_id, None, got)
    if status == "結案":
        notify.resolve_prefix(f"po:{po_id}:")
    return {"received": got, "status": status}


# ---------------- expiry handling (spec 13) ----------------

def dispose(batch_id: int, kind: str, qty: float, actor: str = "何小姐", reason: str = "") -> dict:
    """kind: 報廢 / 送善緣 / 降價出清 / 盤點更正(±)."""
    today = db.today()
    with db.tx() as c:
        b = c.execute("SELECT b.product_id, b.expiry, b.lot, COALESCE(SUM(e.qty),0) FROM batches b LEFT JOIN inv_events e "
                      "ON e.batch_id=b.id WHERE b.id=? GROUP BY b.id", (batch_id,)).fetchone()
        pid, exp, lot, have = b
        p = c.execute("SELECT cost FROM products WHERE id=?", (pid,)).fetchone()
        expired = bool(exp and exp < today.isoformat())
        if kind == "降價出清":
            c.execute("UPDATE batches SET clearance=1 WHERE id=?", (batch_id,))
            audit(c, actor, "降價出清", lot, None, None)
            return {"lot": lot, "kind": kind}
        if kind == "送善緣" and expired:
            raise OpsError("過期的批次只能報廢")
        if kind in ("報廢", "送善緣") and qty > have + 1e-9:
            raise OpsError(f"這個批次只剩 {have:g}")
        n = c.execute("SELECT COUNT(*) FROM inv_events WHERE batch_id=? AND type=?", (batch_id, kind)).fetchone()[0]
        signed = qty if kind == "盤點更正" else -qty
        cost = (p[0] or 0) * qty if kind in ("報廢", "送善緣") else None
        event(c, f"{kind}:{batch_id}:{n}", today.isoformat(), kind, pid, batch_id, signed, lot, actor, reason, cost)
        audit(c, actor, kind, lot, have, have + signed)
    return {"lot": lot, "kind": kind, "qty": qty, "cost": cost, "before": have, "after": have + signed}


def set_expiry(batch_id: int, expiry: str, actor: str = "何小姐") -> None:
    with db.tx() as c:
        old = c.execute("SELECT expiry FROM batches WHERE id=?", (batch_id,)).fetchone()[0]
        c.execute("UPDATE batches SET expiry=? WHERE id=?", (expiry, batch_id))
        audit(c, actor, "補填到期日", str(batch_id), old, expiry)


# ---------------- close of day (spec 2.3) ----------------

def close_day(day: str, actor: str = "何小姐") -> dict:
    if not db.q1("SELECT 1 AS x FROM pos_lines WHERE date=?", (day,)):
        raise OpsError(f"還沒有 {day} 的 POS 資料，請先上傳")
    res = {}
    with db.tx() as c:
        res["retail"] = post_retail(c, day, actor)
    res["pickups"] = confirm_pickups(day, actor)
    db.set_setting("last_closed_date", day)
    return res


def simulate_pos(day: str) -> int:
    """Demo helper: create a plausible POS day from the forecast (rounded), marked 模擬."""
    from .engine import Context
    ctx = Context(today=D(day))
    lines = []
    for pid, p in ctx.products.items():
        if p["category"] == "拜拜糕粿":
            continue
        q, _, _, _ = ctx.retail(p, D(day))
        n = int(math.floor(q + 0.5))
        if n > 0:
            lines.append((pid, p, n))
    with db.tx() as c:
        if c.execute("SELECT 1 FROM pos_lines WHERE date=?", (day,)).fetchone():
            return 0
        cur = c.execute("INSERT INTO pos_imports(filename,sha,imported_at,rows,kept,dup_rows,date_from,date_to,note) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (f"模擬POS_{day}.csv", "simulated", db.now_iso(), len(lines),
                                                      len(lines), 0, day, day, "依預估產生的模擬資料"))
        for i, (pid, p, n) in enumerate(lines, 1):
            c.execute("INSERT INTO pos_lines(import_id,line_no,date,time,receipt,product_id,name,qty,price,amount,note) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (cur.lastrowid, i, day, "20:00", f"{day[5:7]}{day[8:10]}-SIM",
                                                         pid, p["name"], n, p["retail"], n * (p["retail"] or 0), "模擬"))
    return len(lines)


def advance_day(actor: str = "何小姐") -> str:
    """Demo: move the system date to the next day (after closing)."""
    nxt = (db.today() + timedelta(1)).isoformat()
    db.set_setting("app_today", nxt)
    return nxt
