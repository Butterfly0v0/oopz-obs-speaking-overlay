@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

if not exist "config.json" (
  if exist "config.example.json" (
    copy "config.example.json" "config.json" >nul
  )
)

set "OVERLAY_PORT=5173"
if exist "config.json" (
  powershell -NoProfile -Command "try { $json = Get-Content -Raw -Encoding UTF8 'config.json' | ConvertFrom-Json; if ($json.server.port) { Set-Content -Path $env:TEMP\oopz-overlay-port.txt -Value ([int]$json.server.port) -Encoding ascii } } catch {}" >nul
  if exist "%TEMP%\oopz-overlay-port.txt" set /p OVERLAY_PORT=<"%TEMP%\oopz-overlay-port.txt"
)

echo.
echo ================================================
set "MESSAGE=  OOPZ Overlay 可视化配置编辑器"
call :say
echo ================================================
echo.
set "MESSAGE=请确保叠加层服务已启动（运行 start-overlay.bat）。"
call :say
set "MESSAGE=即将在浏览器中打开配置编辑器："
call :say
echo   http://127.0.0.1:%OVERLAY_PORT%/config
echo.

start "" "http://127.0.0.1:%OVERLAY_PORT%/config"
exit /b 0

:say
setlocal EnableDelayedExpansion
<nul set /p "=!MESSAGE!"
echo(
endlocal
exit /b 0
