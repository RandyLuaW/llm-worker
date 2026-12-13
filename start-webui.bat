@echo off
setlocal
chcp 65001 >nul 2>&1
set "SCRIPT_DIR=%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "ENTRY_SCRIPT="
if exist "%SCRIPT_DIR%llm_worker.py" set "ENTRY_SCRIPT=%SCRIPT_DIR%llm_worker.py"
if not defined ENTRY_SCRIPT if exist "%SCRIPT_DIR%scripts\llm_worker.py" set "ENTRY_SCRIPT=%SCRIPT_DIR%scripts\llm_worker.py"
if not defined ENTRY_SCRIPT (
  echo [ERROR] 找不到 llm_worker.py（已检查 "%SCRIPT_DIR%llm_worker.py" 与 "%SCRIPT_DIR%scripts\llm_worker.py"）。
  pause
  exit /b 1
)
set "PY_CMD="
where python >nul 2>&1 && set "PY_CMD=python"
if not defined PY_CMD where py >nul 2>&1 && set "PY_CMD=py -3"
if not defined PY_CMD if exist "%LocalAppData%\Programs\Python\Python313\python.exe" set "PY_CMD=%LocalAppData%\Programs\Python\Python313\python.exe"
if not defined PY_CMD if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PY_CMD=%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PY_CMD if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set "PY_CMD=%LocalAppData%\Programs\Python\Python311\python.exe"
if not defined PY_CMD if exist "%LocalAppData%\Programs\Python\Python310\python.exe" set "PY_CMD=%LocalAppData%\Programs\Python\Python310\python.exe"
if not defined PY_CMD (
  echo [ERROR] 未找到可用的 Python 解释器，请先安装 Python 3.10+ 或将其加入 PATH。
  pause
  exit /b 1
)
%PY_CMD% -X utf8 "%ENTRY_SCRIPT%" ui %*
set "EC=%ERRORLEVEL%"
if not "%EC%"=="0" (
  echo.
  echo [llm-worker] Web UI 已退出（退出码: %EC%）
  pause
)
exit /b %EC%
