#!/usr/bin/env bash
# MaritimeOps / FuelCast launcher for Linux and macOS
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

export MARITIME_PROJECT_ROOT="${MARITIME_PROJECT_ROOT:-$SCRIPT_DIR}"
export MARITIME_DB_PATH="${MARITIME_DB_PATH:-$SCRIPT_DIR/data/fuelcast_poseidon.db}"

FUELCAST_PYTHON=""
if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    if "$SCRIPT_DIR/.venv/bin/python" -c "import sys" >/dev/null 2>&1; then
        FUELCAST_PYTHON="$SCRIPT_DIR/.venv/bin/python"
    else
        echo "[WARN] .venv 가상환경의 기준 Python 경로가 유효하지 않아 시스템 Python으로 대체합니다." >&2
    fi
fi

if [ -z "$FUELCAST_PYTHON" ]; then
    if command -v python3 >/dev/null 2>&1; then
        FUELCAST_PYTHON="python3"
    elif command -v python >/dev/null 2>&1; then
        FUELCAST_PYTHON="python"
    else
        echo "[ERROR] 실행 가능한 Python(python3)을 찾을 수 없습니다. Python 3.11~3.14 설치 또는 .venv 구성을 확인하세요." >&2
        exit 1
    fi
fi

"$FUELCAST_PYTHON" "$SCRIPT_DIR/import_fuelcast.py"
if [ $? -ne 0 ]; then
    echo "[ERROR] 운항 데이터(FuelCast DB) 초기화에 실패했습니다. 실행 중인 앱을 종료하고 위 오류 메시지를 확인하세요." >&2
    exit 1
fi

exec "$FUELCAST_PYTHON" "$SCRIPT_DIR/app.py"
