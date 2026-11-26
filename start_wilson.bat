@echo off
rem -- Wilson: arranca en segundo plano, sin ventana --
rem Portatil ASUS: no necesita administrador (driver ATKACPI).
rem Placa ASUS de escritorio: wilson_service.pyw pide el permiso al arrancar (Q-Fan por WMI).
rem Se controla desde el icono junto al reloj; para apagarlo: clic derecho -> Salir de Wilson.
cd /d "%~dp0"
set URL=http://127.0.0.1:8100/wilson

rem Ya esta corriendo? Solo abre la pagina.
netstat -ano | findstr /R /C:"127.0.0.1:8100 .*LISTENING" >nul
if %errorlevel%==0 (
  start "" %URL%
  exit /b
)

if not exist venv\Scripts\pythonw.exe (
  echo Primera vez: instalando Wilson, tarda unos minutos...
  python -m venv venv || goto :error
  venv\Scripts\python.exe -m pip install -r requirements.txt || goto :error
)

start "" venv\Scripts\pythonw.exe wilson_service.pyw

rem Espera a que responda (max. 60 s) y abre la pagina
powershell -NoProfile -Command "for ($i=0; $i -lt 60; $i++) { try { Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8100/health -TimeoutSec 2 | Out-Null; exit 0 } catch { Start-Sleep 1 } }; exit 1"
if %errorlevel% neq 0 (
  echo Wilson no arranco. Revisa logs\wilson_console.log
  pause
  exit /b
)
start "" %URL%
exit /b

:error
echo Algo fallo instalando Wilson. Revisa el mensaje de arriba.
pause
