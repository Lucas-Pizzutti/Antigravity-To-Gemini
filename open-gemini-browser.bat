@echo off
setlocal
set "PLUGIN_DIR=%~dp0"
set "DATA_DIR=%USERPROFILE%\.gemini\antigravity\plugin_data\gemini-video"

if exist "%PLUGIN_DIR%.venv\Scripts\python.exe" (
  "%PLUGIN_DIR%.venv\Scripts\python.exe" -B -c "import sys; from pathlib import Path; sys.path.insert(0, r'%PLUGIN_DIR%'); import cdp_browser; info = cdp_browser.launch_browser(Path(r'%DATA_DIR%'), browser='auto'); print(info['message'])"
) else (
  uv run --directory "%PLUGIN_DIR%" python -B -c "import sys; from pathlib import Path; sys.path.insert(0, r'%PLUGIN_DIR%'); import cdp_browser; info = cdp_browser.launch_browser(Path(r'%DATA_DIR%'), browser='auto'); print(info['message'])"
)

if errorlevel 1 pause
