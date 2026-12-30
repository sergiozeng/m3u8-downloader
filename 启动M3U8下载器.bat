@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set "PYCMD="

rem 1. 优先使用程序同目录的虚拟环境
if exist "%~dp0.venv\Scripts\python.exe" set "PYCMD=%~dp0.venv\Scripts\python.exe"
if exist "%~dp0venv\Scripts\python.exe" if not defined PYCMD set "PYCMD=%~dp0venv\Scripts\python.exe"

rem 2. 其次使用 Windows Python 启动器
where py >nul 2>nul
if not errorlevel 1 if not defined PYCMD set "PYCMD=py -3"

rem 3. 最后回退到 PATH 中的 python
if not defined PYCMD set "PYCMD=python"

%PYCMD% "%~dp0m3u8_gui.py"
if errorlevel 1 (
    echo.
    echo [错误] 启动失败。请确认已安装 Python 3 及依赖：
    echo     python -m pip install -r requirements.txt
    pause
)
