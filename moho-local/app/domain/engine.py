"""Calculation engine shared by every screen, the Excel files and the morning report
(spec ch.8–11). One day-by-day simulation per product; nothing is computed twice.

Conventions
- "today" is the first day whose POS has not been closed (last_closed_date + 1).
- Arrivals are received before shipments (spec 9.1 試算前提); overdue in-transit counts as today.
- Stock never goes below 0; the unmet part is recorded as shortage (spec 11.2).
- Numbers keep full precision; rounding happens only for display.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache

from .. import db
from . import store

HORIZON = 45
CONSIGN = "拜拜糕粿"


def D(s: str) -> date:
    return date.fromisoformat(s[:10])


def days(start: date, n: int) -> list[date]:
    return [start + timedelta(i) for i in range(n)]


# ---------------------------------------------------------------- calendar

def last_closed() -> date:
    v = db.get_setting("last_closed_date") or "2026-09-13"
    return D(v)


def first_open_day() -> date:
    return last_closed() + timedelta(1)


def coef_rules() -> list[dict]:
    rules = db.q("SELECT * FROM coef_rules ORDER BY id")
    sucai = set(store.get("sucai_categories"))
    for r in rules:
        cats = set()
        for c in db.jload(r["categories"], []):
            if c == "@素料":
                cats |= sucai
            elif c.startswith("@"):
                cats.add(c)  # product-name rule, e.g. @佛跳牆
            else:
                cats.add(c)
        r["cats"] = cats
    return rules


def _applies(rule: dict, product: dict) -> bool:
    return product["category"] in rule["cats"] or ("@" + product["name"]) in rule["cats"]


def festival_coef(product: dict, d: date, rules: list[dict] | None = None) -> tuple[float, list[str]]:
    """Max of the applicable factors (spec 10.2: 取最大值，不相乘). Consignment cakes: 1."""
    if product["category"] == CONSIGN:
        return 1.0, []
    rules = rules if rules is not None else coef_rules()
    hits = [(r["factor"], r["name"]) for r in rules if r["start"] <= d.isoformat() <= r["end"] and _applies(r, product)]
    if not hits:
        return 1.0, []
    f = max(h[0] for h in hits)
    return f, [n for v, n in hits if v == f]


def in_season(product: dict, d: date, rules=None) -> bool:
    return festival_coef(product, d, rules)[0] > 1.0


def excluded_days() -> dict[str, str]:
    """Dates removed from the 28-day average with the reason (spec 10.1)."""
    out: dict[str, str] = {}
    fest = db.q("SELECT * FROM festivals")
    for f in fest:
        if f["is_bai"]:
            out[f["date"]] = f"{f['name']}（拜拜日）"
    s = next((f["date"] for f in fest if f["name"].startswith("開鬼門")), None)
    e = next((f["date"] for f in fest if f["name"].startswith("關鬼門")), None)
    if s and e:
        for d in days(D(s), (D(e) - D(s)).days + 1):
            out.setdefault(d.isoformat(), "農曆七月")
        for d in days(D(e) + timedelta(1), 14):
            out.setdefault(d.isoformat(), "七月結束後 14 天")
    for f in fest:  # the big festivals themselves (清明 is a 拜拜日 too)
        if f["name"].split("（")[0] in ("春節", "清明", "端午", "中元", "中秋"):
            out.setdefault(f["date"], f["name"])
    return out


# ---------------------------------------------------------------- products & POS

@dataclass
class Product:
    row: dict

    def __getitem__(self, k):
        return self.row[k]

    @property
    def id(self):
        return self.row["id"]


def products(include_consign: bool = True) -> list[dict]:
    rows = db.q("SELECT * FROM products WHERE active=1 ORDER BY id")
    return [r for r in rows if include_consign or r["category"] != CONSIGN]


def pos_days() -> set[str]:
    return {r["date"] for r in db.q("SELECT DISTINCT date FROM pos_lines")}


def daily_sales(until: date) -> dict[str, dict[str, float]]:
    """{product: {date: net qty}} excluding lines the owner excluded (spec 10.6)."""
    out: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in db.q("SELECT date, product_id, SUM(qty) AS q FROM pos_lines WHERE excluded=0 AND date<=? "
                  "GROUP BY date, product_id", (until.isoformat(),)):
        out[r["product_id"]][r["date"]] = r["q"]
    return out


def qualifying_days(before: date, n: int = 28) -> tuple[list[str], list[str], dict[str, str]]:
    """Last n qualifying business days before `before`. Returns (days, missing_days, skipped{day: reason})."""
    have = pos_days()
    excl = excluded_days()
    first = min(have) if have else before.isoformat()
    out, missing, skipped = [], [], {}
    d = before - timedelta(1)
    while len(out) < n and d.isoformat() >= first:
        k = d.isoformat()
        if k in excl:
            skipped[k] = excl[k]
        elif k not in have:
            missing.append(k)
        else:
            out.append(k)
        d -= timedelta(1)
    return sorted(out), missing, skipped


@dataclass
class Avg:
    value: float
    total: float
    days: list[str]
    note: str = ""


def daily_averages(today: date | None = None) -> dict[str, Avg]:
    today = today or first_open_day()
    qd, missing, _ = qualifying_days(today)
    sales = daily_sales(today - timedelta(1))
    out = {}
    for p in products():
        tot = sum(sales.get(p["id"], {}).get(d, 0.0) for d in qd)
        note = "" if len(qd) >= 28 else f"有效日只有 {len(qd)} 天"
        out[p["id"]] = Avg(tot / 28 if qd else 0.0, tot, qd, note)
    return out


def weekday_coefs(today: date | None = None) -> dict[str, list[float]]:
    """Spec 10.5: per-product weekday factors from the same 28 days, normalised to sum 7.
    Low-volume products fall back to their category, then to the whole store."""
    today = today or first_open_day()
    qd, _, _ = qualifying_days(today)
    sales = daily_sales(today - timedelta(1))
    bulk = {(r["date"], r["product_id"]) for r in db.q("SELECT date, product_id FROM pos_lines WHERE note LIKE '%大量%'")}

    def coefs(vals_by_day: dict[str, float]) -> list[float] | None:
        tot = sum(vals_by_day.get(d, 0) for d in qd)
        if tot < 28:
            return None
        per = defaultdict(list)
        for d in qd:
            per[D(d).weekday()].append(vals_by_day.get(d, 0))
        avg = tot / len(qd)
        raw = [(sum(per[w]) / len(per[w]) / avg) if per[w] else 1.0 for w in range(7)]
        s = sum(raw)
        return [x * 7 / s for x in raw]

    prods = products(include_consign=False)
    store_tot: dict[str, float] = defaultdict(float)
    cat_tot: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for p in prods:
        for d, q in sales.get(p["id"], {}).items():
            if (d, p["id"]) in bulk:
                continue
            store_tot[d] += q
            cat_tot[p["category"]][d] += q
    store_c = coefs(store_tot) or [1.0] * 7
    out = {}
    for p in prods:
        out[p["id"]] = coefs(sales.get(p["id"], {})) or coefs(cat_tot[p["category"]]) or store_c
    out["_store"] = store_c
    return out


# ---------------------------------------------------------------- lead time

@dataclass
class Lead:
    base: int
    correction: int
    avg_delay: float | None
    batches: list[dict]
    review: str = ""

    @property
    def days(self) -> int:
        return self.base + self.correction


def _base_lead(text: str) -> int:
    t = (text or "").strip()
    if t in ("當天", "0"):
        return 0
    digits = "".join(ch for ch in t if ch.isdigit())
    return int(digits) if digits else 0


def lead_time(supplier_code: str) -> Lead:
    sup = db.q1("SELECT * FROM suppliers WHERE code=?", (supplier_code,))
    base = _base_lead(sup["lead_days"]) if sup else 0
    rows = db.q("SELECT rv, MAX(eta) eta, MAX(actual) actual, GROUP_CONCAT(DISTINCT cause) causes, "
                "MAX(remark) remark FROM arrivals WHERE supplier=? GROUP BY rv", (sup["name"] if sup else "",))
    batches = []
    for r in rows:
        if "store" in (r["causes"] or ""):
            continue  # 店家要求延後或分批，不算供應商的帳 [11:39]
        if not r["actual"] or not r["eta"]:
            continue
        late = max(0, (D(r["actual"]) - D(r["eta"])).days)
        batches.append({"rv": r["rv"], "eta": r["eta"], "actual": r["actual"], "late": late, "remark": r["remark"]})
    batches.sort(key=lambda b: (b["actual"], b["rv"]))
    last3 = batches[-3:]
    if len(last3) < 3:
        return Lead(base, 0, None, last3, "最近不足 3 批，先用基本天數，待覆核")
    avg = sum(b["late"] for b in last3) / 3
    corr = math.floor(avg + 0.5) if avg >= 3 else 0
    return Lead(base, corr, avg, last3)


# ---------------------------------------------------------------- stock state

def batch_balances() -> list[dict]:
    rows = db.q("SELECT b.*, COALESCE(SUM(e.qty),0) AS qty FROM batches b LEFT JOIN inv_events e ON e.batch_id=b.id "
                "GROUP BY b.id HAVING qty > 0.0001 ORDER BY b.product_id, b.expiry IS NULL, b.expiry, b.arrival, b.id")
    return rows


def holds_open() -> list[dict]:
    return db.q("SELECT * FROM holds WHERE qty - released > 0.0001")


def in_transit_lines() -> list[dict]:
    return db.q("SELECT l.*, o.supplier_code, o.status, o.id AS po, o.order_date FROM po_lines l "
                "JOIN purchase_orders o ON o.id=l.po_id WHERE o.status IN ('在途','部分到貨') "
                "AND l.cases*l.case_qty - l.received_qty > 0.0001")


RETAIL = "零售"


def wholesale_due() -> list[dict]:
    """Confirmed wholesale quantities still to ship (spec 9.1: 依最新核准的交期).
    零售預訂不在這裡：那些量本來就在零售日均裡，只保留庫存、不另外加需求（店方決議）。"""
    return db.q("SELECT o.id AS order_id, o.customer_id, o.pickup_date, l.product_id, "
                "l.qty - COALESCE(l.picked,0) AS qty FROM order_lines l JOIN orders o ON o.id=l.order_id "
                "JOIN customers c ON c.id=o.customer_id "
                "WHERE o.status='已成立' AND o.pickup_closed_at IS NULL AND COALESCE(o.pickup_status,'待取') IN ('待取','部分取貨') "
                "AND c.type != '零售' AND l.qty - COALESCE(l.picked,0) > 0")


def retail_reserved() -> dict[str, float]:
    """零售預訂保留中的量（品項 → 數量）：不能賣給別人，客人來拿時走 POS 結帳。"""
    rows = db.q("SELECT l.product_id, SUM(l.qty) q FROM order_lines l JOIN orders o ON o.id=l.order_id "
                "JOIN customers c ON c.id=o.customer_id WHERE c.type='零售' AND o.status='已成立' "
                "AND o.pickup_closed_at IS NULL GROUP BY l.product_id")
    return {r["product_id"]: r["q"] for r in rows}


# ---------------------------------------------------------------- simulation

@dataclass
class DayRow:
    day: date
    open: float = 0.0
    arrive: float = 0.0
    retail: float = 0.0
    wholesale: float = 0.0
    close: float = 0.0          # sellable stock at close (what replenishment looks at)
    physical: float = 0.0       # incl. expired and customer-held goods (freezer, shelves)
    peak_physical: float = 0.0  # after receiving, before shipping
    short: float = 0.0
    safety: float = 0.0
    coef: float = 1.0
    coef_rules: list = field(default_factory=list)
    wd: float = 1.0
    near_expiry: float = 0.0
    expired: float = 0.0
    arrivals_detail: list = field(default_factory=list)
    wholesale_detail: list = field(default_factory=list)


@dataclass
class Sim:
    product: dict
    avg: Avg
    rows: list[DayRow]
    start: date

    def at(self, d: date) -> DayRow:
        return self.rows[(d - self.start).days]

    def has(self, d: date) -> bool:
        return 0 <= (d - self.start).days < len(self.rows)


class Context:
    """Everything the simulation needs, loaded once per request."""

    def __init__(self, today: date | None = None, model: str | None = None):
        self.today = today or first_open_day()
        self.rules = coef_rules()
        self.avgs = daily_averages(self.today)
        self.wd = weekday_coefs(self.today)
        self.model_by_cat = store.get("forecast_model")
        self.model = model  # force 'rule' / 'weekday' (validation); None = per settings
        self.products = {p["id"]: p for p in products()}
        self.batches = defaultdict(list)
        for b in batch_balances():
            self.batches[b["product_id"]].append(b)
        self.holds = defaultdict(list)
        for h in holds_open():
            self.holds[h["product_id"]].append(h)
        self.transit = defaultdict(list)
        for t in in_transit_lines():
            self.transit[t["product_id"]].append(t)
        self.whole = defaultdict(list)
        for w in wholesale_due():
            self.whole[w["product_id"]].append(w)
        self.leads = {c["code"]: lead_time(c["code"]) for c in db.q("SELECT code FROM suppliers")}
        self._sims: dict[tuple, Sim] = {}

    def wd_coef(self, p: dict, d: date) -> float:
        model = self.model or self.model_by_cat.get(p["category"], "rule")
        if model != "weekday":
            return 1.0
        return self.wd.get(p["id"], [1.0] * 7)[d.weekday()]

    def retail(self, p: dict, d: date) -> tuple[float, float, list[str], float]:
        f, names = festival_coef(p, d, self.rules)
        wd = self.wd_coef(p, d)
        return self.avgs[p["id"]].value * wd * f, f, names, wd

    def sim(self, pid: str, extra_arrivals: dict[date, float] | None = None,
            shift: tuple[int, date] | None = None) -> Sim:
        """Day-by-day projection. extra_arrivals adds proposed stock; shift=(po_line_id, new_eta) moves a line."""
        key = (pid, tuple(sorted((extra_arrivals or {}).items())), shift)
        if key in self._sims:
            return self._sims[key]
        p = self.products[pid]
        today = self.today
        sd = store.safety_days(p)
        thr, _need = store.threshold_for(p)
        if _need:
            thr = None  # 門檻需填寫：不判即期
        try:
            shelf = int(float(p["shelf_days"]))
        except (TypeError, ValueError):
            shelf = 3650
        # lots: [expiry or None, qty]; held stock tracked separately
        lots = [[(D(b["expiry"]) if b["expiry"] else None), b["qty"], b["lot"]] for b in self.batches.get(pid, [])]
        held = [[D(h["due_date"]) if h["due_date"] else None, h["qty"] - h["released"]] for h in self.holds.get(pid, [])]
        arrivals: dict[date, list] = defaultdict(list)
        moved = {}
        if shift:
            moved = dict(shift) if isinstance(shift[0], tuple) else {shift[0]: shift[1]}
        for t in self.transit.get(pid, []):
            eta = D(t["eta"])
            if t["id"] in moved:
                eta = moved[t["id"]]
            eta = max(eta, today)  # 逾期在途視為今天到 [06:33]
            arrivals[eta].append((t["cases"] * t["case_qty"] - t["received_qty"], t["po"]))
        for d, q in (extra_arrivals or {}).items():
            arrivals[d].append((q, "擬購"))
        whole: dict[date, list] = defaultdict(list)
        for w in self.whole.get(pid, []):
            pd = max(D(w["pickup_date"]), today)
            whole[pd].append((w["qty"], w["order_id"]))
        rows = []
        for d in days(today, HORIZON):
            r = DayRow(day=d)
            sellable = [l for l in lots if l[0] is None or l[0] >= d]
            r.open = sum(l[1] for l in sellable)
            for q, ref in arrivals.get(d, []):
                exp = d + timedelta(shelf - 1) if shelf < 3650 else None
                lots.append([exp, q, f"{ref}"])
                r.arrive += q
                r.arrivals_detail.append((ref, q))
            r.peak_physical = sum(l[1] for l in lots) + sum(h[1] for h in held)
            ret, f, names, wd = self.retail(p, d)
            r.retail, r.coef, r.coef_rules, r.wd = ret, f, names, wd
            r.wholesale = sum(q for q, _ in whole.get(d, []))
            r.wholesale_detail = whole.get(d, [])
            need = r.retail + r.wholesale
            # FEFO over sellable lots (no expiry date = paused, sold last)
            lots.sort(key=lambda l: (l[0] is None, l[0] or date.max))
            for l in lots:
                if need <= 1e-9:
                    break
                if l[0] is not None and l[0] < d:
                    continue
                take = min(l[1], need)
                l[1] -= take
                need -= take
            r.short = need
            lots = [l for l in lots if l[1] > 1e-9]
            held = [h for h in held if not (h[0] and h[0] <= d)]  # customer collects on the due date
            r.close = sum(l[1] for l in lots if l[0] is None or l[0] > d)
            r.expired = sum(l[1] for l in lots if l[0] is not None and l[0] <= d)
            r.physical = sum(l[1] for l in lots) + sum(h[1] for h in held)
            if thr is not None:
                r.near_expiry = sum(l[1] for l in lots if l[0] is not None and 0 <= (l[0] - d).days <= thr)
            r.safety = r.retail * sd if p["category"] != CONSIGN else 0.0
            rows.append(r)
        s = Sim(p, self.avgs[pid], rows, today)
        self._sims[key] = s
        return s

    # ---------------- freezer (spec 9.1) ----------------
    def frozen_ids(self) -> list[str]:
        return [pid for pid, p in self.products.items() if p["storage"] == "冷凍"]

    def freezer(self, n: int = 14, overrides: dict[str, Sim] | None = None) -> list[dict]:
        out = []
        sims = {pid: (overrides or {}).get(pid) or self.sim(pid) for pid in self.frozen_ids()}
        for i in range(n):
            d = self.today + timedelta(i)
            peak = close = 0
            for pid, s in sims.items():
                case = int(self.products[pid]["case_qty"] or 1)
                r = s.rows[i]
                peak += math.ceil(round(r.peak_physical, 6) / case) if r.peak_physical > 1e-9 else 0
                close += math.ceil(round(r.physical, 6) / case) if r.physical > 1e-9 else 0
            out.append({"day": d, "peak": peak, "close": close})
        return out

    def freezer_now(self) -> int:
        tot = 0
        for pid in self.frozen_ids():
            q = sum(b["qty"] for b in self.batches.get(pid, [])) + sum(h["qty"] - h["released"] for h in self.holds.get(pid, []))
            case = int(self.products[pid]["case_qty"] or 1)
            tot += math.ceil(round(q, 6) / case) if q > 1e-9 else 0
        return tot
