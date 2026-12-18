@echo off
netsh advfirewall firewall add rule name="PC Remote 8765" dir=in action=allow protocol=TCP localport=8765
if %errorlevel%==0 (
  echo OK - firewall rule added. You can now access from your phone.
) else (
  echo FAILED - please RIGHT-CLICK this file and choose "Run as administrator".
)
pause
