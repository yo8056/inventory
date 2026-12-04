"""Screens for spec chapters 2, 4, 5, 7–20 (everything except order intake, which lives in main.py)."""
from __future__ import annotations

import shutil
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from . import config, db, notify
from .domain import alerts, engine, excelout, ops, posimport, purchasing, replenish, reports, store
from .domain.engine import CONSIGN, Context, D
from .domain.ops import OpsError
from .main import back, render

router = APIRouter()

from .roles import GUEST, OWNER, STAFF, actor, guard, role  # noqa: E402


@router.post("/role")
def set_role(request: Request, role_: str = Form(..., alias="role")):
    db.set_setting("role", role_)
    return RedirectResponse(request.headers.get("referer") or "/today", status_code=303)


# ---------------------------------------------------------------- 今日 (dashboard)

@router.get("/today", response_class=HTMLResponse)
def today_page(request: Request):
    ctx = Context()
    res = alerts.compute(ctx)
    sugs = [s for s in replenish.suggestions(ctx) if s.cases or s.manual]
    fz = ctx.freezer(7)
    cfg = store.get("freezer")
    pick = ops.pickups_for(ctx.today.isoformat())
    morning = db.q1("SELECT * FROM outbox WHERE dedup_key=?", (f"moho:{ctx.today}:晨報",))
    drafts_open = db.q1("SELECT COUNT(*) n FROM drafts WHERE status IN ('客戶已確認','客戶要修改')")["n"]  # 要何小姐動手的
    drafts_waiting = db.q1("SELECT COUNT(*) n FROM drafts WHERE status IN ('待確認','已送確認')")["n"]
    counts = defaultdict(int)
    for a in res["alerts"]:
        counts[a["type"]] += 1
    resch = db.q("SELECT * FROM reschedules WHERE status='申請中'")
    todo = _today_todo(ctx, res, sugs, fz, cfg, pick, morning, drafts_open, resch, drafts_waiting)
    return render(request, "ops/today.html", ctx=ctx, res=res, sugs=sugs, fz=fz, cfg=cfg, pick=pick, morning=morning,
                  drafts_open=drafts_open, counts=counts, reschedules=resch, todo=todo)


def _today_todo(ctx, res, sugs, fz, cfg, pick, morning, drafts_open, resch, drafts_waiting=0) -> list[dict]:
    """今日待辦：把散在各頁的事依一天的順序排好，每一項直接連到處理的地方。"""
    t = ctx.today
    items: list[dict] = []

    def add(when, title, sub, url, label, done=False, urgent=False):
        items.append({"when": when, "title": title, "sub": sub, "url": url, "label": label, "done": done, "urgent": urgent})

    add("開店前", "看晨報", "缺貨風險、即期、逾期與延誤、冷凍庫會不會滿，一封信看完" if not morning
        else f"{morning['created_at'][11:16]} 已寄出", "/morning", "看晨報", done=bool(morning))
    over = [r for r in fz if r["peak"] > int(cfg["warn"])]
    if over:
        r = over[0]
        add("開店前", f"冷凍庫 {db.fmt_date(r['day'])} 會到 {r['peak']} 箱（容量 {cfg['capacity']}）",
            "系統已算好要請哪家晚點送、晚幾天", "/freezer", "看延後建議", urgent=r["peak"] > int(cfg["capacity"]))
    if res["overdue"]:
        n = len(res["overdue"])
        add("收貨時", f"{n} 張採購單過了預計到貨日還沒到",
            "到了就做到貨登記；供應商說會晚就改到貨日", "/purchasing", "處理逾期", urgent=True)
    if drafts_open:
        add("白天", f"{drafts_open} 張訂單客戶已送出，等您確認", "AI 已和客戶補齊品項、供應商、日期；您核准才成立",
            "/drafts", "看草稿")
    if drafts_waiting:
        add("白天", f"{drafts_waiting} 張草稿 AI 正在和客戶確認", "不用動手；客戶送出後會出現在上一項", "/drafts", "看進度",
            done=True)
    if resch:
        add("白天", f"{len(resch)} 筆客戶改期申請", "核准後冷凍庫與補貨會重算", "/reschedules", "處理改期")
    last = [s for s in sugs if s.cases and s.latest_order and s.latest_order <= t]
    manual = [s for s in sugs if s.manual]
    drafts_po = db.q1("SELECT COUNT(*) n FROM purchase_orders WHERE status IN ('草稿','已核准')")["n"]
    if last:
        add("白天", f"今天最晚要叫的貨 {len(last)} 項", "、".join(f"{s.name}（{s.supplier[:2]}）" for s in last[:5])
            + ("…" if len(last) > 5 else ""), "/replenish", "看補貨建議", urgent=True)
    if manual:
        add("白天", f"{len(manual)} 項要您判斷要不要叫", "、".join(s.name for s in manual) + "：冷藏放不久、又不到最低訂購量",
            "/replenish", "看理由")
    if drafts_po:
        add("白天", f"{drafts_po} 張採購單還沒寄出", "核准後按「寄出採購信」才會寄給供應商", "/purchasing", "核准與寄出")
    sug = db.q1("SELECT COUNT(*) n FROM typo_suggestions WHERE status='待處理' AND count>=2")["n"]
    if sug:
        add("白天", f"{sug} 個錯字修正建議", "同一個錯字已經出現兩次以上，可以加進常見錯字表給 AI 參考",
            "/typos#suggest", "看建議")
    if res["near"] or res["expired"]:
        add("打烊前", f"即期 {len(res['near'])} 批、過期 {len(res['expired'])} 批",
            "決定降價出清、送善緣或報廢；損失會記在報表", "/expiry", "處理即期")
    closed = (db.get_setting("last_closed_date") or "") >= t.isoformat()
    add("打烊", "打烊作業", f"上傳 POS、確認今日取貨（{len(pick)} 張）、完成" if not closed else "今天已打烊",
        "/close", "開始打烊", done=closed)
    return items


# ---------------------------------------------------------------- 打烊作業 (2.3) & POS 匯入 (4)

@router.get("/close", response_class=HTMLResponse)
def close_page(request: Request):
    day = db.today().isoformat()
    closed = (db.get_setting("last_closed_date") or "") >= day
    has_pos = db.q1("SELECT COUNT(*) n, SUM(qty) q FROM pos_lines WHERE date=?", (day,))
    last_run = db.q1("SELECT * FROM pos_import_runs WHERE day=? ORDER BY id DESC LIMIT 1", (day,))
    if last_run:
        last_run["files_detail"] = [dict(f, skipped=db.jload(f["skipped"], []))
                                    for f in db.q("SELECT * FROM pos_imports WHERE run_id=?", (last_run["id"],))]
    ctx = Context()
    res = alerts.compute(ctx)
    return render(request, "ops/close.html", day=day, closed=closed, has_pos=has_pos, last_run=last_run,
                  cfg=store.get("pos_import"), folder=str(posimport.folder()),
                  pick=ops.pickups_for(day), near=res["near"], expired=res["expired"])


