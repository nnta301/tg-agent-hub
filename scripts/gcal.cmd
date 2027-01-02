@echo off
setlocal
set "REPO_ROOT=%~dp0.."
set "PY_VENV=%REPO_ROOT%\.venv\Scripts\python.exe"
if exist "%PY_VENV%" (
    "%PY_VENV%" "%~dp0gcal.py" %*
) else (
    python "%~dp0gcal.py" %*
)
exit /b %ERRORLEVEL%
