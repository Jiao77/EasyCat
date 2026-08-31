@echo off
setlocal
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%~dp0easycat.py" %*
) else (
  python "%~dp0easycat.py" %*
)
exit /b %errorlevel%