@router.post("/close/upload")
async def close_upload(request: Request, file: UploadFile = File(...)):
    r = posimport.run("上傳", actor(), upload=(await file.read(), file.filename or "上傳.csv"))
    return back(f"/close#pos", msg=f"匯入 {file.filename}：{r['status']}。{r['summary']}" if r["status"] != "失敗" else None,
                err=f"匯入 {file.filename} 失敗：{r['summary']}" if r["status"] == "失敗" else None)


@router.post("/pos/imports/run")
def pos_import_run(request: Request, back_to: str = Form("/pos/imports")):
    g = guard((OWNER, STAFF), back_to, "匯入 POS")
    if g:
        return g
    r = posimport.run("手動", actor())
    url = back_to if back_to.startswith("/close") else f"/pos/imports#run{r['id']}"
    if r["status"] == "失敗":
        return back(url, err=f"POS 匯入失敗：{r['summary']}")
    return back(url, msg=f"POS 匯入{r['status']}：{r['summary']}")


@router.get("/pos/imports", response_class=HTMLResponse)
def pos_imports_page(request: Request):
    cfg = store.get("pos_import")
    src = posimport.folder()
    waiting = sorted(p.name for p in src.iterdir() if p.is_file() and p.suffix.lower() == ".csv") if src.is_dir() else None
    return render(request, "ops/pos_imports.html", runs=posimport.runs(), cfg=cfg, folder=str(src), waiting=waiting,
                  today_rows=posimport.today_rows(), day=db.today().isoformat())


@router.post("/pos/imports/settings")
def pos_import_settings(request: Request, folder: str = Form(""), time: str = Form("21:00"), auto: str = Form("")):
    g = guard((OWNER,), "/pos/imports#settings", "修改 POS 匯入設定")
    if g:
        return g
    import re as _re
    if not _re.fullmatch(r"\d{2}:\d{2}", time.strip()):
        return back("/pos/imports#settings", err="時間請用 21:00 這種格式")
    folder = folder.strip()
    if folder and not Path(folder).expanduser().is_dir():
        return back("/pos/imports#settings", err=f"找不到資料夾：{folder}")
    store.put("pos_import", {"folder": folder, "time": time.strip(), "auto": auto == "on"}, actor())
    return back("/pos/imports#settings", msg="已儲存 POS 匯入設定")


@router.post("/close/simulate")
def close_simulate(request: Request):
    n = ops.simulate_pos(db.today().isoformat())
    return back("/close", msg=f"已依預估產生今天的模擬 POS，共 {n} 個品項" if n else "今天已經有 POS 資料")


@router.post("/close/finish")
def close_finish(request: Request, ack: str = Form("")):
    day = db.today().isoformat()
    g = guard((OWNER, STAFF), "/close", "做打烊作業")
    if g:
        return g
    last_run = db.q1("SELECT * FROM pos_import_runs WHERE day=? ORDER BY id DESC LIMIT 1", (day,))
    if last_run and last_run["status"] != "成功" and ack != "1":
        return back("/close#pos", err="今天最後一次 POS 匯入不是「成功」：請先看原因，確認沒問題後勾選「我已看過」再完成打烊")
    if last_run and ack == "1":
        with db.tx() as c:
            c.execute("UPDATE pos_import_runs SET acknowledged_at=? WHERE id=?", (db.now_iso(), last_run["id"]))
            ops.audit(c, actor(), "確認 POS 匯入結果後打烊", f"run{last_run['id']}", last_run["status"], last_run["summary"])
    before_fz = Context().freezer_now()
    try:
        res = ops.close_day(day, actor())
    except OpsError as e:
        return back("/close", err=str(e))
    ctx = Context(today=D(day) + timedelta(1))
    after_fz = ctx.freezer_now()
    alerts.refresh_notifications(ctx)
    p = res["pickups"]
    card = notify.action_card(
        "打烊確認",
        f"POS 扣庫 {res['retail']['products']} 個品項；取貨 {len(p['done'])} 張已取、{len(p['held'])} 張未取轉寄放、"
        f"{len(p['partial'])} 張部分取貨。",
        [f"冷凍庫今晚 {before_fz} → {after_fz} 箱"] + [f"帳上不足：{pid} {q:g}" for pid, q in res["retail"]["short"]],
        ["已重算庫存、冷凍庫與補貨建議", "明天 07:50 的晨報會用今天的資料"])
    return back(f"/close?card={card}", msg="打烊完成")


@router.post("/close/next-day")
def close_next(request: Request):
    nxt = ops.advance_day(actor())
    return back("/today", msg=f"系統日期改為 {nxt}（示範用：模擬隔天開店）")


@router.get("/pos", response_class=HTMLResponse)
def pos_page(request: Request, pid: str = "A01"):
    bulk = db.q("SELECT * FROM pos_lines WHERE note LIKE '%大量%' ORDER BY date")
    ctx = Context()
    preview = {}
    for b in bulk:
        a = ctx.avgs[b["product_id"]]
        in_window = b["date"] in a.days
        preview[b["id"]] = {"in": in_window, "before": a.total, "after": a.total - b["qty"] if in_window and not b["excluded"]
                            else a.total + (b["qty"] if in_window and b["excluded"] else 0)}
    return render(request, "ops/pos.html", bulk=bulk, preview=preview, ctx=ctx,
                  imports=db.q("SELECT * FROM pos_imports ORDER BY id DESC"))


@router.post("/pos/{lid}/exclude")
def pos_exclude(request: Request, lid: int, reason: str = Form(""), undo: str = Form("")):
    if not undo and not reason.strip():
        return back("/pos", err="排除要寫原因")
    with db.tx() as c:
        c.execute("UPDATE pos_lines SET excluded=?, exclude_reason=? WHERE id=?", (0 if undo else 1, None if undo else reason, lid))
        ops.audit(c, actor(), "還原大量採購" if undo else "排除大量採購", str(lid), None, reason)
    return back("/pos", msg="已還原" if undo else "已排除；原始銷量、收款與出庫都不變，只影響日均")


# ---------------------------------------------------------------- 今日取貨 (7)

@router.get("/pickups", response_class=HTMLResponse)
def pickups_page(request: Request, day: str | None = None):
    day = day or db.today().isoformat()
    rows = ops.pickups_for(day)
    holds = db.q("SELECT h.*, c.name, p.name AS pname, p.unit FROM holds h JOIN customers c ON c.id=h.customer_id "
                 "JOIN products p ON p.id=h.product_id WHERE h.qty - h.released > 0 ORDER BY h.id")
    return render(request, "ops/pickups.html", day=day, rows=rows, holds=holds,
                  prev=(D(day) - timedelta(1)).isoformat(), next=(D(day) + timedelta(1)).isoformat())


@router.post("/pickups/{oid}/mark")
async def pickups_mark(request: Request, oid: str):
    form = await request.form()
    st = form.get("status")
    picked = {int(k[2:]): float(v) for k, v in form.items() if k.startswith("q_") and str(v).strip() != ""}
    try:
        ops.mark_pickup(oid, st, picked, actor())
    except OpsError as e:
        return back(f"/pickups?day={form.get('day')}", err=str(e))
    return back(f"/pickups?day={form.get('day')}")


