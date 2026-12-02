"""Calculation engine against the spec's acceptance numbers (spec ch.8–13, 20)."""
import math

from app import db
from app.domain import engine, ops, purchasing, replenish
from app.domain.engine import Context


def test_pos_import_counts():
    assert db.q1("SELECT COUNT(*) n FROM pos_lines")["n"] == 12557           # 8/3 重匯 86 列略過
    assert db.q1("SELECT COUNT(*) n FROM pos_lines WHERE qty<0")["n"] == 9    # 退貨保留
    assert db.q1("SELECT COUNT(*) n FROM pos_lines WHERE note LIKE '%大量%'")["n"] == 12


def test_daily_average_window_and_values():
    ctx = Context()
    qd, missing, _ = engine.qualifying_days(ctx.today)
    assert (qd[0], qd[-1], len(qd), missing) == ("2026-07-16", "2026-08-12", 28, [])
    assert ctx.avgs["A10"].total == 60 and ctx.avgs["C06"].total == 265 and ctx.avgs["A01"].total == 377


def test_weekday_coefficients_sum_to_seven():
    wd = engine.weekday_coefs()
    assert abs(sum(wd["_store"]) - 7) < 1e-9
    assert round(wd["_store"][0], 2) == 0.76 and round(wd["_store"][5], 2) == 1.24


def test_lead_time_fengya():
    L = engine.lead_time("A")
    assert [b["rv"] for b in L.batches] == ["RV0119", "RV0123", "RV0130"]
    assert [b["late"] for b in L.batches] == [0, 3, 4] and L.days == 3


def test_freezer_acceptance():
    ctx = Context()
    assert ctx.freezer_now() == 27
    d = {r["day"].isoformat(): r for r in ctx.freezer(3)}
    assert (d["2026-09-15"]["peak"], d["2026-09-15"]["close"]) == (94, 87)


def test_a10_and_c06():
    ctx = Context()
    s = ctx.sim("A10")
    assert round(s.rows[4].close, 2) == 17.93 and round(s.rows[4].safety, 2) == 22.5
    a = replenish.suggest_one(ctx, "A10")
    assert (a.order_date.isoformat(), a.arrive.isoformat(), round(a.need, 2), a.cases, a.qty, a.amount) == \
        ("2026-09-14", "2026-09-17", 42.07, 2, 48, 3360)
    assert a.latest_order == ctx.today
    c = replenish.suggest_one(ctx, "C06")
    assert c.cases == 0 and c.manual


def test_freezer_delay_plan_gets_under_warning():
    plan = replenish.freezer_delay_plan(Context())
    assert plan["before"] == 94 and plan["after"] <= 81


def test_overdue_three_pos_28_cases():
    od = purchasing.overdue()
    assert {o["id"] for o in od} == {"PO0907A", "PO0907F", "PO0908B"} and sum(o["cases"] for o in od) == 28


def test_substitute_list_and_greyed_out():
    r = purchasing.remedies("PO0912A", "A10")
    sub = next(o for o in r["options"] if o["key"] == "substitute")
    assert sub["available"] is False                      # 太平洋沒有做素烤肉串


def test_fefo_and_dispose_loss():
    ctx = Context()
    c06 = ops.batches_of("C06")
    assert [b["expiry"] for b in c06] == ["2026-09-16", "2026-09-17"]
    with db.tx() as c:
        alloc, left = ops.fefo(c, "C06", 10, "2026-09-14")
    assert alloc[0][1] == 8 and alloc[1][1] == 2 and left == 0   # 先出 9/16 到期的 8 包
    r = ops.dispose(c06[0]["id"], "報廢", 8)
    assert r["cost"] == 240 and r["after"] == 0
