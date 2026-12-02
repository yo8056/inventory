"""睦和素食商行 本機開發版 — developer console for exploring the product design."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import uuid
from collections import defaultdict
from datetime import date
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


@app.on_event("startup")
def _startup() -> None:
    config.ensure_dirs()
    seed.ensure_seeded()


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    workflow.check_timeouts()
    ctx.update(
        request=request,
        today=db.fmt_date(db.today()),
        provider=db.get_setting("llm_provider"),
        model=db.get_setting("claude_model"),
        stt_provider=stt.active_provider(),
        open_notifications=notify.open_count(),
        open_drafts=db.q1("SELECT COUNT(*) AS n FROM drafts WHERE status IN ('待確認','已送確認','客戶已確認','客戶要修改')")["n"],
        fmt_date=db.fmt_date, fmt_ts=workflow.fmt_ts, LEVEL_LABEL=LEVEL_LABEL, short=extract.short_supplier,
        err=request.query_params.get("err"), msg=request.query_params.get("msg"),
        embed=request.query_params.get("embed") == "1",
    )
    return templates.TemplateResponse(request, name, ctx)


def back(url: str, err: str | None = None, msg: str | None = None, embed: bool = False) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if err:
        url += f"{sep}err={quote(err)}"
        sep = "&"
    if msg:
        url += f"{sep}msg={quote(msg)}"
        sep = "&"
    if embed:
        url += f"{sep}embed=1"
    return RedirectResponse(url, status_code=303)


def _embed(request: Request) -> bool:
    return request.query_params.get("embed") == "1"


# ---------------- home / studio ----------------

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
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
    return render(request, "sim.html", customers=_customers(), cust=cust, scenarios=SCENARIOS, days=days)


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
    for r in rows:
        ls = workflow.lines_of(r["id"], include_removed=False)
        r["n_lines"] = len(ls)
        r["n_fix"] = sum(1 for x in ls if x["level"] in (1, 2))
        r["n_ask"] = len(workflow.open_questions(ls))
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
        ln["opts"] = [cat.product(x) for x in ln["supplier_options"]]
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
    if workflow.needs_confirmation(lines) and d["status"] not in ("已核准", "已作廢"):
        preview = workflow.build_confirmation(d, lines)
    confs = db.q("SELECT * FROM confirmations WHERE draft_id=? ORDER BY id DESC", (did,))
    action = db.q1("SELECT * FROM action_cards WHERE id=?", (card,)) if card else None
    if action:
        action["changes"] = db.jload(action["changes"], [])
        action["effects"] = db.jload(action["effects"], [])
    products = sorted(cat.products, key=lambda p: (p["name"], p["id"]))
    return render(request, "draft.html", d=d, lines=lines, msgs=msgs, notes=db.jload(d["notes"], []),
                  blockers=workflow.blockers(d, lines), preview=preview, confs=confs, action=action,
                  products=products, busy=pipeline.is_busy(d["customer_id"]),
                  term_map=db.q("SELECT * FROM term_map WHERE customer_id=?", (d["customer_id"],)))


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
    return back(f"/drafts/{did}", msg="確認訊息已送出（看左邊的 LINE 模擬器）", embed=_embed(request))


@app.post("/drafts/{did}/approve")
def draft_approve(request: Request, did: int, merge: str = Form("")):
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
    return render(request, "order.html", o=o, lines=lines)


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
    terms = defaultdict(list)
    for t in db.q("SELECT * FROM term_map ORDER BY confirmed_at DESC"):
        terms[t["customer_id"]].append(t)
    return render(request, "customers.html", customers=_customers(), terms=terms)


@app.post("/terms/delete")
def term_delete(request: Request, customer_id: str = Form(...), written: str = Form(...)):
    with db.tx() as c:
        c.execute("DELETE FROM term_map WHERE customer_id=? AND written=?", (customer_id, written))
    return back("/customers", msg=f"已刪除寫法「{written}」", embed=_embed(request))


@app.get("/items", response_class=HTMLResponse)
def items(request: Request):
    groups: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for p in db.q("SELECT * FROM products ORDER BY id"):
        groups[p["storage"]][p["category"]].append(p)
    order = ["冷凍", "冷藏", "常溫", "當日鮮品"]
    return render(request, "items.html", groups=[(s, groups[s]) for s in order if s in groups])


# ---------------- customer form (LIFF stand-in) ----------------

@app.get("/form", response_class=HTMLResponse)
def form_page(request: Request, c: str = "K04"):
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
    return render(request, "form.html", customers=_customers(), cust=cust, data=data)


@app.post("/form")
async def form_submit(request: Request):
    form = await request.form()
    c = form.get("c")
    pids, qtys = form.getlist("pid"), form.getlist("qty")
    merged: dict[str, int] = {}
    for pid, q in zip(pids, qtys):
        if pid and str(q).isdigit() and int(q) > 0:
            merged[pid] = merged.get(pid, 0) + int(q)
    if not merged:
        return back(f"/form?c={c}", err="請至少加入一項商品", embed=_embed(request))
    did = workflow.create_form_draft(c, list(merged.items()), form.get("pickup") or None)
    return back(f"/form?c={c}", msg=f"已送出，等何小姐確認（草稿 #{did}）", embed=_embed(request))


# ---------------- developer panel ----------------

@app.get("/dev", response_class=HTMLResponse)
def dev(request: Request):
    calls = db.q("SELECT id,provider,model,customer_id,draft_id,ok,error,duration_ms,cost_usd,created_at "
                 "FROM llm_calls ORDER BY id DESC LIMIT 40")
    settings = {k: db.get_setting(k) for k in config.DEFAULTS}
    return render(request, "dev.html", calls=calls, settings=settings, whisper=stt.whisper_available(),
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
