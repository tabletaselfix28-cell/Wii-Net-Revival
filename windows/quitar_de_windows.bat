@echo off
:: Quita el inicio automatico, detiene el servidor y cierra el puerto.
:: Ejecutar con clic derecho > "Ejecutar como administrador"
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Wii FlashCade.vbs" >nul 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | Where-Object { $_.CommandLine -like '*servidor.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1
netsh advfirewall firewall delete rule name="Wii FlashCade" >nul 2>&1
echo Listo: Wii FlashCade ya no arranca con Windows.
pause
