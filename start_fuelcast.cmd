@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "MARITIME_PROJECT_ROOT=%~dp0"
set "MARITIME_DB_PATH=%~dp0data\fuelcast_poseidon.db"
set "FUELCAST_PYTHON=python"
if exist ".venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "import sys" >nul 2>&1
    if not errorlevel 1 (
        set "FUELCAST_PYTHON=%~dp0.venv\Scripts\python.exe"
    ) else (
        echo [WARN] .venv 가상환경의 기준 Python 경로를 찾을 수 없어 시스템 Python으로 대체합니다.
    )
)
"%FUELCAST_PYTHON%" -c "import sys" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] 실행 가능한 Python을 찾을 수 없습니다. Python 설치 또는 .venv 구성을 확인하세요.
    pause
    exit /b 1
)
"%FUELCAST_PYTHON%" import_fuelcast.py
if errorlevel 1 (
    echo Data update failed. Close the app and check the message above.
    pause
    exit /b 1
)
"%FUELCAST_PYTHON%" app.py
if errorlevel 1 pause
endlocal
