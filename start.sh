#!/usr/bin/env sh
# 像素辦公室：開啟迷你視窗（macOS / Linux）。參數會轉給 app/float_office.py
cd "$(dirname "$0")" || exit 1
PY=python3
command -v python3 >/dev/null 2>&1 || PY=python
exec "$PY" app/float_office.py "$@"
