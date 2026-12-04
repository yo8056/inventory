"""睦和素食商行 本機開發版 — developer console for exploring the product design."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import uuid
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import config, db, notify, seed
from .intake import extract, pipeline, stt, workflow
from .intake.catalog import LEVEL_LABEL, Catalog
from .scenarios import SCENARIOS, run_scenario

app = FastAPI(title="睦和素食商行 本機開發版")
HERE = Path(__file__).parent
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals["zip"] = zip


def _qround(v) -> int:
    """給人看的數量取整數（四捨五入）；計算仍用原本的小數。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    return int(f + 0.5) if f >= 0 else -int(-f + 0.5)


def _qty(v, unit: str = "") -> str:
    if v is None or v == "":
        return ""
    return f"{_qround(v)} {unit or ''}".strip()


def _rate(v, unit: str = "") -> str:
    """日均：保留一位小數，標每天。"""
    try:
        return f"{float(v):.1f} {unit or ''}/天".replace(" /", "/")
    except (TypeError, ValueError):
        return ""


templates.env.filters["qround"] = _qround
templates.env.filters["qty"] = _qty
templates.env.filters["rate"] = _rate


@app.on_event("startup")
def _startup() -> None:
    config.ensure_dirs()
    seed.ensure_seeded()
    if (db.get_setting("scheduler") or "on") == "on":
        from .domain import alerts
        alerts.start_scheduler()


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    workflow.check_timeouts()
    ctx.update(
        request=request,
        today=db.fmt_date(db.today()),
        provider=db.get_setting("llm_provider"),
        model=db.get_setting("claude_model"),
        stt_provider=stt.active_provider(),
        open_notifications=notify.open_count(),
        open_drafts=db.q1("SELECT COUNT(*) AS n FROM drafts WHERE status IN ('客戶已確認','客戶要修改')")["n"],
        fmt_date=db.fmt_date, fmt_ts=workflow.fmt_ts, LEVEL_LABEL=LEVEL_LABEL, short=extract.short_supplier,
        err=request.query_params.get("err"), msg=request.query_params.get("msg"),
        embed=request.query_params.get("embed") == "1",
        nav=NAV.get(request.url.path.strip("/").split("/")[0], ""),
        role=db.get_setting("role") or "店主",
        pos_cutoff=(db.get_setting("last_closed_date") or "")[5:].replace("-", "/"),
        STATUS_LABEL=workflow.STATUS_LABEL,
        demo_mode=config.DEMO_ACTIVE,
    )
    cid = request.query_params.get("card")
    if cid and cid.isdigit() and "action" not in ctx:
        card = db.q1("SELECT * FROM action_cards WHERE id=?", (int(cid),))
        if card:
            card["changes"] = db.jload(card["changes"], [])
            card["effects"] = db.jload(card["effects"], [])
            ctx["global_card"] = card
    return templates.TemplateResponse(request, name, ctx)


NAV = {"today": "today", "drafts": "drafts", "orders": "orders", "pickups": "pickups", "inventory": "inventory",
       "future": "future", "freezer": "freezer", "expiry": "expiry", "consign": "consign", "replenish": "replenish",
       "purchasing": "purchasing", "po": "purchasing", "forecast": "forecast", "close": "close", "morning": "morning",
       "notifications": "notifications", "reports": "reports", "settings": "settings", "rules": "rules",
       "customers": "customers", "items": "items", "sim": "sim", "form": "form", "outbox": "outbox",
       "acceptance": "acceptance", "dev": "dev", "pos": "close", "reschedules": "orders",
       "audit": "audit", "tour": "tour", "demo": "tour", "connect": "connect", "typos": "typos"}


def back(url: str, err: str | None = None, msg: str | None = None, embed: bool = False) -> RedirectResponse:
    url, _, frag = url.partition("#")  # query goes before the #anchor
    sep = "&" if "?" in url else "?"
    if err:
        url += f"{sep}err={quote(err)}"
        sep = "&"
    if msg:
        url += f"{sep}msg={quote(msg)}"
        sep = "&"
    if embed:
        url += f"{sep}embed=1"
    return RedirectResponse(url + (f"#{frag}" if frag else ""), status_code=303)


def _embed(request: Request) -> bool:
    return request.query_params.get("embed") == "1"


# ---------------- home / studio ----------------

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return RedirectResponse("/today")


@app.get("/intro", response_class=HTMLResponse)
def intro(request: Request):
    return render(request, "home.html", scenarios=SCENARIOS)


