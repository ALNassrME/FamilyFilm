@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
title Family Film - فلم عائلي
rem Starts Family Film from the source code in its own window (pythonw -m familyfilter --desktop).
rem The ready-made program is the single file dist\FamilyFilm.exe (build_exe.bat).

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if exist "%VENV_PY%" goto have_venv

echo.
echo   Family Film: preparing the program for the first time, please wait...
echo   فلم عائلي: تجهيز البرنامج لأول مرة، انتظر قليلًا...
echo.
py -3 -m venv .venv >nul 2>&1
if exist "%VENV_PY%" goto have_venv
python -m venv .venv
if exist "%VENV_PY%" goto have_venv
goto no_python

:have_venv
"%VENV_PY%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1
if errorlevel 1 goto old_python
"%VENV_PY%" -c "import anthropic, webview" >nul 2>&1
if not errorlevel 1 goto run

echo   Installing the program's libraries (anthropic, pywebview)...
echo   جارٍ تثبيت مكتبات البرنامج ^(anthropic و pywebview^)...
"%VENV_PY%" -m pip install --disable-pip-version-check -r requirements.txt
if not errorlevel 1 goto run
echo.
echo   Warning: the libraries could not be installed - check the internet connection.
echo   تنبيه: تعذّر تثبيت مكتبات البرنامج، تحقّق من اتصال الإنترنت.
echo.

:run
rem The program opens in its own window; there is no browser mode.
rem ffmpeg, Claude Code and WebView2 are checked by the program itself (and downloaded when missing).
rem A movie dropped on this file whose path contains an ampersand is split by Windows before its
rem arguments reach this script: drop such movies on the program window or on FamilyFilm.exe.
"%VENV_PY%" -c "import webview" >nul 2>&1
if errorlevel 1 goto no_webview
start "" "%~dp0.venv\Scripts\pythonw.exe" -m familyfilter --desktop %*
exit /b

:no_webview
echo.
echo   The program window cannot open: the display component (pywebview) is missing.
echo   Check the internet connection, then run run.bat again: it installs the component by itself.
echo   تعذّر فتح نافذة البرنامج: مكوّن العرض (pywebview) غير متوفر.
echo   تحقّق من اتصال الإنترنت ثم شغّل run.bat مرة أخرى، فهو يثبّت هذا المكوّن بنفسه.
echo.
pause
exit /b 1

:old_python
echo.
echo   Python is too old: the program needs Python 3.12 or newer.
echo   إصدار Python قديم: يحتاج البرنامج Python 3.12 أو أحدث.
echo   https://www.python.org/downloads/  (then delete the .venv folder and run run.bat again)
echo.
pause
exit /b 1

:no_python
echo.
echo   Python was not found. Install Python 3.12 or newer from https://www.python.org/downloads/
echo   and tick "Add python.exe to PATH", then run run.bat again.
echo   لم يتم العثور على Python. ثبّت Python 3.12 أو أحدث وفعّل خيار "Add python.exe to PATH" ثم شغّل run.bat مرة أخرى.
echo.
pause
exit /b 1
