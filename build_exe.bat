@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在打包图形界面...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name FijiPackUpdater ^
  --icon assets\fijipack.ico ^
  --add-data "assets;assets" ^
  --workpath build\gui --distpath dist ^
  fiji_pack_updater.py
if errorlevel 1 goto :error

echo 正在打包命令行版本...
python -m PyInstaller --noconfirm --clean --onefile --console ^
  --name fiji-pack-updater-cli ^
  --icon assets\fijipack.ico ^
  --add-data "assets;assets" ^
  --workpath build\cli --distpath dist ^
  fiji_pack_updater.py
if errorlevel 1 goto :error

copy /y "dist\FijiPackUpdater.exe" "FijiPackUpdater.exe" >nul
echo.
echo 打包完成：
echo   %~dp0FijiPackUpdater.exe
echo   %~dp0dist\fiji-pack-updater-cli.exe
exit /b 0

:error
echo 打包失败，请检查上面的错误信息。
exit /b 1
