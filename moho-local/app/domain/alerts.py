"""Alerts (spec 15.2), the notification refresh (15.3) and the morning report (15.1)."""
from __future__ import annotations

import threading
import time as _time
from datetime import date, datetime, timedelta

from .. import db, notify
from . import excelout, mailer, store
from .engine import CONSIGN, Context, D
from .ops import batch_status, confirm_pickups
from .purchasing import overdue
from .replenish import freezer_delay_plan, md, shortage_risks, suggestions


def compute(ctx: Context | None = None) -> dict:
    ctx = ctx or Context()
    today = ctx.today
    out: list[dict] = []
    risks = shortage_risks(ctx)
    for r in risks:
        out.append({"type": "缺貨風險", "date": r["day"], "pid": r["pid"], "name": r["name"], "supplier": r["supplier"],
                    "qty": round(r["short"], 1), "desc": f"剩 {r['left']} 天就會賣光，今天叫也要 {r['lead']} 天才到",
                    "action": "改叫另一家同款／請供應商先送一部分／跟客戶調整交期"})
    near, expired, missing = [], [], []
    for pid, bs in ctx.batches.items():
        p = ctx.products.get(pid)
        if not p or p["category"] == CONSIGN:
            continue
        for b in bs:
            st = batch_status(b, p, today)
            if st == "即期" and not b["clearance"]:
                near.append((p, b))
            elif st == "過期":
                expired.append((p, b))
            elif st == "缺效期":
                missing.append((p, b))
    near.sort(key=lambda x: x[1]["expiry"])
    for p, b in near:
        out.append({"type": "即期品", "date": D(b["expiry"]), "pid": p["id"], "name": p["name"], "supplier": p["supplier"],
                    "qty": b["qty"], "desc": f"批號 {b['lot']}，{md(D(b['expiry']))} 到期，剩 {(D(b['expiry']) - today).days} 天",
                    "action": "優先出貨（先出最早到期）；賣不完可降價出清或送善緣"})
    for p, b in expired:
        out.append({"type": "過期未處理", "date": D(b["expiry"]), "pid": p["id"], "name": p["name"],
                    "supplier": p["supplier"], "qty": b["qty"], "desc": f"批號 {b['lot']} 已過期，仍占庫位",
                    "action": "請報廢"})
    for o in overdue(today):
        out.append({"type": "在途逾期", "date": D(o["eta"]), "pid": "", "name": f"採購單 {o['id']}",
                    "supplier": o["supplier"], "qty": o["cases"], "desc": f"預計 {md(D(o['eta']))} 到，已晚 {o['days_late']} 天，"
                                                                          f"共 {o['cases']:g} 箱",
                    "action": "催貨；或在在途清單「改到貨日」"})
    for r in db.q("SELECT a.rv, a.po, a.supplier, MAX(a.eta) eta, MAX(a.actual) actual, MAX(a.remark) remark, "
                  "SUM(a.received_cases) cases FROM arrivals a WHERE a.cause='supplier' AND a.actual >= ? "
                  "GROUP BY a.rv ORDER BY actual", ((today - timedelta(7)).isoformat(),)):
        out.append({"type": "延誤", "date": D(r["eta"]), "pid": "", "name": f"到貨 {r['rv']}（{r['po']}）",
                    "supplier": r["supplier"], "qty": r["cases"],
                    "desc": f"預計 {md(D(r['eta']))}、實際 {md(D(r['actual']))} 到，晚 {(D(r['actual']) - D(r['eta'])).days} 天"
                            + (f"：{r['remark']}" if r["remark"] else ""), "action": "計入延誤統計，會影響前置天數修正"})
    fz = ctx.freezer(8)
    warn, cap = int(store.get("freezer")["warn"]), int(store.get("freezer")["capacity"])
    plan = freezer_delay_plan(ctx) if any(r["peak"] > warn for r in fz) else None
    for r in fz:
        if r["peak"] > warn:
            act = "；".join(g["text"] for g in plan["groups"]) if plan and plan["day"] == r["day"] else "見冷凍庫延後建議"
            out.append({"type": "冷凍庫將滿", "date": r["day"], "pid": "", "name": "冷凍庫", "supplier": "",
                        "qty": r["peak"], "desc": f"收貨尖峰 {r['peak']}／{cap} 箱，打烊 {r['close']} 箱"
                                                  + ("（超容）" if r["peak"] > cap else "（九成預警）"),
                        "action": act})
    for o in db.q("SELECT o.id, o.pickup_date, c.name FROM orders o JOIN customers c ON c.id=o.customer_id "
                  "WHERE o.pickup_by='系統預設' AND o.pickup_date >= ?", ((today - timedelta(3)).isoformat(),)):
        out.append({"type": "取貨未確認", "date": D(o["pickup_date"]), "pid": "", "name": f"{o['name']} {o['id']}",
                    "supplier": "", "qty": "", "desc": "打烊時沒有確認，系統預設已取並扣庫存",
                    "action": "請核對；客戶沒來可以補登未取"})
    for h in db.q("SELECT h.*, c.name, p.name AS pname FROM holds h JOIN customers c ON c.id=h.customer_id "
                  "JOIN products p ON p.id=h.product_id WHERE h.qty - h.released > 0"):
        out.append({"type": "客戶寄放", "date": today, "pid": h["product_id"], "name": h["pname"], "supplier": h["name"],
                    "qty": h["qty"] - h["released"], "desc": f"{h['order_id']} 未取，貨由門市保管、仍占庫位",
                    "action": "聯絡客戶或安排改期"})
    return {"alerts": out, "near": near, "expired": expired, "missing": missing, "risks": risks, "freezer": fz,
            "plan": plan, "overdue": overdue(today)}