@app.get("/studio", response_class=HTMLResponse)
def studio(request: Request, c: str = "K06"):
    return render(request, "studio.html", c=c)


# ---------------- LINE simulator ----------------

def _customers() -> list[dict]:
    return db.q("SELECT * FROM customers ORDER BY id")


@app.get("/sim", response_class=HTMLResponse)
def sim(request: Request, c: str = "K06"):
    cust = db.q1("SELECT * FROM customers WHERE id=?", (c,))
    if not cust:
        raise HTTPException(404)
    days = sorted({m["at"].date().isoformat() for m in seed.parse_line_export()})
    staff = db.q("SELECT * FROM outbox WHERE channel='line' ORDER BY id DESC LIMIT 12")
    from .intake import tokens
    return render(request, "sim.html", customers=_customers(), cust=cust, scenarios=SCENARIOS, days=days, staff=staff,
                  ctoken=tokens.customer_token(c))


@app.get("/sim/chat/{cid}", response_class=HTMLResponse)
def sim_chat(request: Request, cid: str):
    msgs = db.q("SELECT * FROM messages WHERE customer_id=? ORDER BY created_at, id", (cid,))
    for m in msgs:
        m["payload"] = db.jload(m["payload"])
    status = "AI 整理中…" if cid in pipeline._busy else ("等客戶停止傳訊後整理…" if cid in pipeline._timers else "")
    used = {r["token"] for r in db.q("SELECT token FROM used_tokens")}
    return templates.TemplateResponse(request, "_chat.html", {"request": request, "msgs": msgs, "status": status,
                                                              "fmt_ts": workflow.fmt_ts, "cid": cid, "used": used})


@app.post("/sim/send")
def sim_send(c: str = Form(...), text: str = Form(...)):
    text = text.strip()
    if text:
        kind = seed.kind_of(text)
        pipeline.receive(c, kind, text)
    return JSONResponse({"ok": True})


@app.post("/sim/voice")
async def sim_voice(c: str = Form(...), manual: str = Form(""), audio: UploadFile | None = File(None)):
    path = None
    if audio is not None and audio.filename:
        ext = Path(audio.filename).suffix or ".webm"
        path = config.AUDIO_DIR / f"{uuid.uuid4().hex}{ext}"
        with path.open("wb") as f:
            shutil.copyfileobj(audio.file, f)
    if path is None and not manual.strip():
        return JSONResponse({"ok": False, "error": "請錄音、上傳音檔，或填寫模擬辨識文字"}, status_code=400)
    pipeline.receive(c, "voice", "[語音]", audio_path=str(path) if path else None, manual_transcript=manual)
    return JSONResponse({"ok": True})


@app.post("/sim/postback")
def sim_postback(c: str = Form(...), token: str = Form(...)):
    return JSONResponse({"reply": workflow.handle_postback(token, c)})


@app.post("/sim/process")
def sim_process(c: str = Form(...)):
    pipeline.process_now(c)
    return JSONResponse({"ok": True})


@app.post("/sim/scenario")
def sim_scenario(key: str = Form(...)):
    cid = run_scenario(key)
    return back(f"/sim?c={cid}")


@app.post("/sim/import")
def sim_import(day: str = Form(...)):
    names = {c["name"]: c["id"] for c in _customers()}
    touched: dict[str, None] = {}
    last_customer = None
    for m in seed.parse_line_export():
        if m["at"].date().isoformat() != day:
            continue
        ext = "import:" + hashlib.sha1(f"{m['at']}|{m['sender']}|{m['text']}".encode()).hexdigest()[:16]
        ts = m["at"].isoformat(sep=" ")
        if m["sender"] == config.STORE_NAME:
            if last_customer and not db.q1("SELECT 1 AS x FROM messages WHERE ext_id=?", (ext,)):
                with db.tx() as c:
                    c.execute("INSERT INTO messages(customer_id,direction,source,ext_id,kind,text,state,created_at) "
                              "VALUES (?,?,?,?,?,?,?,?)", (last_customer, "out", "import", ext, "text", m["text"],
                                                          "processed", ts))
            continue
        cid = names.get(m["sender"])
        if not cid:
            continue
        last_customer = cid
        if pipeline.receive(cid, seed.kind_of(m["text"]), m["text"], source="import", created_at=ts, ext_id=ext,
                            schedule_now=False):
            touched[cid] = None
    for cid in touched:
        pipeline.process_now(cid)
    first = next(iter(touched), "K06")
    return back(f"/sim?c={first}", msg=f"匯入 {day}：{len(touched)} 位客戶的訊息，正在整理" if touched
                else f"{day} 沒有新訊息（可能已經匯入過）")


