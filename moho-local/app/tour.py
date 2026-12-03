"""驗收導覽：在乾淨的示範資料上，自動操作網頁走完使用者驗收情境。"""
from __future__ import annotations

import sqlite3
import threading

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import config, db, seed
from .tour_data import REQ, SCENARIOS, coverage

router = APIRouter()
_lock = threading.Lock()

TOUR_SETTINGS = {
    "llm_provider": "mock",       # 規則版：結果固定、速度快；可在導覽頁改用 claude -p
    "stt_provider": "manual",     # 語音用模擬辨識文字，結果固定
    "intake_debounce_sec": "60",  # 由導覽按「立即整理」決定時機，播放快慢都得到一樣的結果
    "scheduler": "off",
}


def _base_db():
    """乾淨的 9/14 教學資料（每個伺服器行程建一次，之後直接複製）。"""
    base = config.VAR_DIR / "tour_base.db"
    if base.exists() and getattr(_base_db, "ready", False):
        return base
    saved_db, saved_audio = config.DB_PATH, config.AUDIO_DIR
    tmp_audio = config.VAR_DIR / "tour_base_audio"
    tmp_audio.mkdir(parents=True, exist_ok=True)
    base.unlink(missing_ok=True)
    try:
        config.DB_PATH, config.AUDIO_DIR = base, tmp_audio  # reset_all 會清空音檔資料夾，不能動到正式的
        seed.reset_all(keep_settings=False)
        for k, v in TOUR_SETTINGS.items():
            db.set_setting(k, v)
        db.set_setting("role", "店主")
    finally:
        config.DB_PATH, config.AUDIO_DIR = saved_db, saved_audio
    _base_db.ready = True
    return base


@router.get("/tour", response_class=HTMLResponse)
def tour_page(request: Request):
    from .main import render
    cov = coverage()
    return render(request, "tour.html", scenarios=SCENARIOS, reqs=list(REQ.values()), cov=cov,
                  covered=sum(1 for v in cov.values() if v), titles={s["id"]: s["title"] for s in SCENARIOS})


@router.get("/tour/data.json")
def tour_data():
    return JSONResponse({"scenarios": SCENARIOS, "reqs": REQ})


@router.post("/tour/prepare")
def tour_prepare(ai: str = Form("mock")):
    """把示範資料換成乾淨的 9/14，切到示範模式（正式資料不受影響）。"""
    with _lock:
        base = _base_db()
        if not config.DEMO_ACTIVE:
            config.MAIN_DB_PATH = config.DB_PATH
        target = config.VAR_DIR / "tour.db"
        for suffix in ("-wal", "-shm"):
            (config.VAR_DIR / f"tour.db{suffix}").unlink(missing_ok=True)
        src = sqlite3.connect(base)
        dst = sqlite3.connect(target)
        src.backup(dst)
        src.close()
        dst.close()
        config.DB_PATH = target
        config.DEMO_ACTIVE = True
        from .intake import pipeline
        for t in list(getattr(pipeline, "_timers", {}).values()):
            try:
                t.cancel()
            except Exception:  # noqa: BLE001
                pass
        getattr(pipeline, "_timers", {}).clear()
        if ai == "claude_cli":
            db.set_setting("llm_provider", "claude_cli")
    return JSONResponse({"ok": True})


@router.post("/tour/end")
def tour_end():
    if config.DEMO_ACTIVE:
        config.DB_PATH = config.MAIN_DB_PATH
        config.DEMO_ACTIVE = False
    return JSONResponse({"ok": True})