def refresh_notifications(ctx: Context | None = None, res: dict | None = None) -> dict:
    """Keep the notification center in step with the data (spec 15.3); one notification per source."""
    ctx = ctx or Context()
    res = res or compute(ctx)
    today = ctx.today
    seen: set[str] = set()

    def n(key, kind, level, title, body, link):
        seen.add(key)
        notify.notify(key, kind, level, title, body, link)

    for o in res["overdue"]:
        n(f"po:{o['id']}:overdue", "在途逾期", "需處理", f"採購單 {o['id']} 逾期未到（{o['supplier']}）",
          f"預計 {md(D(o['eta']))}，已晚 {o['days_late']} 天，共 {o['cases']:g} 箱。", "/purchasing")
    for r in res["freezer"]:
        warn, cap = int(store.get("freezer")["warn"]), int(store.get("freezer")["capacity"])
        if r["peak"] > warn:
            n(f"freezer:{r['day']}", "冷凍庫將滿或超容", "需處理" if r["peak"] > cap else "提醒",
              f"{md(r['day'])} 冷凍庫尖峰 {r['peak']} 箱" + ("（超容）" if r["peak"] > cap else "（九成）"),
              f"打烊 {r['close']} 箱。系統已產生延後建議。", "/freezer")
    for p, b in res["near"]:
        n(f"expiry:{b['id']}:near", "即期", "提醒", f"{p['name']} {b['qty']:g}{p['unit']} 即期（{md(D(b['expiry']))} 到期）",
          f"批號 {b['lot']}。先出最早到期的；賣不完可降價出清或送善緣。", "/expiry")
    for p, b in res["expired"]:
        n(f"expiry:{b['id']}:expired", "過期未處理", "需處理", f"{p['name']} {b['qty']:g}{p['unit']} 已過期",
          f"批號 {b['lot']}，已停止出貨，請報廢。", "/expiry")
    for p, b in res["missing"]:
        n(f"expiry:{b['id']}:missing", "缺效期", "提醒", f"{p['name']} 批號 {b['lot']} 沒有到期日",
          f"{b['qty']:g}{p['unit']} 暫停自動配貨，請核對後補填。", "/expiry")
    for s in suggestions(ctx):
        if s.latest_order and s.latest_order <= today and s.rule != "不用叫":
            n(f"reorder:{s.pid}", "已到最晚下單日", "需處理",
              f"{s.name}（{s.supplier}）今天是最晚下單日" if s.latest_order == today else f"{s.name} 已過最晚下單日",
              s.reason, "/replenish")
    for r in res["risks"]:
        n(f"risk:{r['pid']}", "缺貨風險", "需處理", f"{r['name']} 叫貨也來不及（{md(r['day'])} 賣光）",
          "可用延誤的三種處理方式救。", "/replenish")
    thr = store.get("expiry_threshold")
    need = [p["category"] for p in ctx.products.values() if store.threshold_for(p)[1]]
    if need:
        n("settings:expiry", "設定待填", "提醒", "即期門檻需要填寫：" + "、".join(sorted(set(need))),
          "門檻大於等於保存天數，這些品類目前不套冷藏上限。", "/settings")
    missing_pos = []
    last = D(db.get_setting("last_closed_date") or "2026-09-13")
    if (today - last).days > 1:
        missing_pos = [(last + timedelta(i)).isoformat() for i in range(1, (today - last).days)]
        n("pos:missing", "POS 未上傳", "提醒", f"POS 缺 {len(missing_pos)} 日", "、".join(missing_pos), "/close")
    # auto-close notifications whose condition went away
    for row in db.q("SELECT dedup_key FROM notifications WHERE status='open' AND (dedup_key LIKE 'po:%:overdue' OR "
                    "dedup_key LIKE 'freezer:%' OR dedup_key LIKE 'expiry:%' OR dedup_key LIKE 'reorder:%' OR "
                    "dedup_key LIKE 'risk:%' OR dedup_key='settings:expiry' OR dedup_key='pos:missing')"):
        if row["dedup_key"] not in seen:
            notify.resolve(row["dedup_key"])
    return res