@app.get("/audio/{name}")
def audio(name: str):
    p = (config.AUDIO_DIR / name).resolve()
    if p.parent != config.AUDIO_DIR.resolve() or not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


# ---------------- workbench: drafts ----------------

@app.get("/drafts", response_class=HTMLResponse)
def drafts(request: Request, tab: str = "open"):
    where = {"open": "d.status IN ('待確認','已送確認','客戶已確認','客戶要修改','整理中')",
             "done": "d.status='已核准'", "void": "d.status='已作廢'", "all": "1=1"}.get(tab, "1=1")
    rows = db.q(f"SELECT d.*, c.name AS customer FROM drafts d JOIN customers c ON c.id=d.customer_id "
                f"WHERE {where} ORDER BY d.updated_at DESC")
    cat = Catalog()
    for r in rows:
        ls = workflow.lines_of(r["id"], include_removed=False)
        r["n_lines"] = len(ls)
        r["n_fix"] = sum(1 for x in ls if x["level"] in (1, 2))
        r["n_ask"] = len(workflow.open_questions(ls))
        r["next"], r["next_kind"] = workflow.next_step(r, ls)
        parts = []
        for x in ls:
            p = cat.product(x["product_id"]) if x["product_id"] else None
            name = x["product_name"] or f"「{x['product_text']}」"
            sup = f"（{extract.short_supplier(p['supplier'])}）" if p else ("（?）" if x["product_name"] else "")
            parts.append(f"{name}{sup} {x['qty_base'] if x['qty_base'] else x['qty']}")
        r["summary"] = "、".join(parts)
    order = {"act": 0, "wait": 1, "done": 2}
    rows.sort(key=lambda r: (order[r["next_kind"]], r["pickup_date"] or "9999"))
    busy = [c for c in _customers() if pipeline.is_busy(c["id"])]
    return render(request, "drafts.html", rows=rows, tab=tab, busy=busy)


@app.get("/drafts/{did}", response_class=HTMLResponse)
def draft_detail(request: Request, did: int, card: int | None = None):
    d = db.q1("SELECT d.*, c.name AS customer, c.delivery FROM drafts d JOIN customers c ON c.id=d.customer_id "
              "WHERE d.id=?", (did,))
    if not d:
        raise HTTPException(404)
    lines = workflow.lines_of(did)
    cat = Catalog()
    for ln in lines:
        ln["product"] = cat.product(ln["product_id"]) if ln["product_id"] else None
        last = workflow.last_bought(d["customer_id"], ln["product_name"]) if ln["product_name"] else None
        ln["opts"] = sorted((cat.product(x) for x in ln["supplier_options"]), key=lambda o: o["id"] != last)
        ln["last_id"] = last
        cand_products = []
        for nm in ln["candidates"]:
            cand_products += cat.by_name.get(nm, [])
        ln["cand_products"] = cand_products
        if ln["product_name"] and ln["answered_by"] is None:
            ln["supplier_reason"] = cat.resolve_supplier(ln["product_name"], d["customer_id"])[2]
    msgs = db.q("SELECT * FROM messages WHERE draft_id=? ORDER BY created_at, id", (did,))
    for m in msgs:
        m["payload"] = db.jload(m["payload"])
        m["segments"] = db.jload(m["stt_segments"], [])
        m["audio_name"] = Path(m["audio_path"]).name if m["audio_path"] else None
    preview = None
    if d["status"] not in ("已核准", "已作廢") and workflow.active(lines):
        preview = workflow.build_confirmation(d, lines)
    confs = db.q("SELECT * FROM confirmations WHERE draft_id=? ORDER BY id DESC", (did,))
    action = db.q1("SELECT * FROM action_cards WHERE id=?", (card,)) if card else None
    if action:
        action["changes"] = db.jload(action["changes"], [])
        action["effects"] = db.jload(action["effects"], [])
    products = sorted(cat.products, key=lambda p: (p["name"], p["id"]))
    suggest = None
    next_label, next_kind = workflow.next_step(d, lines)
    return render(request, "draft.html", d=d, lines=lines, msgs=msgs, notes=db.jload(d["notes"], []),
                  next_label=next_label, next_kind=next_kind, suggest=suggest,
                  blockers=workflow.blockers(d, lines), preview=preview, confs=confs, action=action,
                  products=products, busy=pipeline.is_busy(d["customer_id"]))


