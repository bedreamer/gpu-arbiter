# free_comfy.ps1 —— 让 ComfyUI 交出显存
# 用途一：作为 Strata 的 before_load 钩子（Strata 要加载模型前自动腾显存）
# 用途二：手动执行，或在网关之外兜底
param([string]$Comfy = "http://127.0.0.1:8188")

# 1) 有任务在跑就不要卸载，否则会打断/崩掉正在生成的图
try {
    $q = Invoke-RestMethod -Uri "$Comfy/api/queue" -TimeoutSec 5
    if (($q.queue_running.Count -gt 0) -or ($q.queue_pending.Count -gt 0)) {
        Write-Output "comfy busy (running=$($q.queue_running.Count) pending=$($q.queue_pending.Count)), skip unload"
        exit 0
    }
} catch {
    Write-Output "comfy not reachable, nothing to free"
    exit 0
}

# 2) ComfyUI 自带的释放接口：卸载模型 + 清缓存
try {
    $body = '{"unload_models":true,"free_memory":true}'
    Invoke-RestMethod -Method Post -Uri "$Comfy/api/free" `
        -ContentType 'application/json' -Body $body -TimeoutSec 60 | Out-Null
    Start-Sleep -Milliseconds 500
    $free = (nvidia-smi --query-gpu=memory.total,memory.used --format=csv,noheader,nounits) -split ','
    Write-Output "comfy unloaded, free=$([int]$free[0] - [int]$free[1]) MiB"
} catch {
    Write-Output "comfy free failed: $_"
    exit 1
}