# ---------------- morning report (15.1) ----------------

def morning_text(res: dict, ctx: Context) -> tuple[str, str, list[str]]:
    today = ctx.today
    al = res["alerts"]
    cnt = {}
    for a in al:
        cnt[a["type"]] = cnt.get(a["type"], 0) + 1
    lines, line_items = [], []
    fz_over = [a for a in al if a["type"] == "冷凍庫將滿"]
    if fz_over:
        f = fz_over[0]
        plan = res["plan"]
        arr = sum(a for a in [0])
        s = f"{md(f['date'])} 冷凍庫估占 {f['qty']}／{store.get('freezer')['capacity']} 箱。"
        if plan:
            s += "；".join(g["text"] for g in plan["groups"]) + f"，{md(plan['day'])} 尖峰可降到 {plan['after']} 箱。"
        lines.append(s)
        line_items.append(f"{md(f['date'])} 冷凍庫會到 {f['qty']} 箱，要請廠商分批。")
    od = res["overdue"]
    if od:
        cases = sum(o["cases"] for o in od)
        lines.append(f"有 {len(od)} 張逾期採購單共 {cases:g} 箱要催：" + "、".join(f"{o['id']}（{o['supplier']}）" for o in od) + "。")
        line_items.append(f"有 {len(od)} 張叫的貨過期還沒到，共 {cases:g} 箱。")
    near = res["near"]
    if near:
        by = {}
        for p, b in near:
            by.setdefault(p["name"], []).append(b)
        parts = []
        for name, bs in by.items():
            tot = sum(b["qty"] for b in bs)
            order = "，再出 ".join(f"{md(D(b['expiry']))} 到期的 {b['qty']:g}" for b in bs)
            parts.append(f"{name} {tot:g} 即期，先出 {order}")
        lines.append("；".join(parts) + "。")
        p0, bs0 = list(by.items())[0]
        line_items.append(f"{p0} {sum(b['qty'] for b in bs0):g} 快到期，先賣 {md(D(bs0[0]['expiry']))} 到期的。")
    if res["missing"]:
        lines.append("；".join(f"{p['name']}另有 {b['qty']:g} 缺效期，請核對批號 {b['lot']}" for p, b in res["missing"]) + "。")
    risks = res["risks"]
    if risks:
        lines.append("叫貨也來不及：" + "、".join(f"{r['name']}（{md(r['day'])} 賣光）" for r in risks) + "。")
        line_items.append("叫貨也來不及：" + "、".join(r["name"] for r in risks[:3]) + "。")
    reorder = [s for s in suggestions(ctx) if s.cases and s.order_date == today]
    if reorder:
        lines.append("今天建議叫貨：" + "、".join(f"{s.name} {s.cases} 箱（{s.supplier}）" for s in reorder) + "。")
        line_items.append(f"今天有 {len(reorder)} 項建議叫貨，請看補貨建議。")
    defaulted = [a for a in al if a["type"] == "取貨未確認"]
    if defaulted:
        lines.append(f"昨天有 {len(defaulted)} 張取貨由系統預設已取，請核對。")
    cutoff = db.get_setting("last_closed_date")
    head = (f"資料截止 {cutoff}（POS 已匯入）。各類預警：" +
            "、".join(f"{k} {cnt.get(k, 0)} 筆" for k in ["缺貨風險", "即期品", "在途逾期", "延誤", "冷凍庫將滿",
                                                         "過期未處理", "取貨未確認"]) + "。")
    body = "何小姐早安：\n\n" + "\n".join(f"{i}. {l}" for i, l in enumerate(lines, 1)) + f"\n\n{head}\n明細見附件。"
    line = f"{md(today)} 開店提醒：\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(line_items[:5], 1)) + "\n明細已寄到信箱。"
    return body, line, lines


