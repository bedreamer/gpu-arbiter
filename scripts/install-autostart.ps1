# 安装开机自启（当前用户，不需要管理员）
#   powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1 -Uninstall
#
# 做法：在「启动」文件夹放一个指向 scripts\autostart.vbs 的快捷方式。
# 登录后由 wscript 无窗口调用 start-arbiter.ps1，服务在后台跑（带托盘图标），
# 日志落盘到 logs\arbiter.out.log / arbiter.err.log。
#
# 为什么不用任务计划程序：Register-ScheduledTask 注册到根路径需要管理员权限，
# 普通用户会拿到 0x80070005 拒绝访问。想用计划任务版（可查状态、可设重试）：
#   以管理员身份运行 scripts\install-windows-task.ps1
#
# 卸载：本脚本 -Uninstall，或删除「启动」文件夹里的 GpuArbiter.lnk
# 注意：卸载自启不会停掉已在跑的服务，停服务用 scripts\start-arbiter.ps1 -Stop

param(
    [string]$Root = (Split-Path -Parent $PSScriptRoot),
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$startup = [Environment]::GetFolderPath("Startup")
$lnkPath = Join-Path $startup "GpuArbiter.lnk"
$vbs = Join-Path $Root "scripts\autostart.vbs"

if ($Uninstall) {
    if (Test-Path $lnkPath) {
        Remove-Item $lnkPath -Force
        Write-Host "已移除启动项：$lnkPath"
    } else {
        Write-Host "启动项不存在：$lnkPath"
    }
    exit 0
}

if (-not (Test-Path $vbs)) {
    throw "找不到启动器：$vbs"
}
if (-not (Test-Path (Join-Path $Root "config.json"))) {
    throw "Root 下没有 config.json：$Root"
}

$wscript = Join-Path $env:SystemRoot "System32\wscript.exe"
$sh = New-Object -ComObject WScript.Shell
$lnk = $sh.CreateShortcut($lnkPath)
$lnk.TargetPath = $wscript
$lnk.Arguments = "`"$vbs`""
$lnk.WorkingDirectory = $Root
$lnk.WindowStyle = 7
$lnk.Description = "GPU Arbiter 显存互斥控制中台（登录后自动启动）"
$lnk.Save()

Write-Host "已安装开机自启"
Write-Host "  启动项:   $lnkPath"
Write-Host "  指向:     $wscript `"$vbs`""
Write-Host "  工作目录: $Root"
Write-Host "  日志:     $Root\logs\arbiter.out.log / arbiter.err.log"
Write-Host ""
Write-Host "  立刻验证: wscript.exe `"$vbs`"   （等价于下次登录时发生的事）"
Write-Host "  查看状态: powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Status"
Write-Host "  停止服务: powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Stop"
Write-Host "  取消自启: powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1 -Uninstall"
