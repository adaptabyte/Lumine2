@echo off
setlocal
rem Lumine2 Console: start, pause and watch the agent from a phone or any browser.
rem It runs as administrator, like the client: games such as Genshin Impact only
rem accept input from an elevated process. On first use it installs the client
rem and allows TCP 8790 from your local network and Tailscale (100.64.0.0/10).
rem   console.cmd                      start the console
rem   console.cmd --server URL         also remember the model server URL

net session >nul 2>&1
if errorlevel 1 (
  echo Asking for administrator rights...
  if "%~1"=="" (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  ) else (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
  )
  exit /b
)

cd /d "%~dp0"
title Lumine2 Console
if not exist ".venv\Scripts\python.exe" (
  echo Installing the client first...
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
  if errorlevel 1 goto fail
)

netsh advfirewall firewall show rule name="Lumine2 Console" >nul 2>&1
if errorlevel 1 (
  echo Allowing the console through Windows Firewall for your network and Tailscale...
  netsh advfirewall firewall add rule name="Lumine2 Console" dir=in action=allow protocol=TCP localport=8790 remoteip=LocalSubnet,100.64.0.0/10 profile=any >nul
)

".venv\Scripts\python.exe" -m lumine2_client.console %*
if errorlevel 1 goto fail
exit /b 0

:fail
echo.
echo Lumine2 Console stopped with an error; see the message above.
pause
exit /b 1