def run_morning(trigger: str = "排程", reason: str = "", force_resend: bool = False) -> dict:
    """07:50 晨報。Email 與 LINE 共用唯一鍵：店別＋寄送日＋晨報類型；重跑不重寄 (spec 15.1)."""
    today = db.today()
    if force_resend and not reason.strip():
        raise ValueError("補寄要寫原因")
    # 打烊時沒按確認：前一營業日仍待取的單依預設轉成已取 (spec 7.2)
    prev = (today - timedelta(1)).isoformat()
    if db.q1("SELECT 1 AS x FROM orders WHERE pickup_date<=? AND status='已成立' AND pickup_closed_at IS NULL "
             "AND COALESCE(pickup_status,'待取')='待取'", (prev,)):
        for d in {r["pickup_date"] for r in db.q("SELECT pickup_date FROM orders WHERE pickup_date<=? AND status='已成立' "
                                                  "AND pickup_closed_at IS NULL", (prev,))}:
            confirm_pickups(d, actor="排程", default=True)
    ctx = Context()
    res = refresh_notifications(ctx)
    _snapshot_forecasts(ctx)
    body, line, _ = morning_text(res, ctx)
    path, fid = excelout.alerts_xlsx(res["alerts"], today)
    sug_path, _ = excelout.replenishment_xlsx(suggestions(ctx), today)
    key = f"moho:{today}:晨報" + (f":補寄:{db.now_iso()}" if force_resend else "")
    mt = store.get("morning")
    # 何太太、何小姐兩位都收 Email＋LINE，資訊一致
    mail_to = [w for w in mt.get("email_to", []) if "@" not in w] or ["何小姐", "何太太"]
    mid, sent = mailer.send_mail(key, f"【睦和素食商行】{today.month}/{today.day} 晨報", body, [str(path), str(sug_path)],
                                 intended_to="、".join(mail_to), reason=reason or trigger)
    pushes = []
    for who in dict.fromkeys(mt.get("line_to", []) + mt.get("line_optional", [])):
        pid, _ = mailer.push_line(key + f":line:{who}", who, line)
        pushes.append(pid)
    with db.tx() as c:
        c.execute("INSERT INTO audit(ts,actor,action,target,before,after) VALUES (?,?,?,?,?,?)",
                  (db.now_iso(), trigger, "晨報", today.isoformat(), None, db.jdump({"mail": mid, "sent": sent})))
    return {"mail_id": mid, "sent": sent, "line": pushes, "body": body, "line_text": line, "alerts": len(res["alerts"])}


# ---------------- 07:50 scheduler (local stand-in for Cloud Scheduler) ----------------

_started = False


def start_scheduler() -> None:
    global _started
    if _started:
        return
    _started = True

    def loop():
        while True:
            try:
                hhmm = store.get("morning").get("time", "07:50")
                now = datetime.now()
                if now.strftime("%H:%M") >= hhmm and not db.q1("SELECT 1 AS x FROM outbox WHERE dedup_key=?",
                                                                 (f"moho:{db.today()}:晨報",)):
                    run_morning("排程")
            except Exception:  # noqa: BLE001
                pass
            try:  # 每天下班時間自動匯入 POS（店方決議 2026/12/4）
                from . import posimport
                if posimport.due(datetime.now()):
                    posimport.run("排程", "系統")
            except Exception:  # noqa: BLE001
                pass
            _time.sleep(30)

    threading.Thread(target=loop, daemon=True).start()


def _snapshot_forecasts(ctx: Context) -> None:
    """Keep the forecast as it was made today (rule and weekday versions) for later validation (spec 17, 10.5)."""
    with db.tx() as c:
        for pid, p in ctx.products.items():
            if p["category"] == CONSIGN:
                continue
            for i in range(7):
                d = ctx.today + timedelta(i)
                rule = ctx.avgs[pid].value * ctx.retail(p, d)[1]
                wd = rule * ctx.wd.get(pid, [1] * 7)[d.weekday()]
                c.execute("INSERT OR IGNORE INTO forecast_snapshots(made_on,day,product_id,rule,weekday) VALUES (?,?,?,?,?)",
                          (ctx.today.isoformat(), d.isoformat(), pid, rule, wd))
