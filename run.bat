@echo off
REM Local debugging entry point on Windows. The scheduled run lives in
REM GitHub Actions (.github/workflows/daily.yml).
cd /d "%~dp0"
python run.py %*