@router.post("/pickups/confirm")
def pickups_confirm(request: Request, day: str = Form(...)):
    g = guard((OWNER, STAFF), f"/pickups?day={day}", "確認取貨")
    if g:
        return g
    before = Context().freezer_now()
    r = ops.confirm_pickups(day, actor())
    after = Context().freezer_now()
    card = notify.action_card("確認今日取貨", f"{len(r['done'])} 張已取並扣庫存；{len(r['held'])} 張未取轉為寄放；"
                              f"{len(r['partial'])} 張部分取貨。再按一次不會重複扣庫。",
                              [f"冷凍庫 {before} → {after} 箱"], ["未取的貨不能賣給別人、仍占庫位；晨報會提醒聯絡客戶"])
    return back(f"/pickups?day={day}&card={card}")


@router.post("/pickups/{oid}/correct")
def pickups_correct(request: Request, oid: str, reason: str = Form(""), day: str = Form(...)):
    try:
        ops.correct_not_picked(oid, reason, actor())
    except OpsError as e:
        return back(f"/pickups?day={day}", err=str(e))
    return back(f"/pickups?day={day}", msg=f"{oid} 已補登未取，庫存加回並轉寄放")


@router.post("/holds/{hid}/release")
def hold_release(request: Request, hid: int, qty: float = Form(...)):
    ops.release_hold(hid, qty, actor())
    return back("/pickups", msg="寄放的貨已領回出庫")


# ---------------------------------------------------------------- 庫存 (8.3) & 未來庫存表 (8.4)

