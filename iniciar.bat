@echo off
title Hubyo - Hub of agents for You
cd /d "%~dp0"

:: Verifica se o servidor ja esta rodando na porta 8787
netstat -ano | findstr ":8787" | findstr "LISTENING" >nul 2>&1
if %errorlevel% == 0 (
    echo Servidor ja esta rodando. Abrindo browser...
    start "" "http://localhost:8787"
    exit /b 0
)

echo Iniciando Hubyo...
echo.

:: Inicia o servidor em segundo plano
start "Hubyo Server" /min ".venv\Scripts\python.exe" run_dashboard.py

:: Aguarda o servidor subir (tenta ate 15 segundos)
set /a tentativas=0
:aguarda
timeout /t 1 /nobreak >nul
netstat -ano | findstr ":8787" | findstr "LISTENING" >nul 2>&1
if %errorlevel% == 0 goto pronto
set /a tentativas+=1
if %tentativas% lss 15 goto aguarda

echo Servidor demorou para responder. Abrindo browser mesmo assim...
goto abre

:pronto
echo Servidor pronto!

:abre
start "" "http://localhost:8787"
