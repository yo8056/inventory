"""Replenishment suggestions (spec ch.11) and freezer delay suggestions (spec 9.3)."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta

from .. import db
from . import store
from .engine import CONSIGN, Context, Sim, festival_coef, in_season


def moq_of(p: dict) -> int:
    try:
        return int(float(p["moq"]))
    except (TypeError, ValueError):
        return 0


def fmt(x: float, n: int = 2) -> str:
    return f"{x:,.{n}f}"


def md(d: date) -> str:
    return f"{d.month}/{d.day}"


@dataclass
class Suggestion:
    pid: str
    name: str
    supplier: str
    supplier_code: str
    unit: str
    case_qty: int
    unit_cost: float
    order_date: date
    arrive: date
    lead: int
    lead_note: str
    avg: float
    arrive_coef: float
    before_stock: float
    demand7: float
    safety8: float
    need: float
    cases: int
    qty: int
    reason: str
    latest_order: date | None
    rule: str                    # 一般 / 旺季提前 / 不用叫
    manual: bool = False         # 冷藏上限不足最低訂購量，交何小姐判斷
    cap: float | None = None
    late: bool = False           # 已過最晚下單日 → 缺貨風險
    steps: list = field(default_factory=list)

    @property
    def amount(self) -> float:
        return self.qty * (self.unit_cost or 0)


def _stock_before(s: Sim, d: date, ctx: Context) -> float:
    prev = d - timedelta(1)
    if s.has(prev):
        return s.at(prev).close
    return s.rows[0].open  # D is today: the stock we have now


def _season_start(p: dict, ctx: Context, within: int = 30) -> date | None:
    for i in range(1, within + 1):
        d = ctx.today + timedelta(i)
        if in_season(p, d, ctx.rules) and not in_season(p, d - timedelta(1), ctx.rules):
            return d
    return None


def suggest_one(ctx: Context, pid: str) -> Suggestion | None:
    p = ctx.products[pid]
    if p["category"] == CONSIGN:
        return None
    s = ctx.sim(pid)
    lead = ctx.leads[p["supplier_code"]]
    today = ctx.today
    season_now = in_season(p, today, ctx.rules)
    L = lead.days + (1 if season_now else 0)
    lead_note = f"{p['supplier']}基本 {lead.base} 天"
    if lead.correction:
        lead_note += f"，最近 3 批平均晚 {lead.avg_delay:.2f} 天，加 {lead.correction} 天"
    elif lead.avg_delay is not None:
        lead_note += f"（最近 3 批平均晚 {lead.avg_delay:.2f} 天，未達 3 天不修正）"
    if lead.review:
        lead_note += f"；{lead.review}"
    if season_now:
        lead_note += "，下單日在旺季內 +1 天"

    d_gen = today + timedelta(L)
    gen_trigger = s.has(d_gen) and s.at(d_gen).close < s.at(d_gen).safety - 1e-9

    # first day the stock would drop below safety without a new order
    breach = next((r.day for r in s.rows[:31] if r.close < r.safety - 1e-9 or r.short > 1e-9), None)

    rule = "不用叫"
    arrive, order_day = d_gen, today
    latest = None
    late = False
    F = _season_start(p, ctx)
    season_trigger = False
    if F and s.has(F) and s.at(F).close < s.at(F).safety - 1e-9:
        season_trigger = True
        d_s = F - timedelta(1)
        latest_s = d_s - timedelta(lead.days)
        latest = latest_s
        if not gen_trigger or latest_s <= today:
            rule = "旺季提前"
            if latest_s >= today:
                arrive, order_day = d_s, latest_s
            else:
                arrive, order_day, late = d_gen, today, True
    if gen_trigger and rule == "不用叫":
        rule = "一般"
    if breach and not season_trigger:
        latest = breach - timedelta(L)
    elif breach and season_trigger and breach < F:
        latest = min(latest, breach - timedelta(L))
    if latest is not None and latest < today and rule != "不用叫":
        late = True

    window = [arrive + timedelta(i) for i in range(7)]
    demand7 = sum(s.at(d).retail + s.at(d).wholesale for d in window if s.has(d))
    d8 = arrive + timedelta(7)
    safety8 = s.at(d8).safety if s.has(d8) else 0.0
    before = _stock_before(s, arrive, ctx)
    need = demand7 + safety8 - before
    case = int(p["case_qty"] or 1)
    moq = moq_of(p)
    cases = 0
    cap = None
    manual = False
    steps = []
    thr, need_input = store.threshold_for(p)
    if rule != "不用叫" and need > 1e-9:
        cases = max(math.ceil(need / case - 1e-9), moq)
        if p["storage"] == "冷藏" and thr is not None and not need_input:
            try:
                shelf = int(float(p["shelf_days"]))
            except (TypeError, ValueError):
                shelf = 0
            last_normal = arrive + timedelta(shelf - 1 - thr - 1)
            cap_days = [arrive + timedelta(i) for i in range((last_normal - arrive).days + 1)]
            cap = max(0.0, sum(s.at(d).retail + s.at(d).wholesale for d in cap_days if s.has(d)) - before)
            if need > cap + 1e-9:
                capped = math.floor(cap / case + 1e-9)
                steps.append(f"冷藏上限：{md(arrive)} 到 {md(last_normal) if cap_days else md(arrive)}（轉即期前一天）"
                             f"可賣 {fmt(cap + before)}，扣前晚 {fmt(before)} 後上限 {fmt(cap)}，往下取整 {capped} 箱")
                cases = capped
                if cases < moq:
                    cases = 0
                    manual = True
    elif rule != "不用叫":
        rule = "不用叫"
    qty = cases * case

    coef_arrive = festival_coef(p, arrive, ctx.rules)[0]
    avg = s.avg.value
    if rule == "不用叫":
        r = s.at(d_gen) if s.has(d_gen) else s.rows[-1]
        reason = (f"日均 {fmt(avg)}{p['unit']}。{md(d_gen)} 到貨日估剩 {fmt(r.close)}，不低於安全量 {fmt(r.safety)}，今天不用叫。")
        if latest:
            reason += f"最晚 {md(latest)} 前下單。"
    else:
        head = ""
        if rule == "旺季提前" and F:
            fr = s.at(F)
            head = (f"{md(F)} 旺季首日（×{festival_coef(p, F, ctx.rules)[0]:g}）估剩 {fmt(fr.close)}，低於安全量 "
                    f"{fmt(fr.safety)}，應在 {md(arrive)} 收妥。")
        else:
            ar = s.at(arrive)
            head = f"{md(arrive)} 到貨日估剩 {fmt(ar.close)}，低於安全量 {fmt(ar.safety)}。"
        reason = (f"日均 {fmt(avg)}{p['unit']}（28 日）。{head}七天需求 {fmt(demand7)}，加安全量 {fmt(safety8)}，"
                  f"扣前晚 {fmt(before)}，差 {fmt(need)}{p['unit']}；")
        if manual:
            reason += f"冷藏上限只剩 {fmt(cap or 0)}，不足最低訂購量 {moq} 箱，填 0 箱，交何小姐判斷。"
        else:
            reason += f"每箱 {case}{p['unit']}，建議向{p['supplier'].replace('食品', '').replace('素食', '').replace('實業', '').replace('貿易', '')}叫 {cases} 箱、{qty}{p['unit']}。"
            if cases == moq and math.ceil(need / case - 1e-9) < moq:
                reason += f"（補到最低訂購量 {moq} 箱）"
        if late:
            reason += " 已經過了最晚下單日，列為缺貨風險，可考慮延誤的三種處理方式。"
    if need_input and p["storage"] == "冷藏":
        reason += f" 即期門檻需填寫（{p['category']}），冷藏上限未套用。"
    steps = [f"28 日零售日均 {fmt(avg)}（{s.avg.total:g} ÷ 28，{s.avg.days[0] if s.avg.days else ''}–"
             f"{s.avg.days[-1] if s.avg.days else ''}）",
             f"前置天數 {L} 天：{lead_note}",
             f"到貨日 {md(arrive)}，係數 ×{coef_arrive:g}；7 天需求 {fmt(demand7)}（含確認批發）",
             f"到貨前一晚結存 {fmt(before)}；第 8 天（{md(d8)}）安全量 {fmt(safety8)}",
             f"應補量 {fmt(need)} → {cases} 箱 × {case} = {qty}{p['unit']}"] + steps
    return Suggestion(pid, p["name"], p["supplier"], p["supplier_code"], p["unit"], case, p["cost"] or 0, order_day,
                      arrive, L, lead_note, avg, coef_arrive, before, demand7, safety8, need, cases, qty, reason,
                      latest, rule, manual, cap, late, steps)


def suggestions(ctx: Context | None = None) -> list[Suggestion]:
    ctx = ctx or Context()
    out = [suggest_one(ctx, pid) for pid in ctx.products]
    return [s for s in out if s]


# ---------------------------------------------------------------- freezer delay suggestions (9.3)

def freezer_delay_plan(ctx: Context | None = None, look: int = 14) -> dict | None:
    ctx = ctx or Context()
    fz = store.get("freezer")
    warn = int(fz["warn"])
    days = ctx.freezer(look)
    over = next((r for r in days if r["peak"] > warn), None)
    if not over:
        return None
    X = over["day"]
    cands = []
    for pid in ctx.frozen_ids():
        for t in ctx.transit.get(pid, []):
            eta = date.fromisoformat(t["eta"])
            if eta < ctx.today or eta > X:
                continue
            base = ctx.sim(pid)
            qty = t["cases"] * t["case_qty"] - t["received_qty"]
            without = ctx.sim(pid, shift=(t["id"], ctx.today + timedelta(60)))
            latest = None
            for r in without.rows:
                if r.day < eta:
                    continue
                if r.close < r.safety - 1e-9 or r.short > 1e-9:
                    break
                latest = r.day
            if latest is None or latest <= eta:
                continue
            cands.append({"line": t, "pid": pid, "name": ctx.products[pid]["name"], "po": t["po"],
                          "supplier": ctx.products[pid]["supplier"], "cases": t["cases"], "qty": qty, "eta": eta,
                          "latest": latest, "can_delay": (latest - eta).days})
    cands.sort(key=lambda c: (-c["can_delay"], -c["cases"]))
    chosen = []
    overrides: dict[str, Sim] = {}
    shifts: dict[str, list] = {}
    cur = days
    for c in cands:
        if next(r for r in cur if r["day"] == X)["peak"] <= warn:
            break
        # try the latest date first, then earlier, so the new day stays within the warning line
        placed = None
        for k in range(c["can_delay"], 0, -1):
            nd = c["eta"] + timedelta(k)
            trial = dict(overrides)
            sh = shifts.get(c["pid"], []) + [(c["line"]["id"], nd)]
            trial[c["pid"]] = _multi_shift(ctx, c["pid"], sh)
            fz_days = ctx.freezer(look, trial)
            if next((r for r in fz_days if r["day"] == nd), {"peak": 0})["peak"] <= warn:
                placed, overrides, shifts[c["pid"]], cur = nd, trial, sh, fz_days
                break
        if placed:
            chosen.append(dict(c, new_eta=placed))
    after = next(r for r in cur if r["day"] == X)["peak"]
    by_sup: dict[str, dict] = {}
    for c in chosen:
        g = by_sup.setdefault(c["supplier"], {"supplier": c["supplier"], "cases": 0, "items": [], "new": c["new_eta"],
                                             "po": set()})
        g["cases"] += c["cases"]
        g["items"].append(c)
        g["po"].add(c["po"])
        g["new"] = min(g["new"], c["new_eta"])
    sentences = []
    for g in by_sup.values():
        items = "、".join(f"{c['name']} {c['cases']:g} 箱（到 {md(c['new_eta'])}）" for c in g["items"])
        sentences.append({"supplier": g["supplier"], "cases": g["cases"], "items": g["items"],
                          "text": f"建議請{g['supplier']}把 {g['cases']:g} 箱延後送：{items}",
                          "message": f"您好，我是睦和素食商行何小姐。因為冷凍庫容量不足，原訂 {md(X)} 到貨的 "
                                     + "、".join(f"{c['name']} {c['cases']:g} 箱" for c in g["items"])
                                     + f"，麻煩改到 {md(g['new'])} 再送，其餘照原訂時間，謝謝！"})
    return {"day": X, "before": over["peak"], "after": after, "warn": warn, "moves": chosen, "groups": sentences,
            "remaining": max(0, after - warn), "candidates": cands, "days_before": days, "days_after": cur}


def _multi_shift(ctx: Context, pid: str, shifts: list) -> Sim:
    return ctx.sim(pid, shift=tuple(shifts))


def shortage_risks(ctx: Context) -> list[dict]:
    """「叫貨也來不及」：today .. today+lead 之間就會賣光 [13:50]."""
    out = []
    for pid, p in ctx.products.items():
        if p["category"] == CONSIGN:
            continue
        s = ctx.sim(pid)
        L = ctx.leads[p["supplier_code"]].days
        for r in s.rows[: L + 1]:
            if r.short > 1e-9 or (r.close <= 1e-9 and (r.retail + r.wholesale) > 1e-9):
                out.append({"pid": pid, "name": p["name"], "supplier": p["supplier"], "day": r.day, "short": r.short,
                            "lead": L, "left": (r.day - ctx.today).days})
                break
    return out