@router.get("/inventory", response_class=HTMLResponse)
def inventory_page(request: Request, day: str | None = None, storage: str = "", q: str = ""):
    today = db.today()
    day_d = D(day) if day else today
    ctx = Context()
    reserved = engine.retail_reserved()
    rows = []
    for pid, p in ctx.products.items():
        if storage and p["storage"] != storage:
            continue
        if q and q not in p["name"] and q.upper() not in pid:
            continue
        if day_d < ctx.today:  # past: booked events
            ev = db.q("SELECT type, SUM(qty) q FROM inv_events WHERE product_id=? AND date=? GROUP BY type", (pid, day_d.isoformat()))
            closing = db.q1("SELECT COALESCE(SUM(qty),0) q FROM inv_events WHERE product_id=? AND date<=?", (pid, day_d.isoformat()))["q"]
            inn = sum(e["q"] for e in ev if e["q"] > 0)
            out = -sum(e["q"] for e in ev if e["q"] < 0)
            rows.append({"p": p, "open": closing - inn + out, "in": inn, "out": out, "adj": 0, "close": closing,
                         "sell": closing, "held": 0, "kind": "實際"})
        else:
            s = ctx.sim(pid)
            r = s.at(day_d) if s.has(day_d) else s.rows[-1]
            held = sum(h["qty"] - h["released"] for h in ctx.holds.get(pid, []))
            case = int(p["case_qty"] or 1)
            rows.append({"p": p, "open": r.open, "in": r.arrive, "out": r.retail + r.wholesale - r.short, "adj": 0,
                         "close": r.close, "sell": max(r.close - reserved.get(pid, 0), 0), "held": held,
                         "reserved": reserved.get(pid, 0),
                         "boxes": -(-r.physical // case) if p["storage"] == "冷凍" and r.physical > 0 else None,
                         "kind": "今天（預估）" if day_d == ctx.today else "預測", "row": r})
    counted = {r["product_id"] for r in db.q("SELECT DISTINCT product_id FROM batches")}
    confirmed = set(db.jload(db.get_setting("confirmed_zero"), []))
    pending = [p for pid, p in ctx.products.items() if pid not in counted and pid not in confirmed and p["category"] != CONSIGN]
    return render(request, "ops/inventory.html", rows=rows, day=day_d, storage=storage, q=q, today_d=ctx.today, pending=pending,
                  last_pos=db.q1("SELECT MAX(imported_at) t FROM pos_imports")["t"])


@router.get("/inventory/{pid}", response_class=HTMLResponse)
def inventory_item(request: Request, pid: str, day: str | None = None):
    ctx = Context()
    p = ctx.products.get(pid)
    if not p:
        raise HTTPException(404)
    s = ctx.sim(pid)
    bs = ops.batches_of(pid)
    for b in bs:
        b["status"] = ops.batch_status(b, p, ctx.today)
    events = db.q("SELECT * FROM inv_events WHERE product_id=? ORDER BY date DESC, id DESC LIMIT 60", (pid,))
    sel = D(day) if day else None
    return render(request, "ops/item.html", p=p, s=s, bs=bs, events=events, sel=sel, ctx=ctx,
                  lead=ctx.leads[p["supplier_code"]], sug=replenish.suggest_one(ctx, pid),
                  transit=ctx.transit.get(pid, []), whole=ctx.whole.get(pid, []),
                  holds=ctx.holds.get(pid, []), thr=store.threshold_for(p), sd=store.safety_days(p))


@router.get("/future", response_class=HTMLResponse)
def future_page(request: Request, n: int = 7, storage: str = "", group: str = "storage"):
    n = n if n in (7, 14, 30) else 7
    ctx = Context()
    dates = [ctx.today + timedelta(i) for i in range(n)]
    rows = []
    for pid, p in ctx.products.items():
        if p["category"] == CONSIGN or (storage and p["storage"] != storage):
            continue
        s = ctx.sim(pid)
        thr = store.threshold_for(p)
        cells = []
        for d in dates:
            r = s.at(d)
            new_near = False
            cells.append({"d": d, "v": r.close, "low": r.close < r.safety - 1e-9, "out": r.short > 1e-9, "r": r})
        rows.append({"p": p, "cells": cells})
    rows.sort(key=lambda x: (x["p"]["storage"], x["p"]["category"], x["p"]["id"]) if group == "storage"
              else (x["p"]["category"], x["p"]["id"]))
    fz = ctx.freezer(n)
    return render(request, "ops/future.html", rows=rows, dates=dates, n=n, storage=storage, fz=fz, group=group,
                  cfg=store.get("freezer"))


# ---------------------------------------------------------------- 冷凍庫 (9)

@router.get("/freezer", response_class=HTMLResponse)
def freezer_page(request: Request):
    ctx = Context()
    fz = ctx.freezer(14)
    plan = replenish.freezer_delay_plan(ctx)
    return render(request, "ops/freezer.html", fz=fz, plan=plan, cfg=store.get("freezer"), now=ctx.freezer_now(), ctx=ctx)


@router.post("/freezer/adopt")
async def freezer_adopt(request: Request):
    form = await request.form()
    ids = [int(x) for x in form.getlist("line")]
    ctx = Context()
    plan = replenish.freezer_delay_plan(ctx)
    if not plan:
        return back("/freezer", msg="目前沒有超過預警的日子")
    before = plan["before"]
    moves = [m for m in plan["moves"] if m["line"]["id"] in ids] or plan["moves"]
    for m in moves:
        with db.tx() as c:
            c.execute("UPDATE po_lines SET eta=? WHERE id=?", (m["new_eta"].isoformat(), m["line"]["id"]))
            c.execute("INSERT INTO po_changes(po_id,product_id,old_eta,new_eta,reason,remedy,created_at,actor) "
                      "VALUES (?,?,?,?,?,?,?,?)", (m["po"], m["pid"], m["eta"].isoformat(), m["new_eta"].isoformat(),
                                                   "我方要求延後", "冷凍庫延後建議", db.now_iso(), actor()))
            ops.audit(c, actor(), "採納延後建議", m["po"], m["eta"].isoformat(), m["new_eta"].isoformat())
    ctx2 = Context()
    after = next(r for r in ctx2.freezer(14) if r["day"] == plan["day"])["peak"]
    alerts.refresh_notifications(ctx2)
    card = notify.action_card("採納冷凍庫延後建議", f"登錄 {len(moves)} 筆新到貨日，原因「我方要求延後」（不計入供應商延誤）。",
                              [f"{replenish.md(plan['day'])} 尖峰 {before} → {after} 箱"],
                              ["請把建議訊息傳給供應商", "補貨建議與未來庫存表已重算"])
    return back(f"/freezer?card={card}")


# ---------------------------------------------------------------- 需求預估 (10)

@router.get("/forecast", response_class=HTMLResponse)
def forecast_page(request: Request, pid: str = "A10"):
    ctx = Context()
    qd, missing, skipped = engine.qualifying_days(ctx.today)
    rules = engine.coef_rules()
    return render(request, "ops/forecast.html", ctx=ctx, qd=qd, missing=missing, skipped=skipped, rules=rules, pid=pid,
                  wd=ctx.wd, fmodel=store.get("forecast_model"), val=reports_validation_cached())


_VAL: dict = {}


def reports_validation_cached():
    key = (db.get_setting("last_closed_date"), db.q1("SELECT COUNT(*) n FROM pos_lines WHERE excluded=1")["n"])
    if _VAL.get("key") != key:
        _VAL["key"], _VAL["v"] = key, reports.validation()
    return _VAL["v"]


@router.post("/forecast/model")
def forecast_model(request: Request, category: str = Form(...), model: str = Form(...)):
    val = reports_validation_cached()
    if model == "weekday" and category not in val["eligible"]:
        return back("/forecast", err=f"{category} 還沒有連續 4 週星期係數版誤差較低，不能切換（規格書 10.5）")
    m = dict(store.get("forecast_model"))
    m[category] = model
    store.put("forecast_model", m, actor())
    return back("/forecast", msg=f"{category} 改用{'星期係數版' if model == 'weekday' else '規則版'}，已留紀錄")


# ---------------------------------------------------------------- 補貨建議 (11)

@router.get("/replenish", response_class=HTMLResponse)
def replenish_page(request: Request, show: str = "need"):
    ctx = Context()
    sugs = replenish.suggestions(ctx)
    groups = defaultdict(list)
    for s in sugs:
        if show == "all" or s.cases or s.manual or s.late or (s.latest_order and s.latest_order <= ctx.today + timedelta(2)):
            groups[s.supplier].append(s)
    files = db.q("SELECT * FROM files WHERE kind='補貨建議表' ORDER BY id DESC LIMIT 5")
    return render(request, "ops/replenish.html", groups=groups, ctx=ctx, show=show, files=files,
                  total=sum(s.amount for s in sugs), n=sum(1 for s in sugs if s.cases))


@router.get("/replenish.xlsx")
def replenish_xlsx(request: Request):
    if role() == GUEST:
        return back("/replenish", err="訪客不能下載附件")
    ctx = Context()
    path, _ = excelout.replenishment_xlsx(replenish.suggestions(ctx), ctx.today)
    return FileResponse(path, filename=path.name)


@router.post("/replenish/po")
async def replenish_po(request: Request):
    g = guard((OWNER,), "/replenish", "建立採購單")
    if g:
        return g
    form = await request.form()
    codes = form.getlist("supplier") or None
    made = purchasing.drafts_from_suggestions(codes, actor())
    if not made:
        return back("/replenish", msg="目前沒有要叫的品項")
    return back(f"/po/{made[0]}", msg=f"已建立採購草稿：{'、'.join(made)}（可以修改箱數，核准後才寄出）")


# ---------------------------------------------------------------- 採購、在途與延誤 (12)

@router.get("/purchasing", response_class=HTMLResponse)
def purchasing_page(request: Request):
    pos = db.q("SELECT o.*, s.name AS supplier, (SELECT SUM(cases) FROM po_lines WHERE po_id=o.id) cases, "
               "(SELECT SUM(cases*case_qty*unit_cost) FROM po_lines WHERE po_id=o.id) amount, "
               "(SELECT MIN(eta) FROM po_lines WHERE po_id=o.id AND cases*case_qty-received_qty>0.0001) next_eta "
               "FROM purchase_orders o JOIN suppliers s ON s.code=o.supplier_code ORDER BY "
               "CASE o.status WHEN '草稿' THEN 0 WHEN '已核准' THEN 1 WHEN '在途' THEN 2 WHEN '部分到貨' THEN 3 ELSE 4 END, o.id DESC")
    od = {o["id"] for o in purchasing.overdue()}
    changes = db.q("SELECT * FROM po_changes ORDER BY id DESC LIMIT 20")
    stats = {c["code"]: engine.lead_time(c["code"]) for c in db.q("SELECT code FROM suppliers")}
    sups = {c["code"]: c["name"] for c in db.q("SELECT * FROM suppliers")}
    return render(request, "ops/purchasing.html", pos=pos, od=od, changes=changes, stats=stats, sups=sups,
                  overdue=purchasing.overdue())


@router.get("/po/{po_id}", response_class=HTMLResponse)
def po_page(request: Request, po_id: str, rem: str | None = None):
    po = db.q1("SELECT o.*, s.name AS supplier, s.contact, s.email FROM purchase_orders o JOIN suppliers s "
               "ON s.code=o.supplier_code WHERE o.id=?", (po_id,))
    if not po:
        raise HTTPException(404)
    lines = purchasing.po_lines(po_id)
    cap = purchasing.capacity_check(po_id) if po["status"] in ("草稿", "已核准") else None
    gaps = purchasing.gaps_for_po(po_id) if po["status"] in ("在途", "部分到貨") else []
    remedy = purchasing.remedies(po_id, rem) if rem else None
    mail = db.q1("SELECT * FROM outbox WHERE id=?", (po["mail_id"],)) if po["mail_id"] else None
    draft = purchasing.mail_draft(po_id) if po["status"] in ("草稿", "已核准") else None
    reports = db.q("SELECT r.*, p.name FROM supplier_reports r LEFT JOIN products p ON p.id=r.product_id "
                   "WHERE r.po_id=? ORDER BY r.id DESC", (po_id,))
    for r in reports:
        r["preview"] = purchasing.report_preview(r) if r["status"] == "待處理" and po["status"] in ("在途", "部分到貨") else []
    reply_url = purchasing.reply_url(po_id) if po["status"] in ("在途", "部分到貨") else None
    return render(request, "ops/po.html", po=po, lines=lines, cap=cap, gaps=gaps, remedy=remedy, mail=mail,
                  changes=db.q("SELECT * FROM po_changes WHERE po_id=? ORDER BY id", (po_id,)),
                  today_iso=db.today().isoformat(), reasons=purchasing.REASONS, draft=draft, reports=reports,
                  reply_url=reply_url, test_inbox=store.get("test_inbox"))


@router.post("/po/{po_id}/mail")
def po_mail(request: Request, po_id: str, subject: str = Form(...), body: str = Form(...), action: str = Form("save")):
    g = guard((OWNER,), f"/po/{po_id}#mail", "編輯採購信")
    if g:
        return g
    try:
        if action == "reset":
            with db.tx() as c:
                c.execute("UPDATE purchase_orders SET mail_subject=NULL, mail_body=NULL WHERE id=?", (po_id,))
            return back(f"/po/{po_id}#mail", msg="已改回系統產生的內容")
        purchasing.save_mail_draft(po_id, subject, body, actor())
    except OpsError as e:
        return back(f"/po/{po_id}#mail", err=str(e))
    return back(f"/po/{po_id}#mail", msg="已儲存信件草稿")


@router.post("/po/{po_id}/report/{rid}")
def po_report(request: Request, po_id: str, rid: int, decision: str = Form(...), reason: str = Form("供應商延誤")):
    g = guard((OWNER,), f"/po/{po_id}#report", "處理供應商回報")
    if g:
        return g
    try:
        r = purchasing.decide_report(rid, decision == "adopt", reason, actor())
    except OpsError as e:
        return back(f"/po/{po_id}#report", err=str(e))
    ctx = Context()
    alerts.refresh_notifications(ctx)
    if decision != "adopt":
        return back(f"/po/{po_id}#report", msg="已標為不採納，交期不變")
    if r["gaps"]:
        g0 = r["gaps"][0]
        return back(f"/po/{po_id}?rem={g0['pid']}", msg="已採納新交期；有缺口，請看三種處理方式")
    return back(f"/po/{po_id}#report", msg="已採納新交期；重算後沒有缺口")


@router.get("/s/{token}", response_class=HTMLResponse)
def supplier_page(request: Request, token: str):
    """供應商回報交期（不用登入；連結只對應這一張採購單，結案後失效）。"""
    from .main import templates
    po = purchasing.po_by_reply_token(token)
    active = bool(po and po["status"] in ("在途", "部分到貨"))
    lines = [l for l in purchasing.po_lines(po["id"]) if l["cases"] * l["case_qty"] - l["received_qty"] > 1e-9] if active else []
    sent = db.q("SELECT * FROM supplier_reports WHERE po_id=? ORDER BY id DESC LIMIT 5", (po["id"],)) if active else []
    return templates.TemplateResponse(request, "supplier_report.html", {
        "po": po if active else None, "lines": lines, "sent": sent, "token": token,
        "msg": request.query_params.get("msg"), "err": request.query_params.get("err"), "fmt_date": db.fmt_date})


@router.post("/s/{token}")
def supplier_submit(request: Request, token: str, product_id: str = Form(""), new_eta: str = Form(""),
                    first_qty: str = Form(""), first_date: str = Form(""), note: str = Form("")):
    try:
        purchasing.supplier_report(token, product_id or None, new_eta,
                                   float(first_qty) if first_qty.strip() else None, first_date or None, note)
    except (OpsError, ValueError) as e:
        return back(f"/s/{token}", err=str(e))
    return back(f"/s/{token}", msg="已收到，謝謝！睦和會確認後再跟您聯絡。")


@router.post("/po/{po_id}/line/{lid}")
def po_line(request: Request, po_id: str, lid: int, cases: float = Form(0)):
    try:
        purchasing.edit_line(po_id, lid, cases, actor())
    except OpsError as e:
        return back(f"/po/{po_id}", err=str(e))
    return back(f"/po/{po_id}", msg="已修改；原本的核准失效，需要重新核准")


@router.post("/po/{po_id}/eta-draft")
def po_eta_draft(request: Request, po_id: str, eta: str = Form(...)):
    purchasing.set_eta(po_id, eta, actor())
    return back(f"/po/{po_id}")


@router.post("/po/{po_id}/approve")
def po_approve(request: Request, po_id: str, accept_over: str = Form("")):
    g = guard((OWNER,), f"/po/{po_id}", "核准採購")
    if g:
        return g
    try:
        chk = purchasing.approve(po_id, actor(), accept_over == "1")
    except OpsError as e:
        return back(f"/po/{po_id}", err=str(e))
    return back(f"/po/{po_id}", msg="已核准" + ("（已知超容）" if chk["over"] else "") + "，可以寄出")


@router.post("/po/{po_id}/send")
def po_send(request: Request, po_id: str):
    g = guard((OWNER,), f"/po/{po_id}", "寄出採購單")
    if g:
        return g
    try:
        r = purchasing.send(po_id, actor())
    except OpsError as e:
        return back(f"/po/{po_id}", err=str(e))
    if r.get("already"):
        return back(f"/po/{po_id}", msg="這個版本已經寄過了，不會重寄")
    ctx = Context()
    alerts.refresh_notifications(ctx)
    card = notify.action_card("寄出採購單", f"{po_id} 已寄到測試信箱（附 Excel），登記為在途。",
                              [f"合計 NT${r['total']:,.0f}"], ["補貨建議、未來庫存表與冷凍庫已把這張單算進去", "再按一次不會重寄"])
    return back(f"/po/{po_id}?card={card}")


@router.post("/po/{po_id}/receive")
async def po_receive(request: Request, po_id: str):
    g = guard((OWNER, STAFF), f"/po/{po_id}", "登記到貨")
    if g:
        return g
    form = await request.form()
    lines = {}
    for k, v in form.items():
        if k.startswith("q_") and str(v).strip():
            lid = int(k[2:])
            lines[lid] = (float(v), form.get(f"e_{lid}") or None)
    r = ops.receive(po_id, lines, actor(), form.get("note", ""))
    ctx = Context()
    alerts.refresh_notifications(ctx)
    card = notify.action_card("到貨登記", f"{po_id} 收到 {len(r['received'])} 項，狀態：{r['status']}。",
                              [f"{pid} +{q:g}（批號 {lot}）" for pid, q, lot in r["received"]],
                              ["沒收齊的量維持在途", "已重算庫存、冷凍庫與補貨建議"])
    return back(f"/po/{po_id}?card={card}")


@router.post("/po/{po_id}/eta")
def po_eta(request: Request, po_id: str, new_eta: str = Form(...), reason: str = Form(...), product_id: str = Form(""),
           first_qty: str = Form(""), first_date: str = Form("")):
    try:
        r = purchasing.change_eta(po_id, new_eta, reason, product_id or None,
                                  float(first_qty) if first_qty.strip() else None, first_date or None, actor())
    except OpsError as e:
        return back(f"/po/{po_id}", err=str(e))
    ctx = Context()
    alerts.refresh_notifications(ctx)
    if r["gaps"]:
        g = r["gaps"][0]
        notify.notify(f"gap:{po_id}:{g['pid']}", "延誤造成斷貨風險", "需處理", f"{g['name']} 會在新到貨日前賣光",
                      f"缺 {g['short']:.1f}，三種處理方式見採購單。", f"/po/{po_id}?rem={g['pid']}")
        return back(f"/po/{po_id}?rem={g['pid']}", msg="已改到貨日；有缺口，請看三種處理方式")
    return back(f"/po/{po_id}", msg="已改到貨日；重算後沒有缺口")


@router.post("/po/{po_id}/partial")
def po_partial(request: Request, po_id: str, pid: str = Form(...), first_qty: float = Form(...), first_date: str = Form(...)):
    try:
        purchasing.adopt_partial(po_id, pid, first_qty, first_date, actor())
    except OpsError as e:
        return back(f"/po/{po_id}?rem={pid}", err=str(e))
    notify.resolve(f"gap:{po_id}:{pid}")
    return back(f"/po/{po_id}", msg="已登錄分批")


@router.post("/po/{po_id}/substitute")
def po_substitute(request: Request, po_id: str, pid: str = Form(...), sub: str = Form(...), cases: int = Form(...)):
    new = purchasing.adopt_substitute(po_id, pid, sub, cases, actor())
    notify.resolve(f"gap:{po_id}:{pid}")
    return back(f"/po/{new}", msg=f"已建立替代採購草稿 {new}；確認客戶接受換品牌後再核准")


# ---------------------------------------------------------------- 效期 (13)

@router.get("/expiry", response_class=HTMLResponse)
def expiry_page(request: Request):
    ctx = Context()
    rows = []
    for pid, bs in ctx.batches.items():
        p = ctx.products[pid]
        for b in bs:
            st = ops.batch_status(b, p, ctx.today)
            if st != "正常" or b["clearance"]:
                rows.append({"p": p, "b": b, "st": st,
                             "left": (D(b["expiry"]) - ctx.today).days if b["expiry"] else None})
    order = {"過期": 0, "即期": 1, "缺效期": 2, "正常": 3}
    rows.sort(key=lambda r: (order[r["st"]], r["b"]["expiry"] or "9999"))
    need = sorted({p["category"] for p in ctx.products.values() if store.threshold_for(p)[1]})
    return render(request, "ops/expiry.html", rows=rows, loss=reports.losses(), need=need, ctx=ctx)


@router.post("/batch/{bid}/dispose")
def batch_dispose(request: Request, bid: int, kind: str = Form(...), qty: float = Form(0), reason: str = Form("")):
    g = guard((OWNER, STAFF), "/expiry", "處置即期品")
    if g:
        return g
    try:
        r = ops.dispose(bid, kind, qty, actor(), reason)
    except OpsError as e:
        return back("/expiry", err=str(e))
    alerts.refresh_notifications()
    if kind == "降價出清":
        return back("/expiry", msg=f"批號 {r['lot']} 標記為降價出清，之後不再重複提醒")
    card = notify.action_card(kind, f"批號 {r['lot']} {kind} {qty:g}。",
                              [f"批次庫存 {r['before']:g} → {r['after']:g}"] +
                              ([f"損失（進價 × 數量）NT${r['cost']:,.0f}"] if r.get("cost") is not None else []),
                              ["已出庫並釋放庫位", "計入損失報表"])
    return back(f"/expiry?card={card}")


@router.post("/batch/{bid}/expiry")
def batch_expiry(request: Request, bid: int, expiry: str = Form(...)):
    ops.set_expiry(bid, expiry, actor())
    alerts.refresh_notifications()
    return back("/expiry", msg="已補填到期日，恢復自動配貨")


# ---------------------------------------------------------------- 寄售糕粿 (14)

@router.get("/consign", response_class=HTMLResponse)
def consign_page(request: Request):
    return render(request, "ops/consign.html", data=reports.consignment(),
                  products=[p for p in engine.products() if p["category"] == CONSIGN])


@router.post("/consign")
def consign_add(request: Request, day: str = Form(...), festival: str = Form(...), pid: str = Form(...),
                received: float = Form(0), wholesale: float = Form(0), retail: float = Form(0), returned: float = Form(0),
                adjust: float = Form(0), note: str = Form("")):
    if adjust and not note.strip():
        return back("/consign", err="調整要寫依據")
    with db.tx() as c:
        c.execute("INSERT INTO consign_ledger(date,festival,product_id,received,wholesale,retail,returned,adjust,note) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", (day, festival, pid, received, wholesale, retail, returned, adjust, note))
    return back("/consign", msg="已記錄")


# ---------------------------------------------------------------- 晨報 (15.1) & 寄件匣

@router.get("/morning", response_class=HTMLResponse)
def morning_page(request: Request):
    ctx = Context()
    res = alerts.compute(ctx)
    body, line, _ = alerts.morning_text(res, ctx)
    sent = db.q("SELECT * FROM outbox WHERE dedup_key LIKE 'moho:%' ORDER BY id DESC LIMIT 20")
    binds = db.q("SELECT * FROM bindings ORDER BY name")
    return render(request, "ops/morning.html", res=res, body=body, line=line, sent=sent, binds=binds,
                  cfg=store.get("morning"))


@router.post("/morning/run")
def morning_run(request: Request, reason: str = Form(""), resend: str = Form("")):
    try:
        r = alerts.run_morning("手動", reason, force_resend=resend == "1")
    except ValueError as e:
        return back("/morning", err=str(e))
    return back("/morning", msg="晨報已寄出（Email＋LINE）" if r["sent"] else "今天的晨報已經寄過，沒有重寄（要補寄請寫原因）")


@router.post("/bind")
def bind(request: Request, name: str = Form(...), code: str = Form(...)):
    row = db.q1("SELECT * FROM bindings WHERE name=?", (name,))
    if not row or row["code"] != code.strip():
        return back(request.headers.get("referer") or "/morning", err="綁定碼不對")
    with db.tx() as c:
        c.execute("UPDATE bindings SET bound=1 WHERE name=?", (name,))
    return back(request.headers.get("referer") or "/morning", msg=f"{name} 已綁定，之後收得到 LINE 推播")


@router.get("/outbox", response_class=HTMLResponse)
def outbox_page(request: Request, id: int | None = None):
    rows = db.q("SELECT * FROM outbox ORDER BY id DESC LIMIT 100")
    sel = db.q1("SELECT * FROM outbox WHERE id=?", (id,)) if id else (rows[0] if rows else None)
    if sel:
        sel["files"] = [Path(p) for p in db.jload(sel["attachments"], [])]
    return render(request, "ops/outbox.html", rows=rows, sel=sel)


@router.get("/download")
def download(request: Request, path: str):
    if role() == GUEST:
        return back("/outbox", err="訪客不能下載附件（規格書 19 章）")
    p = Path(path).resolve()
    if config.VAR_DIR.resolve() not in p.parents or not p.exists():
        raise HTTPException(404)
    return FileResponse(p, filename=p.name)


# ---------------------------------------------------------------- 報表 (17)

@router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, kind: str = "daily", day: str | None = None, by: str = "product"):
    last = D(db.get_setting("last_closed_date") or "2026-09-13")
    if kind == "weekly":
        d = D(day) if day else last
        data = reports.weekly(d - timedelta(d.weekday()), by)
    elif kind == "loss":
        data = reports.losses()
    elif kind == "validation":
        data = reports_validation_cached()
    else:
        d = D(day) if day else db.today()
        data = reports.daily(d)
        ctx = Context()
        data["freezer"] = next((r for r in ctx.freezer(14) if r["day"] == d), None)
    return render(request, "ops/reports.html", kind=kind, data=data, by=by, day=day)


