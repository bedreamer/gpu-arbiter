# 注册开机自启（Windows 任务计划程序）
#   powershell -ExecutionPolicy Bypass -File scripts\install-windows-task.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install-windows-task.ps1 -Python "C:\Python313\python.exe"
#   powershell -ExecutionPolicy Bypass -File scripts\install-windows-task.ps1 -Uninstall
#
# 为什么 Action 走 scripts\start-arbiter.ps1 而不是直接跑 python -m arbiter：
#   计划任务在登录会话里启动控制台程序会弹一个黑窗口，用户随手关掉服务就没了。
#   start-arbiter.ps1 用 Start-Process -WindowStyle Hidden 拉起，日志落盘到 logs\，
#   还带系统托盘图标（单击开控制台、右键退出），解释器与依赖也由它挑。
# 代价：任务进程启动后立即结束，所以下面的 -RestartCount 不会生效（崩溃不自动重启）。
#       需要看门狗另说。

param(
    [string]$Python = "",
    [string]$Root = (Split-Path -Parent $PSScriptRoot),
    [string]$TaskName = "GpuArbiter",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "提示：注册/删除计划任务需要管理员权限，当前会话不是管理员。" -ForegroundColor Yellow
    Write-Host "      普通用户请改用免管理员的启动文件夹方案：" -ForegroundColor Yellow
    Write-Host "        powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1" -ForegroundColor Yellow
    Write-Host ""
}

if ($Uninstall) {
    $exists = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $exists) { Write-Host "任务不存在：$TaskName"; exit 0 }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "已删除任务 $TaskName（服务若还在跑：scripts\start-arbiter.ps1 -Stop）"
    exit 0
}

if (-not $Python) {
    $Python = (Get-Command python -ErrorAction SilentlyContinue).Source
}
if (-not $Python) {
    throw "找不到 python，请用 -Python 指定解释器路径"
}
if (-not (Test-Path (Join-Path $Root "config.json"))) {
    throw "Root 下没有 config.json：$Root"
}
$launcher = Join-Path $Root "scripts\start-arbiter.ps1"
if (-not (Test-Path $launcher)) {
    throw "找不到启动脚本：$launcher"
}

$argLine = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`" -Python `"$Python`""

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $argLine -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn
$trigger.Delay = "PT30S"   # 等网卡/GPU 驱动就绪，避免开机瞬间探后端全失败
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 0)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings `
    -Description "GPU Arbiter 显存互斥控制中台" -Force | Out-Null

Write-Host "已注册任务 $TaskName"
Write-Host "  触发:    登录后 30 秒（用户 $env:USERDOMAIN\$env:USERNAME）"
Write-Host "  解释器:  $Python"
Write-Host "  工作目录: $Root"
Write-Host "  日志:    $Root\logs\arbiter.out.log / arbiter.err.log"
Write-Host ""
Write-Host "  立即启动: Start-ScheduledTask -TaskName $TaskName"
Write-Host "  查看状态: Get-ScheduledTaskInfo -TaskName $TaskName"
Write-Host "  停止服务: powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Stop"
Write-Host "  取消自启: powershell -ExecutionPolicy Bypass -File scripts\install-windows-task.ps1 -Uninstall"
