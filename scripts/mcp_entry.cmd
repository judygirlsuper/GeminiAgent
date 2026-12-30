@echo off
setlocal
for %%I in ("%~dp0..") do set "ROOT_DIR=%%~fI"
if not defined PYTHONPATH goto :set_pp_fresh
set "PYTHONPATH=%ROOT_DIR%;%PYTHONPATH%"
goto :after_pp
:set_pp_fresh
set "PYTHONPATH=%ROOT_DIR%"
:after_pp
set "PYTHONSAFEPATH=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PY_VER_KEY_CMD=import sys; v=sys.version_info; ok=(v[0]==3 and v[1] in range(9,999)) or v[0] in range(4,99); print(f'{v[0]:02d}{v[1]:03d}{v[2]:03d}') if ok else None; raise SystemExit(0 if ok else 1)"
set "FOUND_PY="
set "FOUND_PY_ARGS="
set "BEST_VER=00000000"

if not defined GEMINI_AGENT_PYTHON goto :probe_default
set "FOUND_PY=%GEMINI_AGENT_PYTHON%"
goto :run_found

:probe_default
pushd "%ROOT_DIR%" >nul 2>nul

call :try_py python
if defined FOUND_PY goto :popd_and_run

call :try_py py -3
if defined FOUND_PY goto :popd_and_run

for /f "delims=" %%D in ('dir /b /ad "%LOCALAPPDATA%\Programs\Python\Python3*" 2^>nul') do call :score_py "%LOCALAPPDATA%\Programs\Python\%%D\python.exe"
for /f "delims=" %%D in ('dir /b /ad "%ProgramFiles%\Python3*" 2^>nul') do call :score_py "%ProgramFiles%\%%D\python.exe"
for /f "delims=" %%D in ('dir /b /ad "%ProgramFiles%\Python\Python3*" 2^>nul') do call :score_py "%ProgramFiles%\Python\%%D\python.exe"
for /f "delims=" %%D in ('dir /b /ad "%APPDATA%\uv\python\cpython-3.*-windows-*" 2^>nul') do call :score_py "%APPDATA%\uv\python\%%D\python.exe"
if defined FOUND_PY goto :popd_and_run

popd >nul 2>nul
echo gemini-agent: Python 3.9+ not found on Windows (set GEMINI_AGENT_PYTHON to python.exe) 1>&2
exit /b 1

:try_py
if defined FOUND_PY exit /b 0
set "CAND_EXE=%~1"
set "CAND_ARG=%~2"
"%CAND_EXE%" %CAND_ARG% -c "%PY_VER_KEY_CMD%" >nul 2>nul
if errorlevel 1 exit /b 0
set "FOUND_PY=%CAND_EXE%"
set "FOUND_PY_ARGS=%CAND_ARG%"
exit /b 0

:score_py
set "CAND_EXE=%~1"
if not exist "%CAND_EXE%" exit /b 0
set "CAND_VER="
for /f "tokens=1 delims=" %%V in ('call "%CAND_EXE%" -c "%PY_VER_KEY_CMD%" 2^>nul') do set "CAND_VER=%%V"
if not defined CAND_VER exit /b 0
if not "%CAND_VER%" GTR "%BEST_VER%" exit /b 0
set "BEST_VER=%CAND_VER%"
set "FOUND_PY=%CAND_EXE%"
set "FOUND_PY_ARGS="
exit /b 0

:popd_and_run
popd >nul 2>nul
:run_found
pushd "%ROOT_DIR%" >nul 2>nul
"%FOUND_PY%" %FOUND_PY_ARGS% -m gemini_agent.mcp_server %*
set "EXIT_RC=%ERRORLEVEL%"
popd >nul 2>nul
exit /b %EXIT_RC%