@app.get("/drafts/{did}/state")
def draft_state(did: int):
    d = db.q1("SELECT version,status,customer_id FROM drafts WHERE id=?", (did,))
    if not d:
        raise HTTPException(404)
    n = db.q1("SELECT COUNT(*) AS n FROM messages WHERE draft_id=?", (did,))["n"]
    return {"v": d["version"], "s": d["status"], "busy": pipeline.is_busy(d["customer_id"]), "n": n}


@app.post("/drafts/{did}/line/{lid}")
def draft_line(request: Request, did: int, lid: int, action: str = Form("save"), product_id: str = Form(""),
               qty: str = Form(""), unit_text: str = Form("")):
    try:
        workflow.edit_line(did, lid, product_id=product_id or None, qty=int(qty) if qty.strip() else None,
                           unit_text=unit_text.strip() or None, remove=action == "remove", restore=action == "restore")
    except workflow.WorkflowError as e:
        return back(f"/drafts/{did}", err=str(e), embed=_embed(request))
    return back(f"/drafts/{did}", embed=_embed(request))


@app.post("/drafts/{did}/add")
def draft_add(request: Request, did: int, product_id: str = Form(...), qty: int = Form(...),
              unit_text: str = Form("")):
    workflow.add_line(did, product_id, qty, unit_text.strip() or None)
    return back(f"/drafts/{did}", embed=_embed(request))


@app.post("/drafts/{did}/pickup")
def draft_pickup(request: Request, did: int, pickup: str = Form(...)):
    workflow.set_pickup(did, date.fromisoformat(pickup).isoformat())
    return back(f"/drafts/{did}", embed=_embed(request))


@app.post("/drafts/{did}/confirm")
def draft_confirm(request: Request, did: int):
    try:
        workflow.send_confirmation(did)
    except workflow.WorkflowError as e:
        return back(f"/drafts/{did}", err=str(e), embed=_embed(request))
    return back(f"/drafts/{did}", msg="已把最新草稿再傳一次給客戶", embed=_embed(request))


@app.post("/drafts/{did}/discount")
def draft_discount(request: Request, did: int, discount: str = Form(""), discount_reason: str = Form("")):
    if (db.get_setting("role") or "店主") != "店主":
        return back(f"/drafts/{did}", err="只有店主可以設定折讓", embed=_embed(request))
    try:
        workflow.set_discount(did, discount, discount_reason)
    except workflow.WorkflowError as e:
        return back(f"/drafts/{did}", err=str(e), embed=_embed(request))
    return back(f"/drafts/{did}", msg="折讓已記下，核准時套用" if discount.strip() else "已取消折讓",
                embed=_embed(request))


@app.post("/drafts/{did}/approve")
def draft_approve(request: Request, did: int, merge: str = Form("")):
    if (db.get_setting("role") or "店主") != "店主":
        return back(f"/drafts/{did}", err="只有店主可以核准訂單", embed=_embed(request))
    try:
        oid, card = workflow.approve(did, merge_into_parent=merge == "1")
    except workflow.WorkflowError as e:
        return back(f"/drafts/{did}", err=str(e), embed=_embed(request))
    return back(f"/drafts/{did}?card={card}", embed=_embed(request))


@app.post("/drafts/{did}/void")
def draft_void(request: Request, did: int):
    workflow.void(did)
    return back(f"/drafts/{did}", msg="草稿已作廢", embed=_embed(request))


@app.post("/drafts/{did}/reprocess")
def draft_reprocess(request: Request, did: int):
    d = db.q1("SELECT customer_id FROM drafts WHERE id=?", (did,))
    pipeline.process_now(d["customer_id"], force=True)
    return back(f"/drafts/{did}", msg="已請 AI 重新整理", embed=_embed(request))


# ---------------- orders ----------------

@app.get("/orders", response_class=HTMLResponse)
def orders(request: Request, scope: str = "new"):
    where = "o.source != '歷史紀錄'" if scope == "new" else "1=1"
    rows = db.q(f"SELECT o.*, c.name AS customer, (SELECT COUNT(*) FROM order_lines l WHERE l.order_id=o.id) AS n "
                f"FROM orders o LEFT JOIN customers c ON c.id=o.customer_id WHERE {where} "
                f"ORDER BY o.created_at DESC, o.id DESC LIMIT 300")
    return render(request, "orders.html", rows=rows, scope=scope)