# ---------------------------------------------------------------- 設定 (5.3)

@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    cats = [r["category"] for r in db.q("SELECT DISTINCT category FROM products ORDER BY id")]
    shelf = {r["category"]: r["s"] for r in db.q("SELECT category, MIN(CAST(shelf_days AS INTEGER)) s FROM products GROUP BY category")}
    return render(request, "ops/settings.html", rows=store.all_settings(), cats=cats, shelf=shelf,
                  rules=db.q("SELECT * FROM coef_rules ORDER BY start"), hist=db.q("SELECT * FROM settings_history ORDER BY id DESC LIMIT 20"),
                  binds=db.q("SELECT * FROM bindings"))


@router.post("/settings")
async def settings_save(request: Request):
    g = guard((OWNER,), "/settings", "修改設定")
    if g:
        return g
    form = await request.form()
    cats = [r["category"] for r in db.q("SELECT DISTINCT category FROM products ORDER BY id")]
    store.put("sucai_categories", [c for c in cats if form.get(f"sucai_{c}")], actor())
    thr = {}
    for c in cats:
        v = str(form.get(f"thr_{c}", "")).strip()
        if v:
            thr[c] = int(v)
    store.put("expiry_threshold", thr, actor())
    store.put("safety_days", {k: int(form.get(f"sd_{k}") or 3) for k in ("冷凍", "常溫", "冷藏")}, actor())
    store.put("freezer", {"capacity": int(form.get("cap") or 90), "warn": int(form.get("warn") or 81)}, actor())
    m = dict(store.get("morning"))
    m["time"] = form.get("mtime") or "07:50"
    store.put("morning", m, actor())
    store.put("test_inbox", form.get("inbox") or "test-inbox@example.com", actor())
    alerts.refresh_notifications()
    return back("/settings", msg="設定已儲存（記錄版次與修改人）")


