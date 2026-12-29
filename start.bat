@echo off
rem ===========================================================================
rem  GPU Arbiter 快捷启动（Windows 双击即用）
rem
rem    start.bat                 双击启动：后台运行 + 系统托盘图标，无控制台窗口
rem                              日志落 logs\arbiter.out.log / arbiter.err.log
rem    start.bat --console       前台运行 + 托盘（窗口里实时看日志，Ctrl+C 或关窗口即停）
rem    start.bat --check         只校验配置与依赖，不启动
rem    start.bat --config a.json 指定配置文件（默认同目录 config.json；前台运行）
rem    start.bat --log-level debug
rem    start.bat -bg             同无参数（兼容旧写法），转调 scripts\start-arbiter.ps1
rem    start.bat -bg -Status     查看后台运行状态
rem    start.bat -bg -Stop       停止后台进程
rem
rem  为什么默认后台：双击 .bat 必然会闪一下 cmd 窗口，前台运行则黑框一直挂着。
rem  默认改走 scripts\autostart.vbs（wscript 无窗口）-> start-arbiter.ps1 ->
rem  Start-Process -WindowStyle Hidden，本脚本立刻退出，只剩托盘图标。
rem  要看日志 / 排查就加 --console；完全不想看到窗口闪一下，可直接双击 scripts\autostart.vbs。
rem
rem  解释器挑选顺序：环境变量 ARBITER_PY -> .venv -> C:\python313 -> C:\python312
rem                  -> py -3 -> PATH 里的 python，且必须能 import fastapi/uvicorn/httpx
rem  首次使用若提示缺依赖：在本目录执行  pip install -e .
rem  被脚本/CI 调用时先 set ARBITER_NO_PAUSE=1，避免结尾的 pause 挂住管道
rem
rem  注意：本文件保存为 GBK 编码，与 chcp 936 对应；改成 UTF-8 请同步改 chcp 65001，
rem        否则 cmd 逐行解析中文会错位，脚本会报一堆"不是内部或外部命令"。
rem ===========================================================================
setlocal
chcp 936 >nul 2>&1
cd /d "%~dp0"
title GPU Arbiter

rem ---------- 无参数（双击）：无窗口后台启动，不留黑框 ----------
if "%~1"=="" goto hidden_start

rem ---------- 后台模式：交给现成的 PowerShell 脚本 ----------
if /i "%~1"=="-bg" goto background

rem ---------- 只校验配置 ----------
set "CHECK_ONLY="
for %%A in (%*) do if /i "%%~A"=="--check" set "CHECK_ONLY=1"

rem ---------- 已在运行就不再重复拉起（多开会抢同一批端口）----------
if not defined CHECK_ONLY (
    netstat -ano | findstr /C:":18099" | findstr /I "LISTENING" >nul 2>&1
    if not errorlevel 1 (
        echo [i] 18099 已在监听，GPU Arbiter 看起来已经在运行。
        echo     控制台   http://127.0.0.1:18099
        echo     要重启    先执行  start.bat -bg -Stop  再启动
        echo.
        if not defined ARBITER_NO_PAUSE pause
        exit /b 0
    )
)

rem ---------- 挑一个装好依赖的解释器 ----------
set "PY="
set "PYARGS="

if defined ARBITER_PY (
    if exist "%ARBITER_PY%" (
        "%ARBITER_PY%" -c "import fastapi, uvicorn, httpx" >nul 2>&1
        if not errorlevel 1 set "PY=%ARBITER_PY%"
    )
)

for %%C in ("%CD%\.venv\Scripts\python.exe" "C:\python313\python.exe" "C:\python312\python.exe") do (
    if not defined PY if exist "%%~C" (
        "%%~C" -c "import fastapi, uvicorn, httpx" >nul 2>&1
        if not errorlevel 1 set "PY=%%~C"
    )
)

if not defined PY (
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 -c "import fastapi, uvicorn, httpx" >nul 2>&1
        if not errorlevel 1 (
            set "PY=py"
            set "PYARGS=-3"
        )
    )
)

if not defined PY (
    where python >nul 2>&1
    if not errorlevel 1 (
        python -c "import fastapi, uvicorn, httpx" >nul 2>&1
        if not errorlevel 1 set "PY=python"
    )
)

if not defined PY (
    echo [X] 没找到装好 fastapi / uvicorn / httpx 的 Python。
    echo     在本目录执行一次：  pip install -e .
    echo     或指定解释器：      set ARBITER_PY=C:\path\python.exe
    echo.
    if not defined ARBITER_NO_PAUSE pause
    exit /b 1
)

rem ---------- 启动 ----------
echo [i] 目录    %CD%
echo [i] 配置    %CD%\config.json
echo [i] 解释器  %PY% %PYARGS%
echo.
echo     控制台 http://127.0.0.1:18099   （前台运行，Ctrl+C 或关窗口即停）
echo.

rem ---------- 前台模式默认带系统托盘；ARBITER_NO_TRAY=1 可关闭 ----------
rem  只有 --check 不追加（它压根不启动服务）；显式传 --tray 时重复无害（store_true）。
rem  --console 是本脚本的关键字（不是 arbiter 的参数）：%ARB_ARGS:~9% 把它从开头剥掉。
set "ARB_ARGS=%*"
if /i "%~1"=="--console" set "ARB_ARGS=%ARB_ARGS:~9%"
if not defined CHECK_ONLY if not defined ARBITER_NO_TRAY set "ARB_ARGS=%ARB_ARGS% --tray"

"%PY%" %PYARGS% -u -m arbiter %ARB_ARGS%
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
    echo [X] 进程退出码 %RC%，请对照上方日志排查。
    if not defined ARBITER_NO_PAUSE pause
)
exit /b %RC%

:background
echo [i] 后台模式：调用 scripts\start-arbiter.ps1 %2 %3 %4 %5
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start-arbiter.ps1" %2 %3 %4 %5
if not defined ARBITER_NO_PAUSE pause
exit /b

:hidden_start
rem 无窗口启动：wscript 是 GUI 程序，不会创建控制台；它用 Run(cmd, 0) 隐藏拉起 ps1，
rem ps1 再 Start-Process -WindowStyle Hidden 拉起 python，本脚本随即退出。
rem 服务是否已在跑由 ps1 的 Get-ArbiterProcs 判断，不会重复拉起。
if not exist "%~dp0scripts\autostart.vbs" (
    echo [X] 找不到 scripts\autostart.vbs，无法无窗口启动；可改用 start.bat --console 前台运行。
    if not defined ARBITER_NO_PAUSE pause
    exit /b 1
)
wscript.exe //nologo "%~dp0scripts\autostart.vbs"
exit /b 0