@app.get("/orders/{oid}", response_class=HTMLResponse)
def order_detail(request: Request, oid: str):
    o = db.q1("SELECT o.*, c.name AS customer FROM orders o LEFT JOIN customers c ON c.id=o.customer_id "
              "WHERE o.id=?", (oid,))
    if not o:
        raise HTTPException(404)
    lines = db.q("SELECT l.*, p.name, p.supplier, p.wholesale FROM order_lines l LEFT JOIN products p "
                 "ON p.id=l.product_id WHERE order_id=?", (oid,))
    res = db.q("SELECT * FROM reschedules WHERE order_id=? ORDER BY id", (oid,))
    return render(request, "order.html", o=o, lines=lines, res=res)


# ---------------- notifications ----------------

@app.get("/notifications", response_class=HTMLResponse)
def notifications(request: Request):
    rows = db.q("SELECT * FROM notifications ORDER BY status='closed', "
                "CASE level WHEN '需處理' THEN 0 WHEN '提醒' THEN 1 ELSE 2 END, updated_at DESC LIMIT 200")
    return render(request, "notifications.html", rows=rows)


@app.post("/notifications/{nid}/close")
def notification_close(request: Request, nid: int):
    with db.tx() as c:
        c.execute("UPDATE notifications SET status='closed', updated_at=? WHERE id=?", (db.now_iso(), nid))
    return back("/notifications", embed=_embed(request))


# ---------------- master data ----------------

@app.get("/customers", response_class=HTMLResponse)
def customers(request: Request):
    friends = db.q("SELECT u.*, c.name AS cust_name, c.type AS cust_type FROM line_users u "
                   "LEFT JOIN customers c ON c.id=u.customer_id ORDER BY (c.type='零售') DESC, u.followed_at DESC")
    from . import line
    return render(request, "customers.html", customers=_customers(), friends=friends, line_live=line.live(),
                  wholesale=[c for c in _customers() if c["type"] != seed.RETAIL])


@app.get("/typos", response_class=HTMLResponse)
def typos_page(request: Request):
    """常見錯字與修正建議（所有客戶共用，規格書 6.6）。"""
    cat = Catalog()
    hints = db.q("SELECT * FROM typo_hints ORDER BY updated_at DESC, written")
    return render(request, "typos.html", hints=hints, names=sorted(cat.by_name), suggestions=typo_suggestions(cat))


def typo_suggestions(cat: Catalog | None = None) -> list[dict]:
    """待處理的錯字修正建議，次數多的在前；有歧義的標出原因、不能加入。"""
    cat = cat or Catalog()
    rows = db.q("SELECT * FROM typo_suggestions WHERE status='待處理' ORDER BY count DESC, last_seen DESC")
    per_written = defaultdict(set)
    for r in rows:
        per_written[r["written"]].add(r["product_name"])
    out = []
    for r in rows:
        why = None
        if r["product_name"] not in cat.by_name:
            why = "主檔已經沒有這個品項"
        elif len(per_written[r["written"]]) > 1:
            why = f"同一個寫法被更正成不同品項：{'、'.join(sorted(per_written[r['written']]))}"
        else:
            why = cat.term_conflict(r["written"], r["product_name"])
        out.append(dict(r, blocked=why))
    return out


@app.post("/typos/suggestion")
def typo_suggestion(request: Request, written: str = Form(...), product_name: str = Form(...), action: str = Form(...)):
    """何小姐處理修正建議：加入常見錯字表，或忽略（之後再出現也不再列出）。"""
    if (db.get_setting("role") or "店主") != "店主":
        return back("/typos#suggest", err="只有店主可以修改常見錯字表")
    if action == "add":
        why = next((x["blocked"] for x in typo_suggestions() if x["written"] == written
                    and x["product_name"] == product_name), "找不到這筆建議")
        if why:
            return back("/typos#suggest", err=why)
        with db.tx() as c:
            c.execute("INSERT INTO typo_hints(written,product_name,updated_at) VALUES (?,?,?) ON CONFLICT(written) "
                      "DO UPDATE SET product_name=excluded.product_name, updated_at=excluded.updated_at",
                      (written, product_name, db.now_iso()))
            c.execute("UPDATE typo_suggestions SET status='已加入' WHERE written=? AND product_name=?", (written, product_name))
        return back("/typos#suggest", msg=f"已加入常見錯字表：「{written}」→ {product_name}")
    with db.tx() as c:
        c.execute("UPDATE typo_suggestions SET status='已忽略' WHERE written=? AND product_name=?", (written, product_name))
    return back("/typos#suggest", msg=f"已忽略「{written}」→ {product_name}")


