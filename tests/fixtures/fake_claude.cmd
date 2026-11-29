@echo off
setlocal
rem Fake Claude Code CLI for tests: runs fake_claude.py with the project venv Python (falls back to python).
set "FF_PY=%~dp0..\..\.venv\Scripts\python.exe"
if not exist "%FF_PY%" set "FF_PY=python"
"%FF_PY%" "%~dp0fake_claude.py" %*
exit /b %ERRORLEVEL%
