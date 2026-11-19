@echo off
rem Build every Word file in doc\ into an app-import zip in output\
rem   doc\my1.doc      -> output\my1.zip
rem   doc\my2.docx     -> output\my2.zip
rem Intermediate files (images, work docx, pdf) stay in work\
setlocal
cd /d "%~dp0"

if not exist "doc" (
    echo [run] doc folder not found: %~dp0doc
    exit /b 1
)
if not exist "output" mkdir "output"
if not exist "work" mkdir "work"

set /a OK=0
set /a FAIL=0

rem single glob *.doc* : covers .doc and .docx (two globs would list .docx twice via short-name matching)
for /f "delims=" %%f in ('dir /b /a:-d "doc\*.doc*" 2^>nul') do call :build "%%f"

echo.
if %FAIL% gtr 0 (
    echo [run] done: %OK% ok, %FAIL% FAILED - see log above
    exit /b 1
)
echo [run] done: %OK% zip file(s) in output\
exit /b 0

:build
set "name=%~1"
rem skip Word lock files (~$xxx.docx)
if "%name:~0,2%"=="~$" exit /b
echo ================= %name% =================
python parse_sw.py --docx "doc\%name%" --out "work\%~n1" --zip "output\%~n1.zip"
if errorlevel 1 (
    echo [run] FAILED: %name%
    set /a FAIL+=1
) else (
    set /a OK+=1
)
exit /b
