@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
if not exist ".runtime\tools\pythonw.exe" goto prepare
if not exist ".runtime\installed.lock" goto prepare
fc.exe /b "requirements.txt" ".runtime\installed.lock" >nul 2>&1
if not errorlevel 1 goto run
:prepare
echo 首次使用或依赖更新时需要联网下载运行组件。准备完成后可以离线使用。
call ".\setup.cmd"
if errorlevel 1 goto error
:run
start "" ".runtime\tools\pythonw.exe" -E -s -B -X utf8 -m qingscan
if errorlevel 1 goto error
popd
exit /b 0
:error
echo 轻扫未启动。请检查上方提示。
pause
popd
exit /b 1