@router.post("/settings/rule")
def settings_rule(request: Request, rid: int = Form(0), name: str = Form(...), start: str = Form(...), end: str = Form(...),
                  factor: float = Form(...), categories: str = Form(...)):
    g = guard((OWNER,), "/settings", "修改節日係數")
    if g:
        return g
    import json
    cats = [c.strip() for c in categories.replace("，", ",").split(",") if c.strip()]
    with db.tx() as c:
        if rid:
            c.execute("UPDATE coef_rules SET name=?, start=?, end=?, factor=?, categories=? WHERE id=?",
                      (name, start, end, factor, json.dumps(cats, ensure_ascii=False), rid))
        else:
            c.execute("INSERT INTO coef_rules(name,start,end,categories,factor,note) VALUES (?,?,?,?,?,?)",
                      (name, start, end, json.dumps(cats, ensure_ascii=False), factor, "店家新增"))
        ops.audit(c, actor(), "修改節日係數", name, None, {"start": start, "end": end, "factor": factor, "cats": cats})
    return back("/settings", msg="節日係數已更新")


@router.get("/settings.xlsx")
def settings_export(request: Request):
    p = excelout.settings_xlsx(store.all_settings())
    return FileResponse(p, filename=p.name)


@router.post("/settings/import")
async def settings_import(request: Request, file: UploadFile = File(...)):
    g = guard((OWNER,), "/settings", "匯入設定")
    if g:
        return g
    tmp = config.VAR_DIR / "files" / "import_settings.xlsx"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(await file.read())
    try:
        vals, rules = excelout.read_settings_xlsx(tmp)
    except Exception as e:  # noqa: BLE001
        return back("/settings", err=f"讀不到設定檔：{e}")
    for k, v in vals.items():
        if k in store.DEFAULTS:
            store.put(k, v, actor())
    if rules:
        with db.tx() as c:
            c.execute("DELETE FROM coef_rules")
            for r in rules:
                c.execute("INSERT INTO coef_rules(name,start,end,categories,factor,note) VALUES (?,?,?,?,?,?)",
                          (r["name"], r["start"], r["end"], r["categories"], r["factor"], r["note"]))
    return back("/settings", msg=f"已匯入 {len(vals)} 項設定、{len(rules)} 條節日係數")


