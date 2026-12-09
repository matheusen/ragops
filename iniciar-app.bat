@echo off
setlocal
cd /d "%~dp0"
title RAG Ops - Preparar e iniciar
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\bootstrap-windows.ps1" %*
if errorlevel 1 (
    echo.
    echo Nao foi possivel iniciar o app. Confira a mensagem acima.
    pause
    exit /b 1
)
endlocal
