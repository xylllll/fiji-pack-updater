@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "%~dp0FijiPackUpdater.exe" (
    start "" "%~dp0FijiPackUpdater.exe"
) else (
    start "" pythonw.exe "%~dp0fiji_pack_updater.py"
)
