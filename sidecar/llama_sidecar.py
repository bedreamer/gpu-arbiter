"""llama-cpp 卸载桥（sidecar）—— 让 GPU Arbiter 零代码改动管理 llama-cpp。

背景：llama-server 没有卸载端点（/release /unload /v1/unload 均 404），
显存只能靠停容器释放；而 Arbiter 的卸载机制是纯 HTTP（POST base+unload_path）。
于是本 sidecar 以反向代理身份挡在 llama-cpp 前面（127.0.0.1:18090 → 8081）：

  GET  /health   容器在跑 → 代理 llama /health 并注入 loaded:true；
                 容器已停 → 200 {"status":"ok","loaded":false}。
                 注意：这里**不**自动拉起容器 —— Arbiter 每 10s 对账探活，
                 若探活即拉起，卸载就失去意义。
  POST /unload   docker stop llama-cpp（释放 ~2.9GB 显存），幂等。
  其它请求       惰性拉起（docker start + 等 /health 就绪，上限 180s）后
                 透明代理到 127.0.0.1:8081（流式，支持 SSE）。

Arbiter 侧配置：backends.llama.base = http://127.0.0.1:18090。

运行（用 arbiter 的 venv，无需额外依赖）：
  cd /home/tom/gpu-arbiter && .venv/bin/python sidecar/llama_sidecar.py
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

CONTAINER = "llama-cpp"
UPSTREAM = "http://127.0.0.1:8081"
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 18090
START_WAIT_S = 180.0    # 等容器起来 + 模型加载就绪的上限秒数
STOP_TIMEOUT_S = 15     # docker stop 的 SIGTERM 宽限

log = logging.getLogger("llama-sidecar")
app = FastAPI(title="llama-cpp sidecar")
client = httpx.AsyncClient(
    timeout=httpx.Timeout(connect=10.0, read=None, write=None, pool=None)
)
_start_lock = asyncio.Lock()

# 逐跳头不转发（请求/响应）
_HOP_REQ = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
            "te", "trailers", "transfer-encoding", "upgrade", "content-length", "host"}
_HOP_RESP = {"connection", "keep-alive", "transfer-encoding", "upgrade",
             "proxy-authenticate", "proxy-authorization"}


async def _docker(*args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "docker", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return proc.returncode or 0, (out + err).decode(errors="replace").strip()


async def _running() -> bool:
    rc, out = await _docker("inspect", "-f", "{{.State.Running}}", CONTAINER)
    return rc == 0 and out == "true"


async def _wait_ready(timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = await client.get(UPSTREAM + "/health", timeout=3.0)
            if r.status_code < 500:
                return True
        except Exception:  # noqa: BLE001  还没起来，继续等
            pass
        await asyncio.sleep(1.0)
    return False


async def _ensure_running() -> bool:
    """容器不在跑就 docker start 并等就绪。docker start 幂等；加锁防并发重复拉起。"""
    if await _running():
        return True
    async with _start_lock:
        if await _running():
            return True
        log.info("容器 %s 未运行，docker start ...", CONTAINER)
        rc, out = await _docker("start", CONTAINER)
        if rc != 0:
            log.error("docker start 失败: %s", out[:200])
            return False
        ok = await _wait_ready(START_WAIT_S)
        if not ok:
            log.error("容器 %.0fs 内未就绪", START_WAIT_S)
        return ok


@app.get("/health")
async def health():
    """探活。容器已停时回 200 + loaded:false（不拉起），让 Arbiter 知道显存已让出。"""
    if not await _running():
        return JSONResponse({"status": "ok", "loaded": False, "container": "stopped"})
    try:
        r = await client.get(UPSTREAM + "/health", timeout=5.0)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "detail": str(exc)[:160]}, status_code=502)
    try:
        body = r.json()
    except Exception:  # noqa: BLE001
        body = {"status": "ok"}
    if isinstance(body, dict):
        body["loaded"] = True
    code = r.status_code if r.status_code < 500 else 502
    return JSONResponse(body, status_code=code)


@app.post("/unload")
async def unload():
    """卸载 = 停容器（llama-server 无更细粒度的卸载端点）。幂等。"""
    if await _running():
        rc, out = await _docker("stop", "-t", str(STOP_TIMEOUT_S), CONTAINER)
        if rc != 0:
            return JSONResponse({"status": "error", "detail": out[:200]}, status_code=500)
        log.info("docker stop %s 完成，显存已释放", CONTAINER)
    return JSONResponse({"status": "ok", "unloaded": True})


@app.api_route("/{path:path}",
               methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def proxy(path: str, request: Request):
    """其余一切请求：惰性拉起容器后透明代理到 llama-server（流式）。"""
    if not await _ensure_running():
        return JSONResponse(
            {"status": "error", "detail": "llama-cpp 容器启动失败或超时"},
            status_code=503, headers={"Retry-After": "10"},
        )
    url = UPSTREAM + "/" + path
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_REQ}
    body = await request.body()
    req = client.build_request(
        request.method, url, headers=headers, content=body,
        params=request.query_params,
    )
    try:
        r = await client.send(req, stream=True)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"status": "error", "detail": str(exc)[:200]}, status_code=502)

    async def _stream():
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()

    resp_headers = {k: v for k, v in r.headers.items() if k.lower() not in _HOP_RESP}
    return StreamingResponse(_stream(), status_code=r.status_code, headers=resp_headers)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    uvicorn.run(app, host=LISTEN_HOST, port=LISTEN_PORT, log_level="info")