@echo off
chcp 65001 >nul
cd /d "%~dp0"

set MODE=onedir
if /i "%~1"=="onefile" set MODE=onefile

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\build_exe.ps1" -Mode %MODE%
if %errorlevel% neq 0 (
    echo.
    echo === 打包失败，请查看上方报错信息 ===
    pause
    exit /b 1
)

echo.
pause