@app.post("/terms/save")
def term_save(request: Request, written: str = Form(...), product_name: str = Form(...), old_written: str = Form("")):
    """何小姐維護常見錯字表：所有客戶共用，只當作給 AI 的提示（店方決議 2026/12/3）。"""
    from .intake.textnorm import clean
    w = clean(written)
    if (db.get_setting("role") or "店主") != "店主":
        return back("/typos#typos", err="只有店主可以修改常見錯字表")
    if not w:
        return back("/typos#typos", err="請填客戶的寫法")
    cat = Catalog()
    if product_name not in cat.by_name:
        return back("/typos#typos", err=f"主檔沒有「{product_name}」")
    if w == clean(product_name):
        return back("/typos#typos", err="寫法和品名一樣，不需要列")
    why = cat.term_conflict(w, product_name)
    if why:
        return back("/typos#typos", err=why)
    with db.tx() as c:
        if old_written and old_written != w:
            c.execute("DELETE FROM typo_hints WHERE written=?", (old_written,))
        c.execute("INSERT INTO typo_hints(written,product_name,updated_at) VALUES (?,?,?) ON CONFLICT(written) "
                  "DO UPDATE SET product_name=excluded.product_name, updated_at=excluded.updated_at",
                  (w, product_name, db.now_iso()))
        c.execute("UPDATE typo_suggestions SET status='已加入' WHERE written=? AND product_name=?", (w, product_name))
    return back("/typos#typos", msg=f"已儲存：「{w}」→ {product_name}")


@app.post("/terms/delete")
def term_delete(request: Request, written: str = Form(...)):
    with db.tx() as c:
        c.execute("DELETE FROM typo_hints WHERE written=?", (written,))
    return back("/typos#typos", msg=f"已刪除「{written}」", embed=_embed(request))


@app.get("/items", response_class=HTMLResponse)
def items(request: Request):
    groups: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for p in db.q("SELECT * FROM products ORDER BY id"):
        groups[p["storage"]][p["category"]].append(p)
    order = ["冷凍", "冷藏", "常溫", "當日鮮品"]
    return render(request, "items.html", groups=[(s, groups[s]) for s in order if s in groups])


# ---------------- customer form (LIFF stand-in) ----------------

@app.get("/form", response_class=HTMLResponse)
def form_page(request: Request, c: str = ""):
    c = _who(request, c)
    cat = Catalog()
    cust = cat.customers.get(c)
    freq = cat.freq.get(c, {})
    names = sorted(cat.names, key=lambda n: (-freq.get(n, 0), n))
    data = []
    for n in names:
        ps = cat.by_name[n]
        chosen, _, _ = cat.resolve_supplier(n, c)
        last = db.q1("SELECT l.product_id FROM order_lines l JOIN orders o ON o.id=l.order_id JOIN products p ON "
                     "p.id=l.product_id WHERE o.customer_id=? AND p.name=? ORDER BY o.order_date DESC LIMIT 1", (c, n))
        default = last["product_id"] if last else (chosen["id"] if chosen else "")
        data.append({"name": n, "category": ps[0]["category"], "frequent": freq.get(n, 0) > 0,
                     "suppliers": [{"id": p["id"], "label": extract.short_supplier(p["supplier"]), "unit": p["unit"]}
                                   for p in ps], "default": default})
    return _with_cookie(request, render(request, "form.html", customers=_customers() if _dev_switch() else [], cust=cust,
                                        data=data, last=_last_order(c), repeat=request.query_params.get("repeat") == "1",
                                        dev_switch=_dev_switch()))


def _last_order(c: str) -> dict | None:
    """「跟上次一樣」：上一張成立訂單的最終版本（品項、數量、供應商），由客戶選日期後正式送出。"""
    o = db.q1("SELECT * FROM orders WHERE customer_id=? AND status NOT IN ('已取消') "
              "ORDER BY order_date DESC, created_at DESC LIMIT 1", (c,))
    if not o:
        return None
    lines = db.q("SELECT l.product_id, l.qty, p.name, p.supplier, p.unit FROM order_lines l JOIN products p "
                 "ON p.id=l.product_id WHERE l.order_id=?", (o["id"],))
    return {"id": o["id"], "pickup": o["pickup_date"], "lines": [
        {"pid": r["product_id"], "qty": int(r["qty"]), "name": r["name"], "sup": extract.short_supplier(r["supplier"]),
         "unit": r["unit"]} for r in lines]}


# ---------------- customer's own orders & drafts (rich menu「我的訂單」, spec 6.8) ----------------

def _cust_or_404(c: str) -> dict:
    cust = Catalog().customers.get(c)
    if not cust:
        raise HTTPException(404)
    return cust