# ---------------------------------------------------------------- 規則說明、名詞、導入設定 (16)

@router.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request):
    ctx = Context()
    a10 = replenish.suggest_one(ctx, "A10")
    c06 = replenish.suggest_one(ctx, "C06")
    return render(request, "ops/rules.html", ctx=ctx, a10=a10, c06=c06, s=ctx.sim("A10"), fz=ctx.freezer(3),
                  cfg=store.get("freezer"), sd=store.get("safety_days"), thr=store.get("expiry_threshold"),
                  lead=ctx.leads["A"], rules=engine.coef_rules(), sucai=store.get("sucai_categories"))


# ---------------------------------------------------------------- 訂單與改期 (6.4, 6.5)

@router.post("/orders/{oid}/reschedule")
def order_reschedule_request(request: Request, oid: str, new_date: str = Form(...), reason: str = Form("")):
    o = db.q1("SELECT * FROM orders WHERE id=?", (oid,))
    with db.tx() as c:
        c.execute("INSERT INTO reschedules(order_id,old_date,new_date,status,reason,created_at) VALUES (?,?,?,?,?,?)",
                  (oid, o["pickup_date"], new_date, "申請中", reason or "何小姐登錄", db.now_iso()))
    notify.notify(f"resched:{oid}:{new_date}", "客戶改期", "需處理", f"{oid} 申請改到 {new_date}", reason,
                  f"/reschedules")
    return back("/reschedules", msg="已建立改期申請；核准前照原日期計算")


