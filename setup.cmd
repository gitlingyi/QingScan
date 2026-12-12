@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "PY=.runtime\tools\python.exe"
set "PYZIP=.runtime\python-3.14.3.zip"
set "PYHASH=EF63A18B486268CBFD1FA59E7B6094C42521B25F0184AF8B267E1718DD0CB3A5"
if exist ".runtime" if not exist ".runtime\QingScan.env" goto collision
if not exist ".runtime" mkdir ".runtime"
if not exist ".runtime" goto failed
> ".runtime\QingScan.env" echo QingScan
if exist "%PY%" goto packages
echo [1/3] 正在下载轻扫专用的 Python 3.14.3，不修改系统环境...
curl.exe -q --fail --location --proto "=https" --retry 2 --connect-timeout 20 --output "%PYZIP%" "https://api.nuget.org/v3-flatcontainer/python/3.14.3/python.3.14.3.nupkg" || goto failed
powershell.exe -NoProfile -NonInteractive -Command "$ErrorActionPreference='Stop'; $h=[Security.Cryptography.SHA256]::Create().ComputeHash([IO.File]::ReadAllBytes($env:PYZIP)); if ([BitConverter]::ToString($h).Replace('-','') -ne $env:PYHASH) { exit 1 }" || goto failed
tar.exe -xf "%PYZIP%" -C ".runtime" tools || goto failed
:packages
"%PY%" -I -B -c "from pathlib import Path;import sys;sys.exit(0 if sys.version_info[:3]==(3,14,3) and sys.maxsize>2**32 and Path(sys.prefix).resolve()==Path('.runtime/tools').resolve() else 1)" || goto failed
echo [2/3] 正在准备本地扫描、PDF 和文字识别组件...
"%PY%" -I -B -m pip --isolated --disable-pip-version-check install --no-cache-dir --only-binary=:all: --require-hashes --no-compile --no-warn-script-location --prefix "\\?\%CD%\.runtime\tools" --ignore-installed --quiet -r requirements.txt || goto failed
echo [3/3] 正在校验依赖和离线模型...
"%PY%" -I -B -m pip --isolated --disable-pip-version-check check || goto failed
"%PY%" -E -s -B -X utf8 -c "from qingscan.app import TrialWindow; from qingscan.recognition import load_ocr; import pymupdf, pillow_heif; load_ocr()" || goto failed
copy /b /y "requirements.txt" ".runtime\installed.lock" >nul || goto failed
echo 轻扫已就绪。
popd
exit /b 0

:collision
echo 已存在同名运行目录，为保护原文件，请在新的空目录解压轻扫。
goto done_error
:failed
echo 未能准备轻扫。请关闭轻扫，检查网络、磁盘空间和当前目录的写入权限后再试。
:done_error
popd
exit /b 1
