@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem A parent pwsh can pass incompatible PowerShell 7 modules through cmd.exe.
set "PSModulePath=%SystemRoot%\System32\WindowsPowerShell\v1.0\Modules"
pushd "%~dp0" || exit /b 1
echo Installing project-local runtimes and dependencies. No model weights will be downloaded.
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File ".\scripts\setup.ps1" %*
set "result=%ERRORLEVEL%"
popd
if not "%result%"=="0" if not defined CI if "%~1"=="" pause
exit /b %result%