@router.get("/reschedules", response_class=HTMLResponse)
def reschedules_page(request: Request):
    rows = db.q("SELECT r.*, o.customer_id, c.name FROM reschedules r JOIN orders o ON o.id=r.order_id "
                "JOIN customers c ON c.id=o.customer_id ORDER BY r.status != '申請中', r.id DESC LIMIT 50")
    previews = {}
    ctx = Context()
    for r in rows:
        if r["status"] != "申請中":
            continue
        # preview: move this order's demand to the new date
        lines = db.q("SELECT product_id, qty - COALESCE(picked,0) q FROM order_lines WHERE order_id=?", (r["order_id"],))
        over = {}
        for l in lines:
            if ctx.products[l["product_id"]]["storage"] == "冷凍":
                over[l["product_id"]] = None
        with db.tx() as c:
            c.execute("UPDATE orders SET pickup_date=? WHERE id=?", (r["new_date"], r["order_id"]))
        try:
            ctx2 = Context()
            after = ctx2.freezer(14)
            short = [(l["product_id"], sum(x.short for x in ctx2.sim(l["product_id"]).rows)) for l in lines]
        finally:
            with db.tx() as c:
                c.execute("UPDATE orders SET pickup_date=? WHERE id=?", (r["old_date"], r["order_id"]))
        previews[r["id"]] = {"before": ctx.freezer(14), "after": after,
                             "short": [s for s in short if s[1] > 1e-9]}
    return render(request, "ops/reschedules.html", rows=rows, previews=previews, cfg=store.get("freezer"))


@router.post("/reschedules/{rid}/decide")
def reschedule_decide(request: Request, rid: int, decision: str = Form(...), reason: str = Form("")):
    g = guard((OWNER,), "/reschedules", "核准改期")
    if g:
        return g
    r = db.q1("SELECT * FROM reschedules WHERE id=?", (rid,))
    with db.tx() as c:
        if decision == "approve":
            c.execute("UPDATE orders SET pickup_date=?, version=version+1 WHERE id=?", (r["new_date"], r["order_id"]))
            c.execute("UPDATE reschedules SET status='已核准', decided_at=?, decided_by=? WHERE id=?",
                      (db.now_iso(), actor(), rid))
        else:
            c.execute("UPDATE reschedules SET status='已拒絕', reason=COALESCE(reason,'')||?, decided_at=?, decided_by=? "
                      "WHERE id=?", (f"；拒絕原因：{reason}", db.now_iso(), actor(), rid))
        ops.audit(c, actor(), "改期" + ("核准" if decision == "approve" else "拒絕"), r["order_id"], r["old_date"], r["new_date"])
    notify.resolve(f"resched:{r['order_id']}:{r['new_date']}")
    alerts.refresh_notifications()
    o = db.q1("SELECT customer_id FROM orders WHERE id=?", (r["order_id"],))
    from .intake import pipeline
    pipeline.send_out(o["customer_id"], "text", f"您的訂單 {r['order_id']} 已改到 {r['new_date']}。" if decision == "approve"
                      else f"抱歉，訂單 {r['order_id']} 無法改期，維持 {r['old_date']}。")
    return back("/reschedules", msg="已核准，需求移到新日期" if decision == "approve" else "已拒絕，保留原日期")


# ---------------------------------------------------------------- 權限、稽核、備份與復原、示範模式 (16, 19)

@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request):
    return render(request, "ops/audit.html", rows=db.q("SELECT * FROM audit ORDER BY id DESC LIMIT 200"))


def key_numbers() -> dict:
    ctx = Context()
    a10 = replenish.suggest_one(ctx, "A10")
    fz = ctx.freezer(3)
    return {"A10 建議箱數": a10.cases, "A10 應補量": round(a10.need, 2), "目前冷凍庫": ctx.freezer_now(),
            "第二天尖峰": fz[1]["peak"], "第二天打烊": fz[1]["close"],
            "批次數": db.q1("SELECT COUNT(*) n FROM batches")["n"], "事件數": db.q1("SELECT COUNT(*) n FROM inv_events")["n"]}


@router.post("/backup")
def backup(request: Request):
    d = config.VAR_DIR / "backups"
    d.mkdir(parents=True, exist_ok=True)
    name = f"moho-{db.now().strftime('%Y%m%d-%H%M%S')}.db"
    import sqlite3
    src = sqlite3.connect(config.DB_PATH)
    dst = sqlite3.connect(d / name)
    src.backup(dst)
    src.close()
    dst.close()
    return back("/dev", msg=f"已備份：{name}")


@router.post("/restore-verify")
def restore_verify(request: Request, name: str = Form(...)):
    """Restore a backup into an independent copy and recompute; the numbers must match (spec 19)."""
    src = config.VAR_DIR / "backups" / name
    if not src.exists():
        return back("/dev", err="找不到備份")
    test = config.VAR_DIR / "restore_test.db"
    shutil.copy(src, test)
    cur = key_numbers()
    saved = config.DB_PATH
    config.DB_PATH = test
    try:
        restored = key_numbers()
    finally:
        config.DB_PATH = saved
    same = cur == restored
    detail = "；".join(f"{k} {cur[k]} / {restored[k]}" for k in cur)
    return back("/dev", msg=("✓ 還原到獨立環境重算，數字一致：" if same else "數字不同：") + detail)


@router.post("/demo/start")
def demo_start(request: Request):
    if config.DEMO_ACTIVE:
        return back("/today")
    demo = config.VAR_DIR / "demo.db"
    import sqlite3
    src = sqlite3.connect(config.DB_PATH)
    dst = sqlite3.connect(demo)
    src.backup(dst)
    src.close()
    dst.close()
    config.MAIN_DB_PATH = config.DB_PATH
    config.DB_PATH = demo
    config.DEMO_ACTIVE = True
    return back("/demo", msg="已進入示範模式")


@router.post("/demo/stop")
def demo_stop(request: Request):
    if config.DEMO_ACTIVE:
        config.DB_PATH = config.MAIN_DB_PATH
        config.DEMO_ACTIVE = False
    return back("/today", msg="已結束示範，回到正式資料（示範期間的操作都沒有寫入）")


@router.get("/demo", response_class=HTMLResponse)
def demo_page(request: Request):
    return render(request, "ops/demo.html")


# ---------------------------------------------------------------- 驗收檢查 (20)

_ACC: dict = {}


@router.get("/acceptance", response_class=HTMLResponse)
def acceptance_page(request: Request):
    return render(request, "ops/acceptance.html", res=_ACC.get("res"), when=_ACC.get("when"))


@router.post("/acceptance/run")
def acceptance_run(request: Request):
    from .domain import acceptance
    _ACC["res"] = acceptance.run()
    _ACC["when"] = db.now_iso()
    return back("/acceptance")


@router.post("/inventory/confirm-zero")
def inventory_confirm_zero(request: Request, pid: str = Form(...)):
    lst = set(db.jload(db.get_setting("confirmed_zero"), []))
    lst.add(pid)
    db.set_setting("confirmed_zero", db.jdump(sorted(lst)))
    with db.tx() as c:
        ops.audit(c, actor(), "確認缺貨（庫存填 0）", pid, None, 0)
    return back("/inventory", msg=f"{pid} 已確認缺貨，庫存為 0")
