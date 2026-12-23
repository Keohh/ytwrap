@echo off
rem Double-click to start ytwrap, or pass arguments along:
rem   start-windows.bat get https://... --audio mp3
setlocal
set "CHECK=import sys; sys.exit(sys.version_info[:2] < (3, 9))"

py -3 -c "%CHECK%" >nul 2>nul
if errorlevel 1 goto try_python
py -3 "%~dp0ytwrap.py" %*
goto finish

:try_python
python -c "%CHECK%" >nul 2>nul
if errorlevel 1 goto no_python
python "%~dp0ytwrap.py" %*
goto finish

:no_python
echo ytwrap needs Python 3.9 or newer.
echo Get it from https://www.python.org/downloads/ or run: winget install Python.Python.3.13
set "FAILED=1"
goto pause_if_clicked

:finish
if not errorlevel 1 exit /b 0
set "FAILED=1"

:pause_if_clicked
rem Keep the window open after an error when started by double-clicking
if "%~1"=="" pause
exit /b %FAILED%