CUST_COOKIE = "moho_c"


def _dev_switch() -> bool:
    return (db.get_setting("dev_customer_switch") or "on") == "on"


def _who(request: Request, c: str | None = None) -> str:
    """客戶頁面是誰在看：LINE 傳來的專屬連結（t）或它留下的 cookie。
    開發模式（連線設定頁可關）才接受網址上的 ?c= 切換身分。"""
    from .intake import tokens
    cid = tokens.customer_from(request.query_params.get("t"))
    if not cid and _dev_switch() and c:
        cid = c
    cid = cid or tokens.customer_from(request.cookies.get(CUST_COOKIE))
    if not cid and _dev_switch():
        cid = "K04"
    if not cid or cid not in Catalog().customers:
        raise HTTPException(403, "請從 LINE 的「我的訂單」連結開啟這個頁面")
    return cid


def _with_cookie(request: Request, resp):
    t = request.query_params.get("t")
    from .intake import tokens
    if tokens.customer_from(t):
        resp.set_cookie(CUST_COOKIE, t, max_age=7 * 86400, httponly=True, samesite="lax")
    return resp


def _my_url(c: str, path: str = "/my") -> str:
    return f"{path}?c={c}" if _dev_switch() else path


@app.get("/my", response_class=HTMLResponse)
def my_page(request: Request, c: str = ""):
    c = _who(request, c)
    cust = _cust_or_404(c)
    cat = Catalog()
    drafts = db.q("SELECT * FROM drafts WHERE customer_id=? AND status NOT IN ('已核准','已作廢') ORDER BY id DESC", (c,))
    for d in drafts:
        d["lines"] = [ln for ln in workflow.lines_of(d["id"]) if not ln["removed"]]
        for ln in d["lines"]:
            ln["opts"] = [cat.product(x) for x in ln["supplier_options"]] if not ln["product_id"] else []
            ln["cands"] = [p for nm in ln["candidates"] for p in cat.by_name.get(nm, [])] if not ln["product_name"] else []
            ln["product"] = cat.product(ln["product_id"]) if ln["product_id"] else None
        d["left"] = len(workflow.open_questions(d["lines"])) + (0 if d["pickup_date"] else 1)
    orders = db.q("SELECT o.*, (SELECT COUNT(*) FROM order_lines l WHERE l.order_id=o.id) n FROM orders o "
                  "WHERE o.customer_id=? AND o.status='已成立' AND o.pickup_date>=? ORDER BY o.pickup_date",
                  (c, db.today().isoformat()))
    for o in orders:
        o["lines"] = db.q("SELECT l.qty, p.name, p.unit, p.supplier FROM order_lines l JOIN products p ON p.id=l.product_id "
                          "WHERE l.order_id=?", (o["id"],))
    products = sorted(cat.products, key=lambda p: (p["category"], p["name"], p["id"]))
    return _with_cookie(request, render(request, "my.html", customers=_customers() if _dev_switch() else [], cust=cust,
                                        drafts=drafts, orders=orders, products=products, dev_switch=_dev_switch()))


def _my_do(c: str, fn) -> RedirectResponse:
    try:
        fn()
    except workflow.WorkflowError as e:
        return back(_my_url(c), err=str(e))
    return back(_my_url(c), msg="已更新草稿；改好後請按「送出訂單」")


@app.post("/my/line")
def my_line(request: Request, c: str = Form(""), did: int = Form(...), lid: int = Form(...), qty: str = Form(""),
            product_id: str = Form(""), action: str = Form("save")):
    c = _who(request, c)
    return _my_do(c, lambda: workflow.customer_edit_line(did, c, lid, qty=int(qty) if qty.strip().isdigit() else None,
                                                         product_id=product_id or None, remove=action == "remove"))


@app.post("/my/add")
def my_add(request: Request, c: str = Form(""), did: int = Form(...), product_id: str = Form(...), qty: int = Form(...)):
    c = _who(request, c)
    return _my_do(c, lambda: workflow.customer_add_line(did, c, product_id, qty))


@app.post("/my/pickup")
def my_pickup(request: Request, c: str = Form(""), did: int = Form(...), pickup: str = Form(...)):
    c = _who(request, c)
    return _my_do(c, lambda: workflow.customer_set_pickup(did, c, date.fromisoformat(pickup).isoformat()))


