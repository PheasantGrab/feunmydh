@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (start "" ".venv\Scripts\pythonw.exe" server\app.py) else (start "" pythonw server\app.py)

