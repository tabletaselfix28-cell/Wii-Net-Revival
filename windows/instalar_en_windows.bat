@echo off
:: =====================================================================
::  Wii FlashCade - deja el servidor listo en tu PC con Windows
::   - instala Pillow (miniaturas ligeras)
::   - abre el puerto 8080 en el Firewall de Windows (red privada)
::   - hace que el servidor arranque solo y oculto al prender la PC
::  Ejecutar con clic derecho > "Ejecutar como administrador"
:: =====================================================================
setlocal
cd /d "%~dp0.."
set "CARPETA=%cd%"

net session >nul 2>&1
if errorlevel 1 (
  echo Ejecuta este archivo con clic derecho ^> "Ejecutar como administrador".
  pause & exit /b 1
)

where python >nul 2>&1
if errorlevel 1 (
  echo No encontre Python. Instalalo desde python.org y marca "Add Python to PATH".
  pause & exit /b 1
)

echo == Instalando Pillow ==
python -m pip install -q pillow

echo == Abriendo el puerto 8080 en el Firewall ==
netsh advfirewall firewall delete rule name="Wii FlashCade" >nul 2>&1
netsh advfirewall firewall add rule name="Wii FlashCade" dir=in action=allow protocol=TCP localport=8080 profile=private,domain >nul

echo == Configurando inicio automatico ==
set "INICIO=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
> "%INICIO%\Wii FlashCade.vbs" (
  echo Set s = CreateObject^("WScript.Shell"^)
  echo s.CurrentDirectory = "%CARPETA%"
  echo s.Run "pythonw ""%CARPETA%\servidor.py""", 0, False
)

echo == Arrancando el servidor ahora ==
start "" wscript "%INICIO%\Wii FlashCade.vbs"
timeout /t 3 >nul

set "IP=TU-IP"
for /f %%i in ('python -c "import socket;s=socket.socket(2,2);s.connect(('10.255.255.255',1));print(s.getsockname()[0])"') do set "IP=%%i"
echo.
echo ==========================================================
echo   LISTO. El servidor ya corre oculto y arrancara solo
echo   cada vez que prendas la PC.
echo.
echo   En la Wii abre:   http://%IP%:8080
echo.
echo   Para quitar el inicio automatico ejecuta:
echo   windows\quitar_de_windows.bat
echo ==========================================================
pause
