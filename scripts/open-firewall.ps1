# 放行 GPU Arbiter 的六个类别代理口 + 控制口（需要管理员权限）
#   powershell -ExecutionPolicy Bypass -File scripts\open-firewall.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\open-firewall.ps1 -Profile Private
# 撤销：scripts\open-firewall.ps1 -Remove

param(
    [int[]]$Ports = @(18080, 18088, 18081, 18082, 18083, 18084, 18099),
    [string[]]$Profile = @("Private", "Domain"),
    [switch]$Remove
)

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent())
    .IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    throw "需要以管理员身份运行：右键 PowerShell -> 以管理员身份运行，再执行本脚本"
}

foreach ($port in $Ports) {
    $name = "GpuArbiter TCP $port"
    $exists = Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue
    if ($Remove) {
        if ($exists) {
            Remove-NetFirewallRule -DisplayName $name
            Write-Host "已删除: $name"
        } else {
            Write-Host "不存在: $name"
        }
        continue
    }
    if ($exists) {
        Write-Host "已存在: $name"
        continue
    }
    New-NetFirewallRule -DisplayName $name -Direction Inbound -Action Allow `
        -Protocol TCP -LocalPort $port -Profile $Profile `
        -Description "GPU Arbiter 显存互斥网关" | Out-Null
    Write-Host "已添加: $name (profile: $($Profile -join ','))"
}

Write-Host ""
Write-Host "当前监听情况："
Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -in $Ports } |
    Select-Object LocalAddress, LocalPort, OwningProcess | Format-Table -AutoSize
