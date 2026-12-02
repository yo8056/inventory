#!/usr/bin/env bash
# 啟動本機開發版：建立虛擬環境、安裝套件、啟動服務（http://127.0.0.1:8765）
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8765}" --reload --reload-dir app
