"""Runtime settings. Environment variables are read once at start; values that
the developer panel can change at runtime live in the `settings` table instead."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # moho-local/
REPO = ROOT.parent

DATA_DIR = Path(os.environ.get("DATA_DIR", REPO / "05. 庫存管理與自動預警" / "參考資料"))
VAR_DIR = Path(os.environ.get("VAR_DIR", ROOT / "var"))
DB_PATH = Path(os.environ.get("DB_PATH", VAR_DIR / "moho.db"))
AUDIO_DIR = VAR_DIR / "audio"
LLM_WORKDIR = VAR_DIR / "llm_workdir"  # empty folder so claude -p reads no project CLAUDE.md

# Defaults for runtime settings (developer panel can override; stored in DB).
DEFAULTS = {
    "app_today": os.environ.get("APP_TODAY", "2026-09-14"),
    "llm_provider": os.environ.get("LLM_PROVIDER", "claude_cli"),  # claude_cli | mock
    "claude_model": os.environ.get("CLAUDE_MODEL", "sonnet"),
    "llm_timeout_sec": os.environ.get("LLM_TIMEOUT_SEC", "120"),
    "intake_debounce_sec": os.environ.get("INTAKE_DEBOUNCE_SEC", "20"),
    "stt_provider": os.environ.get("STT_PROVIDER", "auto"),  # auto | whisper | manual
    "whisper_model": os.environ.get("WHISPER_MODEL", "small"),
    "confirm_wait_hours": os.environ.get("CONFIRM_WAIT_HOURS", "2"),
    "scheduler": os.environ.get("SCHEDULER", "on"),  # 07:50 晨報排程 on | off
}

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
DEMO_ACTIVE = False          # 示範模式：DB_PATH 暫時指向副本
MAIN_DB_PATH = DB_PATH
STORE_NAME = "睦和素食商行"


def ensure_dirs() -> None:
    for d in (VAR_DIR, AUDIO_DIR, LLM_WORKDIR):
        d.mkdir(parents=True, exist_ok=True)