@app.post("/my/submit")
def my_submit(request: Request, c: str = Form(""), did: int = Form(...)):
    c = _who(request, c)
    try:
        workflow.customer_submit(did, c)
    except workflow.WorkflowError as e:
        return back(_my_url(c), err=str(e))
    return back(_my_url(c), msg="已送出！何小姐確認後會通知您訂單成立")


@app.post("/form/reschedule")
def form_reschedule(request: Request, c: str = Form(""), order_id: str = Form(...), new_date: str = Form(...)):
    c = _who(request, c)
    o = db.q1("SELECT * FROM orders WHERE id=? AND customer_id=?", (order_id, c))
    if not o:  # 客戶只看得到自己的單；改成別人的單號會被拒絕 (spec 6.3)
        return back(_my_url(c), err="找不到這張訂單")
    with db.tx() as cx:
        cx.execute("INSERT INTO reschedules(order_id,old_date,new_date,status,reason,created_at) VALUES (?,?,?,?,?,?)",
                   (order_id, o["pickup_date"], new_date, "申請中", "客戶從表單申請", db.now_iso()))
    notify.notify(f"resched:{order_id}:{new_date}", "客戶改期", "需處理", f"{order_id} 客戶申請改到 {new_date}",
                  "核准前照原日期計算。", "/reschedules")
    return back(_my_url(c), msg="已送出改期申請，等何小姐確認", embed=_embed(request))


@app.post("/form")
async def form_submit(request: Request):
    form = await request.form()
    c = _who(request, form.get("c"))
    pids, qtys = form.getlist("pid"), form.getlist("qty")
    merged: dict[str, int] = {}
    for pid, q in zip(pids, qtys):
        if pid and str(q).isdigit() and int(q) > 0:
            merged[pid] = merged.get(pid, 0) + int(q)
    if not merged:
        return back(_my_url(c, "/form"), err="請至少加入一項商品", embed=_embed(request))
    if not form.get("pickup"):
        return back(_my_url(c, "/form"), err="請選取貨日", embed=_embed(request))
    did = workflow.create_form_draft(c, list(merged.items()), form.get("pickup"))
    pipeline.send_out(c, "text", "已收到您的訂單，何小姐確認後會通知您。可以在「我的訂單」查看。")
    return back(_my_url(c), msg=f"已送出，等何小姐確認（草稿 #{did}）", embed=_embed(request))


# ---------------- developer panel ----------------

@app.get("/dev", response_class=HTMLResponse)
def dev(request: Request):
    calls = db.q("SELECT id,provider,model,customer_id,draft_id,ok,error,duration_ms,cost_usd,created_at "
                 "FROM llm_calls ORDER BY id DESC LIMIT 40")
    settings = {k: db.get_setting(k) for k in config.DEFAULTS}
    bdir = config.VAR_DIR / "backups"
    backups = sorted((p.name for p in bdir.glob("*.db")), reverse=True) if bdir.exists() else []
    return render(request, "dev.html", calls=calls, settings=settings, whisper=stt.whisper_available(), backups=backups,
                  claude_bin=shutil.which(config.CLAUDE_BIN), data_dir=config.DATA_DIR, db_path=config.DB_PATH)


@app.get("/dev/llm/{cid}", response_class=HTMLResponse)
def dev_llm(request: Request, cid: int):
    call = db.q1("SELECT * FROM llm_calls WHERE id=?", (cid,))
    if not call:
        raise HTTPException(404)
    return render(request, "llm_call.html", call=call)


@app.post("/dev/settings")
async def dev_settings(request: Request):
    form = await request.form()
    for k in config.DEFAULTS:
        if k in form:
            v = str(form[k]).strip()
            if k == "app_today" and v:
                date.fromisoformat(v)
            db.set_setting(k, v)
    return back("/dev", msg="設定已儲存")


@app.post("/dev/reset")
def dev_reset():
    stats = seed.reset_all()
    return back("/dev", msg=f"已重設：{stats['products']} 品項、{stats['customers']} 客戶、{stats['orders']} 張歷史訂單")


@app.get("/dev/claude-check")
def dev_claude_check():
    try:
        out = subprocess.run([config.CLAUDE_BIN, "--version"], capture_output=True, text=True, timeout=20)
        return {"ok": out.returncode == 0, "output": (out.stdout or out.stderr).strip()}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "output": str(e)}


from . import web_ops  # noqa: E402  (routes for chapters 2, 4, 5, 7–20)

app.include_router(web_ops.router)
from . import tour  # noqa: E402  (驗收導覽)
from . import line as line_mod  # noqa: E402  (LINE 官方帳號)

app.include_router(tour.router)
app.include_router(line_mod.router)
