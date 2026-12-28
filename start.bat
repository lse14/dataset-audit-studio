@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem A parent pwsh can pass incompatible PowerShell 7 modules through cmd.exe.
set "PSModulePath=%SystemRoot%\System32\WindowsPowerShell\v1.0\Modules"
pushd "%~dp0" || exit /b 1
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File ".\scripts\launch_webui.ps1" %*
set "result=%ERRORLEVEL%"
popd
if not "%result%"=="0" if not defined CI if "%~1"=="" pause
exit /b %result%
