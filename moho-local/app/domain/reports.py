"""Reports (spec ch.17), consignment ledger (ch.14) and forecast validation (10.5)."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from .. import db
from .engine import CONSIGN, D, Context, daily_sales, excluded_days, festival_coef, coef_rules, pos_days, products, \
    qualifying_days


def daily(day: date) -> dict:
    iso = day.isoformat()
    ev = db.q("SELECT e.type, e.product_id, p.name, p.unit, SUM(e.qty) q FROM inv_events e JOIN products p ON p.id=e.product_id "
              "WHERE e.date=? GROUP BY e.type, e.product_id ORDER BY e.product_id", (iso,))
    pickups = db.q("SELECT o.id, c.name, o.pickup_status, o.pickup_by FROM orders o JOIN customers c ON c.id=o.customer_id "
                   "WHERE o.pickup_date=? AND o.status='已成立'", (iso,))
    return {"day": day, "events": ev, "pickups": pickups,
            "pos_rows": db.q1("SELECT COUNT(*) n, SUM(qty) q FROM pos_lines WHERE date=?", (iso,)),
            "cutoff": db.get_setting("last_closed_date")}


def weekly(monday: date, by: str = "product") -> dict:
    sunday = monday + timedelta(6)
    rows = db.q("SELECT l.product_id, p.name, p.category, p.unit, SUM(l.qty) q, SUM(l.amount) amt FROM pos_lines l "
                "JOIN products p ON p.id=l.product_id WHERE l.date BETWEEN ? AND ? GROUP BY l.product_id ORDER BY q DESC",
                (monday.isoformat(), sunday.isoformat()))
    if by == "category":
        agg = defaultdict(lambda: {"q": 0, "amt": 0})
        for r in rows:
            agg[r["category"]]["q"] += r["q"]
            agg[r["category"]]["amt"] += r["amt"]
        rows = sorted(({"name": k, "q": v["q"], "amt": v["amt"], "unit": ""} for k, v in agg.items()),
                      key=lambda x: -x["q"])
    last = db.get_setting("last_closed_date")
    return {"monday": monday, "sunday": sunday, "rows": rows, "in_progress": sunday.isoformat() > (last or ""),
            "top": rows[:5], "bottom": [r for r in rows if r["q"] > 0][-5:][::-1]}


def losses(start: date | None = None, end: date | None = None) -> dict:
    start = start or date(2026, 1, 1)
    end = end or date(2099, 1, 1)
    rows = db.q("SELECT e.type, e.product_id, p.name, p.category, p.unit, -SUM(e.qty) q, SUM(e.cost) cost, "
                "GROUP_CONCAT(DISTINCT e.note) notes FROM inv_events e JOIN products p ON p.id=e.product_id "
                "WHERE e.type IN ('報廢','送善緣') AND e.date BETWEEN ? AND ? GROUP BY e.type, e.product_id "
                "ORDER BY cost DESC", (start.isoformat(), end.isoformat()))
    clear = db.q("SELECT b.lot, b.product_id, p.name FROM batches b JOIN products p ON p.id=b.product_id WHERE b.clearance=1")
    by_prod = defaultdict(float)
    for r in rows:
        by_prod[r["name"]] += r["cost"] or 0
    top3 = sorted(by_prod.items(), key=lambda x: -x[1])[:3]
    return {"rows": rows, "clearance": clear, "total_scrap": sum(r["cost"] or 0 for r in rows if r["type"] == "報廢"),
            "total_donate": sum(r["cost"] or 0 for r in rows if r["type"] == "送善緣"), "top3": top3}


def consignment() -> dict:
    rows = db.q("SELECT l.*, p.name FROM consign_ledger l JOIN products p ON p.id=l.product_id ORDER BY l.date, l.product_id")
    for r in rows:
        r["closing"] = r["received"] - r["wholesale"] - r["retail"] - r["returned"] + (r["adjust"] or 0)
        r["ok"] = abs(r["closing"]) < 1e-9
    fest = db.q("SELECT * FROM festivals WHERE is_bai=1 AND date >= ? ORDER BY date LIMIT 1", (db.today().isoformat(),))
    plan = None
    if fest:
        f = fest[0]
        fname = f["name"].split("（")[0]
        last = defaultdict(float)
        found = False
        for r in rows:
            if r["festival"] == fname:
                found = True
                last[r["product_id"]] = r["retail"]  # latest same festival wins (rows are in date order)
        whole = {r["product_id"]: r["q"] for r in db.q(
            "SELECT l.product_id, SUM(l.qty) q FROM order_lines l JOIN orders o ON o.id=l.order_id "
            "WHERE o.pickup_date=? AND o.status='已成立' GROUP BY l.product_id", (f["date"],))}
        items = []
        for p in products():
            if p["category"] != CONSIGN:
                continue
            items.append({"pid": p["id"], "name": p["name"], "whole": whole.get(p["id"], 0),
                          "last_retail": last.get(p["id"]) if found else None,
                          "suggest": whole.get(p["id"], 0) + (last.get(p["id"], 0) if found else 0)})
        plan = {"festival": f, "found": found, "items": items}
    return {"rows": rows, "plan": plan}


# ---------------- forecast validation (10.5) ----------------

def validation(weeks: int = 6) -> dict:
    """Back-test: for each past day, forecast with the data available before it; WAPE per week and category,
    rule version vs weekday version."""
    last = D(db.get_setting("last_closed_date") or "2026-09-13")
    have = pos_days()
    sales = daily_sales(last)
    rules = coef_rules()
    prods = [p for p in products() if p["category"] != CONSIGN]
    start = last - timedelta(weeks * 7 - 1)
    # cache averages / weekday factors per day (they only change when the 28-day window moves)
    from .engine import daily_averages, weekday_coefs
    res = defaultdict(lambda: defaultdict(lambda: {"abs_rule": 0.0, "abs_wd": 0.0, "act": 0.0}))
    for i in range((last - start).days + 1):
        d = start + timedelta(i)
        if d.isoformat() not in have:
            continue
        avgs = daily_averages(d)
        wds = weekday_coefs(d)
        wk = d - timedelta(d.weekday())
        for p in prods:
            act = sales.get(p["id"], {}).get(d.isoformat(), 0.0)
            f = festival_coef(p, d, rules)[0]
            fr = avgs[p["id"]].value * f
            fw = fr * wds.get(p["id"], [1] * 7)[d.weekday()]
            cell = res[wk.isoformat()][p["category"]]
            cell["abs_rule"] += abs(act - fr)
            cell["abs_wd"] += abs(act - fw)
            cell["act"] += act
    table = []
    for wk in sorted(res):
        for cat, v in sorted(res[wk].items()):
            if v["act"] <= 0:
                continue
            table.append({"week": wk, "category": cat, "rule": v["abs_rule"] / v["act"], "weekday": v["abs_wd"] / v["act"]})
    # 連續 4 週星期係數版誤差較低的品類
    streak = defaultdict(int)
    for wk in sorted(res)[-4:]:
        for cat, v in res[wk].items():
            if v["act"] > 0 and v["abs_wd"] < v["abs_rule"]:
                streak[cat] += 1
    eligible = sorted(c for c, n in streak.items() if n >= 4)
    return {"table": table, "eligible": eligible, "weeks": sorted(res)}
