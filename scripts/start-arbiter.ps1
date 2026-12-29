# 启动 / 停止 / 查看 GPU Arbiter（Windows，脱离当前控制台后台运行）
#
#   powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1            # 启动
#   powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Status    # 看状态
#   powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Stop      # 停止
#   powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Python "C:\python313\python.exe"
#
# 为什么要挑解释器：Windows 防火墙按【程序路径】放行入站。
# venv 里的 python.exe 是独立副本，不在已有的 "Python" 允许规则里，
# 从其它机器访问会被静默丢弃。C:\python313\python.exe 这类系统解释器通常已在白名单中。

param(
    [string]$Root = (Split-Path -Parent $PSScriptRoot),
    [string]$Python = "",
    [switch]$Stop,
    [switch]$Status,
    [switch]$NoTray
)

$ErrorActionPreference = "Stop"
# 六个类别口（llm/image/video/audio/music/tela）+ 控制口：漏写一个会让 -Status 看起来「端口没监听」
$ports = 18080, 18088, 18081, 18082, 18083, 18084, 18099
$logDir = Join-Path $Root "logs"
$log = Join-Path $logDir "arbiter.out.log"
$err = Join-Path $logDir "arbiter.err.log"

function Get-ArbiterProcs {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'arbiter' }
}

function Test-Deps([string]$exe) {
    if (-not (Test-Path $exe)) { return $false }
    & $exe -c "import fastapi,uvicorn,httpx" 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
}

if ($Stop) {
    $procs = Get-ArbiterProcs
    if (-not $procs) { Write-Host "没有运行中的 arbiter"; exit 0 }
    foreach ($p in $procs) {
        Write-Host "停止 PID $($p.ProcessId)"
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 1
    exit 0
}

if ($Status) {
    Write-Host "=== 进程 ==="
    $procs = Get-ArbiterProcs
    if ($procs) { $procs | Select-Object ProcessId, CommandLine | Format-List }
    else { Write-Host "无" }

    Write-Host "=== 监听 ==="
    Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalPort -in $ports } |
        Select-Object LocalAddress, LocalPort, OwningProcess | Format-Table -AutoSize

    Write-Host "=== 健康检查（本机 + 局域网 IP）==="
    $ips = @("127.0.0.1") + (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '127.*' } | Select-Object -ExpandProperty IPAddress)
    foreach ($ip in $ips) {
        try {
            $r = Invoke-WebRequest -Uri "http://${ip}:18099/api/health" -TimeoutSec 3 -UseBasicParsing
            Write-Host ("  {0}:18099  {1}" -f $ip, $r.Content)
        } catch {
            Write-Host ("  {0}:18099  FAIL" -f $ip)
        }
    }
    exit 0
}

# ---------- 启动 ----------
if (Get-ArbiterProcs) {
    Write-Host "已在运行（用 -Stop 先停掉，或 -Status 查看）"
    exit 0
}

$candidates = @()
if ($Python) { $candidates += $Python }
$candidates += "C:\python313\python.exe"
$candidates += "C:\python312\python.exe"
$candidates += (Join-Path $Root ".venv\Scripts\python.exe")
$cmd = Get-Command python -ErrorAction SilentlyContinue
if ($cmd) { $candidates += $cmd.Source }

$chosen = $null
foreach ($c in $candidates) {
    if (-not $c) { continue }
    if (Test-Deps $c) { $chosen = $c; break }
}
if (-not $chosen) {
    throw "找不到装好 fastapi/uvicorn/httpx 的解释器；用 -Python 指定，或 pip install -e `"$Root`""
}

New-Item -ItemType Directory -Force $logDir | Out-Null
$argList = @("-u", "-m", "arbiter")   # -u：日志实时落盘，不被块缓冲卡住
if (-not $NoTray) { $argList += "--tray" }
Start-Process -FilePath $chosen -ArgumentList $argList -WorkingDirectory $Root `
    -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError $err | Out-Null
Start-Sleep -Seconds 5

Write-Host "已用 $chosen 启动"
Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalPort -in $ports } |
    Select-Object LocalAddress, LocalPort | Format-Table -AutoSize

foreach ($ip in (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '127.*' } | Select-Object -ExpandProperty IPAddress)) {
    Write-Host "  控制台 http://${ip}:18099"
}
Write-Host "日志: $err  (uvicorn 与托盘输出走 stderr)"
if (-not $NoTray) { Write-Host "系统托盘已启用：单击图标打开控制台，右键可复制地址/退出" }
