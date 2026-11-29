@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
rem Builds dist\FamilyFilm.exe - one file (needs .venv with pyinstaller and pywebview).
".venv\Scripts\python.exe" tools\build_exe.py
pause
