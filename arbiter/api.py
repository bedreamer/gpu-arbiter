"""HTTP 层：按类别起的透明代理口 + 一个控制中台。

代理口（一类别一个，端口来自配置 listen.categories）只做四件事：
判定类别 -> 仲裁排队 -> 流式转发 -> 计数。
开嗅探的类别（categories.<name>.sniff，默认只有 image）额外做 `class_type` 嗅探与
prompt_id 粘性（§8）。
控制口（listen.admin）提供状态、切换、队列、配置、SSE、Prometheus 指标与 Web 控制台。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from . import __version__, services
from .config import Config, ConfigError
from .core import Arbiter, EventBus, SwitchError
from .detect import PromptSticky, classify, prompt_id_from_json
from .netinfo import endpoints_payload
from .security import Guard, extract_token
from .stats import Stats
from .vram import VramMonitor, snapshot_all

log = logging.getLogger("arbiter.api")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class _NoCacheStatic(StaticFiles):
    """静态资源每次回源校验（命中 ETag 就 304，很便宜）。

    默认不设 Cache-Control 时浏览器按 Last-Modified 做启发式缓存（实测能达几小时）：
    升级后浏览器还在跑旧 app.js，界面上就“少了一个类别”。
    """

    async def get_response(self, path, scope):  # noqa: ANN001, ANN201
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


# /api/switch 的旧值：v0.2 客户端传的是后端名，要映射到对应类别。
# 这张表只是兜底（配置里查不到该后端时用）；正常路径由 _legacy_target 从
# cfg.categories 推导，所以新增后端/类别不用改它。
LEGACY_TARGETS = {"comfy": "image", "strata": "llm"}


def _switch_targets(cfg: Config) -> list[str]:
    """可作 /api/switch 目标的类别名：配置里 enabled 的那些，不在代码里写死。"""
    return list(cfg.enabled_categories)


def _legacy_target(cfg: Config, target: str) -> str:
    """把 target 解析成类别名（识别不了的按原样返回，由调用方报 400）。

    接受三种写法：类别名（video / tela / …）、后端名（comfy / strata / musicgen /
    tela，v0.2 客户端的老写法）、以及 ``none``。后端名 → 类别取「第一个 backend
    等于该名字的 enabled 类别」，因此新增后端或类别只改配置。
    """
    if target == "none" or target in cfg.categories:
        return target
    for name in cfg.enabled_categories:
        if str(cfg.category(name).get("backend")) == target:
            return name
    return LEGACY_TARGETS.get(target, target)


HOP = {
    "host", "content-length", "connection", "keep-alive", "transfer-encoding",
    "upgrade", "proxy-authenticate", "proxy-authorization", "te", "trailers",
}


@dataclass
class Deps:
    cfg: Config
    arb: Arbiter
    bus: EventBus
    vram: VramMonitor
    client: httpx.AsyncClient
    stats: Stats
    # prompt_id -> 类别。代理口写、后续轮询读，两个 app 共用同一份（§8.3）
    sticky: PromptSticky
    # 运行期服务器管理（arbiter/runtime.py 的 Runtime）；未接线/测试里可以是 None
    runtime: Any = None


# --------------------------------------------------------------------------
# 类别判定（§8）：粘性 > 嗅探 > 端口默认
# --------------------------------------------------------------------------
def _norm_path(path: str) -> str:
    """归一化「用于匹配」的路径：去掉首尾斜杠与 ComfyUI 的 ``api/`` 前缀。

    ComfyUI 新版前端走 ``/api/prompt``、``/api/history/{id}``、``/api/view``，
    而 gateway 与旧客户端走无前缀的 ``/prompt``。两套都要能命中，所以匹配前
    统一归一化。**只用于判定**：转发仍用原始 ``path``，否则后端的 ``/api/free``、
    ``/api/queue`` 会被改写成不存在的地址。
    """
    clean = path.strip("/").lower()
    if clean == "api":
        return ""
    if clean.startswith("api/"):
        return clean[4:]
    return clean


# 「真实生成请求」白名单：只有这些路径才进仲裁（占 inflight、排队、触发切换）
# 并计入调用统计。按**后端**分表，因为两家的提交语义不同：
#
# * comfy（image / video / audio）：``POST /prompt`` 提交 workflow；
# * strata（llm）：OpenAI 兼容口，一次 POST 就是一次生成（含流式）；
# * tela（视频 / 图像）：OpenAI 风格口，三个 POST 提交口 ``POST /v1/videos``、
#   ``POST /v1/images/generations``、``POST /v1/images/edits``（recon 实测只有这
#   三个会起任务）；``/health``、``/v1/videos`` 列表、``/v1/videos/{id}`` 轮询、
#   ``/v1/models``、``/metrics`` 等查询口不在表里。
#
# 不在表里的一律当「查询 / 探针」：直连后端、不排队、不占名额、不计数。
# 这条边界是实测踩出来的：把 /system_stats、/queue 当生成统计，面板每 3s +1；
# 让它们进仲裁，视频跑到一半会被探针从 video 抢到 image。反过来收得太窄也不行
# ——v1.1.0 只认 /prompt，于是 llm 的 /v1/chat/completions 长期不计数、不切换。
GENERATE_PATHS: dict[str, frozenset[str]] = {
    "comfy": frozenset({"prompt"}),
    "strata": frozenset({
        "v1/chat/completions",
        "v1/completions",
        "v1/responses",
        "v1/messages",
        "v1/embeddings",
    }),
    # MusicGen OpenAI 风格服务：一次 POST /v1/audio/generations 就是一次生成
    "musicgen": frozenset({"v1/audio/generations"}),
    # sfumato tela（MiniMax H3 ref2va）：视频生成、图像生成、图像编辑（换脸）三个
    # POST 提交口才算生成；漏一个就会绕过仲裁/计数。路径按 _norm_path 归一化后比对
    # （已去首尾斜杠、去 api/ 前缀、转小写）。
    "tela": frozenset({"v1/videos", "v1/images/generations", "v1/images/edits"}),
}


def _is_generation(request: Request, path: str, backend: str) -> bool:
    """这次请求是不是「真会占 GPU 的生成请求」。

    未知后端按 comfy 规则处理：自定义后端多半是 ComfyUI 兼容实现，宁可多仲裁
    也不要漏计（漏计正是 llm 计数长期为 0 的原因）。
    """
    if request.method != "POST":
        return False
    return _norm_path(path) in GENERATE_PATHS.get(backend, GENERATE_PATHS["comfy"])


def _is_prompt_submit(request: Request, path: str) -> bool:
    """POST /prompt（含 ``/api/prompt``）且 body 是 JSON —— 才值得嗅探（§8.2 第 2 条）。"""
    if request.method != "POST" or _norm_path(path) != "prompt":
        return False
    return "json" in request.headers.get("content-type", "").lower()


def _sticky_candidates(request: Request, path: str) -> list[str]:
    """列出本次请求可能对应的 prompt_id，按优先级排序。

    `/history/{id}` 直接给 id；`/view?filename=` 只给文件名，所以既试原名也试
    去掉扩展名的 stem（客户端把文件命名成 `<prompt_id>.png` 时能命中）。
    都命中不了就退回端口默认类别，不会误伤（§8.3 把 /view 的粘性标为「可选」）。
    """
    clean = _norm_path(path)
    if clean.startswith("history/"):
        rest = clean.split("/", 1)[1].split("/")[0]
        return [rest] if rest else []
    if clean == "view":
        params = request.query_params
        out: list[str] = []
        for key in ("prompt_id", "filename"):
            raw = params.get(key)
            if not raw:
                continue
            out.append(raw)
            stem = raw.rsplit(".", 1)[0]
            if stem and stem != raw:
                out.append(stem)
        return out
    return []


def _resolve(deps: Deps, request: Request, path: str, body: bytes,
             category: str, sniff_port: bool) -> tuple[str, str]:
    """判定请求类别与判定来源（source ∈ port / sniff / sticky）。

    顺序是粘性 > 嗅探 > 端口默认：`/history/{id}` 与 `/view` 的 body 里没有
    workflow，重新嗅探只能得到端口默认类别，会把正在跑的 audio 任务误判成
    image 而触发一次无谓的 5–15s 切换（§8.3）。
    """
    for prompt_id in _sticky_candidates(request, path):
        hit = deps.sticky.get(prompt_id)
        if hit and hit in deps.cfg.categories:
            return hit, "sticky"
    detect_cfg = deps.cfg.get("detect") or {}
    if sniff_port and detect_cfg.get("enabled", True) and _is_prompt_submit(request, path):
        # default 取 detect.default_category（默认就是 image），没配才用端口类别：
        # 嗅探不出来时落回同一个类别，不会在 image/audio 之间来回切。
        default = str(detect_cfg.get("default_category") or category)
        cat, source = classify(body, detect_cfg.get("rules"), default)
        if cat not in deps.cfg.categories:
            # 嗅探出的类别不在配置里（空台只建了一个 sniff 服务，detect.rules 里却还留着
            # audio/video 规则）：落回端口类别，别让 cfg.category(cat) 抛 KeyError → 500。
            return category, "port"
        return cat, ("sniff" if source == "sniff" else "port")
    return category, "port"


async def _prompt_submitted(deps: Deps, upstream: httpx.Response, category: str,
                            source: str, headers: dict, started: float) -> Response:
    """`/prompt` 成功返回后建粘性 + 记一条嗅探日志（§8.3）。

    这里必须整段读响应体：`/prompt` 只返回 prompt_id 与 number（几十字节），
    但拿到 id 才能让后续 `/history/{id}` 沿用同一个类别。
    """
    try:
        raw = await upstream.aread()
    except Exception as exc:  # noqa: BLE001
        # 响应体读到一半失败也必须归还 inflight：video 的 max_inflight=1，
        # 漏一次 exit 就再也没有名额（后续请求全部排队到 503）。
        log.warning("/prompt 响应体读取失败: %s", exc)
        deps.arb.exit(category, started, 502)
        with contextlib.suppress(Exception):
            await upstream.aclose()
        return JSONResponse({"error": f"读取上游 /prompt 响应失败: {exc}"},
                            status_code=502, headers={"Retry-After": "5"})
    with contextlib.suppress(Exception):
        await upstream.aclose()
    deps.arb.exit(category, started, upstream.status_code)
    prompt_id = prompt_id_from_json(raw)
    if prompt_id:
        deps.sticky.put(prompt_id, category, source)
    deps.arb.note_detect(category, source, prompt_id)
    return Response(content=raw, status_code=upstream.status_code, headers=headers,
                    media_type=upstream.headers.get("content-type"))


# --------------------------------------------------------------------------
# 透明代理
# --------------------------------------------------------------------------
def create_proxy_app(deps: Deps, category: str) -> FastAPI:
    """一个类别的透明代理口：端口类别即默认类别（§8.4）。"""
    app = FastAPI(title=f"gpu-arbiter proxy:{category}", docs_url=None, redoc_url=None)
    # 只有 18088（image）默认开嗅探；detect.enabled 是全局开关，逐请求再判一次
    sniff_port = bool(deps.cfg.category(category).get("sniff"))

    @app.middleware("http")
    async def _host_guard(request: Request, call_next):  # noqa: ANN202
        # 代理口只校验 Host 头（防 DNS rebinding），不做 IP/令牌限制：
        # 它面向 ComfyUI / Strata 客户端，要能被局域网其它机器直接用。
        ok, reason = Guard(deps.cfg).check(
            None, None, request.headers.get("host"), admin=False)
        if not ok:
            return JSONResponse({"error": reason}, status_code=403)
        return await call_next(request)

    # 应用侧发现：每个代理口都能回答「四类地址是什么」，不要求控制台令牌。
    # 必须注册在兵底路由之前，否则会被 _proxy 当普通请求转给后端。
    proxy_endpoints = endpoints_payload(deps.cfg)

    @app.get("/__arbiter/endpoints")
    async def _endpoints():  # noqa: ANN202
        return proxy_endpoints

    @app.get("/__arbiter/status")
    async def _status():  # noqa: ANN202
        return deps.arb.status()

    @app.get("/api/status")
    async def _api_status():  # noqa: ANN202
        return deps.arb.status()

    @app.websocket("/ws")
    async def _ws(ws: WebSocket):  # noqa: ANN202
        """ComfyUI WebUI 的进度通道：只转发，不仲裁、**不切换**。

        以前连上就 ``switch_to(category)``，于是「打开 WebUI 页面」这种没有任何
        生成请求的动作也会把 GPU 从正在跑的视频 / 语音任务抢到 image，跨后端时
        还要白等一次 20–90s 的卸载。进度通道本身不占 GPU，决定占用者的是
        ``POST /prompt``。
        """
        await ws.accept()
        try:
            import websockets  # 可选依赖
        except ImportError:
            log.error("未安装 websockets，无法代理 /ws（WebUI 请直连真实端口）")
            await ws.close(code=1011)
            return
        backend_cfg = deps.cfg.backend(str(deps.cfg.category(category)["backend"]))
        base = backend_cfg.get("ws") or str(backend_cfg["base"]).replace("http", "ws", 1)
        url = base.rstrip("/") + "/ws" + (("?" + ws.url.query) if ws.url.query else "")
        deps.arb.ws_conn[category] += 1
        try:
            async with websockets.connect(url, max_size=None) as up:

                async def client_to_up() -> None:
                    while True:
                        msg = await ws.receive()
                        if msg["type"] == "websocket.disconnect":
                            return
                        if msg.get("bytes") is not None:
                            await up.send(msg["bytes"])
                        elif msg.get("text") is not None:
                            await up.send(msg["text"])

                async def up_to_client() -> None:
                    async for msg in up:
                        if isinstance(msg, bytes):
                            await ws.send_bytes(msg)
                        else:
                            await ws.send_text(msg)

                tasks = [asyncio.create_task(client_to_up()),
                         asyncio.create_task(up_to_client())]
                _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
        except Exception as exc:  # noqa: BLE001
            log.warning("WS 代理异常: %s", exc)
        finally:
            deps.arb.ws_conn[category] -= 1
            with contextlib.suppress(Exception):
                await ws.close()

    async def _proxy(path: str, request: Request):  # noqa: ANN202
        # body 只读一次：嗅探与转发复用同一份 bytes（§8.2 第 1 条）
        body = await request.body()
        cat, source = _resolve(deps, request, path, body, category, sniff_port)
        # 类别只决定排队，后端才决定地址与「算不算生成」，所以先解析后端
        backend = str(deps.cfg.category(cat)["backend"])
        # 只有真实生成请求才计入「调用统计」并进仲裁。
        # 否则 /system_stats、/queue、/history、/view 这类健康检查与状态轮询
        # 会被当成一次「图像生成」调用，把面板计数刷成虚假的高值（实测每 3s +1）。
        counted = _is_generation(request, path, backend)
        # 查询类请求（/system_stats、/queue、/history、/view …）只读后端状态、不占 GPU，
        # 因此完全绕开仲裁：不排队、不占 inflight、更不触发 GPU 切换。
        # 否则每 3 秒一次的健康轮询会不断把 GPU 从正在跑的视频任务抢到 image 类别，
        # 直接打断生成（实测：视频跑到一半就被探针切走，255s 里含大量切换开销）。
        ticket = None
        if counted:
            try:
                ticket = await deps.arb.acquire(cat)
            except SwitchError as exc:
                deps.arb.reject(cat, exc.code)
                return JSONResponse(
                    {"error": exc.msg, "owner": deps.arb.owner_category, "category": cat},
                    status_code=exc.code, headers={"Retry-After": str(exc.retry)},
                )

        # 转发目标由「类别 -> 后端 -> base」两级解析：类别只决定排队，后端才决定地址
        base = str(deps.cfg.backend(backend)["base"]).rstrip("/")
        url = base + "/" + path
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
        try:
            upstream = await deps.client.send(
                deps.client.build_request(
                    request.method, url, headers=headers,
                    content=body, params=request.query_params,
                ),
                stream=True,
            )
        except Exception as exc:  # noqa: BLE001
            if ticket is not None:
                deps.arb.exit(cat, ticket.started, 502)
            return JSONResponse({"error": f"{cat}({backend}) 连接失败: {exc}"},
                                status_code=502, headers={"Retry-After": "5"})

        resp_headers = {k: v for k, v in upstream.headers.items()
                        if k.lower() not in HOP | {"content-type"}}

        # /prompt 成功返回后要拿 prompt_id 建粘性，必须整段读（响应体很小）
        if _is_prompt_submit(request, path) and 200 <= upstream.status_code < 300:
            return await _prompt_submitted(
                deps, upstream, cat, source, resp_headers, ticket.started)

        async def stream():  # noqa: ANN202
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                if ticket is not None:
                    deps.arb.exit(cat, ticket.started, upstream.status_code)

        return StreamingResponse(
            stream(), status_code=upstream.status_code, headers=resp_headers,
            media_type=upstream.headers.get("content-type"),
        )

    # 兜底必须最后注册，否则会吞掉 /api/status 与 /ws
    app.add_api_route(
        "/{path:path}", _proxy,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    )
    return app


# --------------------------------------------------------------------------
# 控制中台
# --------------------------------------------------------------------------
def create_admin_app(deps: Deps) -> FastAPI:
    app = FastAPI(title="GPU Arbiter 控制中台", docs_url="/api/docs", redoc_url=None)
    arb, bus, cfg = deps.arb, deps.bus, deps.cfg
    guard = Guard(cfg)

    @app.middleware("http")
    async def _admin_guard(request: Request, call_next):  # noqa: ANN202
        # 首页与静态资源放行：页面要先能加载，再由前端弹框输入令牌
        if not request.url.path.startswith("/api"):
            return await call_next(request)
        ip = request.client.host if request.client else None
        ok, reason = guard.check(
            ip, extract_token(request.headers, request.query_params),
            request.headers.get("host"))
        if not ok:
            code = 401 if "令牌" in reason else 403
            return JSONResponse({"error": reason}, status_code=code,
                                headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)

    if STATIC_DIR.is_dir():
        app.mount("/static", _NoCacheStatic(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index():  # noqa: ANN202
        page = STATIC_DIR / "index.html"
        if not page.exists():
            return HTMLResponse("<h1>GPU Arbiter</h1><p>static/index.html 缺失</p>", status_code=500)
        # 资源 URL 带版本号：即使浏览器/代理有旧缓存，升级后也一定会拉新文件
        html = page.read_text(encoding="utf-8")
        html = html.replace("/static/app.js", f"/static/app.js?v={__version__}")
        html = html.replace("/static/style.css", f"/static/style.css?v={__version__}")
        # 路由/主题（ui.js）与服务管理（services.js）同样带版本号：这两串互不为子串，先后顺序无关
        html = html.replace("/static/ui.js", f"/static/ui.js?v={__version__}")
        html = html.replace("/static/services.js", f"/static/services.js?v={__version__}")
        html = html.replace("/static/tables.js", f"/static/tables.js?v={__version__}")
        html = html.replace("/static/onboarding.js", f"/static/onboarding.js?v={__version__}")
        html = html.replace("/static/vram.js", f"/static/vram.js?v={__version__}")
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    @app.get("/api/endpoints")
    async def endpoints():  # noqa: ANN202
        # 服务可在运行期增删（POST /api/services），快照会过时 → 每次现算
        return endpoints_payload(cfg)

    @app.get("/api/health")
    async def health():  # noqa: ANN202
        return {"ok": True, "version": __version__,
                "uptime_s": round(time.time() - arb.started_at, 1)}

    @app.get("/api/status")
    async def status():  # noqa: ANN202
        data = arb.status()
        data["config"] = {
            "need_free_mib": {n: cfg.backend(n).get("need_free_mib") for n in cfg.backends},
            "idle_unload_s": cfg.get("idle_unload_s"),
            # auto_unload 配置节（控制台据此渲染自动卸载开关；经 DEFAULTS 合并后恒为完整 dict）
            "auto_unload": cfg.get("auto_unload"),
            "switch": cfg.get("switch"),
            # 控制台要画类别卡片与嗅探日志（§10.1/§11）
            "categories": cfg.categories,
            "detect": cfg.get("detect"),
        }
        return data

    @app.get("/api/vram")
    async def api_vram():  # noqa: ANN202
        # nvidia-smi 是阻塞子进程（最长 8s）：丢到线程里跑，别卡住事件循环
        gpu = int((cfg.get("gpu") or 0) if hasattr(cfg, "get") else 0)
        return await asyncio.to_thread(snapshot_all, gpu)

    @app.get("/api/queues")
    async def queues():  # noqa: ANN202
        return arb.queues_snapshot()

    @app.post("/api/queues/clear")
    async def clear_queue(category: str):  # noqa: ANN202
        try:
            rejected = arb.clear_queue(category)
        except SwitchError as exc:
            return JSONResponse({"error": exc.msg}, status_code=400)
        bus.publish("queue_clear", category=category, rejected=rejected)
        log.warning("管理端清空了 %s 的队列，拒绝 %d 个等待者", category, rejected)
        return {"ok": True, "category": category, "rejected": rejected}

    @app.get("/api/config")
    async def get_config():  # noqa: ANN202
        return cfg.public()

    @app.put("/api/config")
    async def put_config(patch: dict):  # noqa: ANN202
        try:
            data = cfg.patch(patch)
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        bus.publish("config", detail="配置已更新")
        return {"ok": True, "config": data}

    # ---------- 服务管理：模板 / 列表 / 新增 / 编辑 / 删除 ----------
    # 校验与热生效在 arbiter.services（模板、端口分配、写配置三处、热加/删类别）。
    # 错误码：400 参数非法 / 404 服务不存在 / 409 重名或端口冲突。
    @app.get("/api/service-templates")
    async def service_templates():  # noqa: ANN202
        return {"templates": services.template_list()}

    @app.get("/api/services")
    async def get_services():  # noqa: ANN202
        return {"services": services.list_services(cfg, arb)}

    @app.post("/api/services")
    async def post_service(body: dict):  # noqa: ANN202
        try:
            svc = await services.create_service(cfg, body, runtime=deps.runtime, arb=arb)
        except services.ServiceError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        bus.publish("service_added", name=svc["name"])
        return {"ok": True, "service": svc}

    @app.patch("/api/services/{name}")
    async def patch_service(name: str, body: dict):  # noqa: ANN202
        try:
            svc = services.patch_service(cfg, name, body, arb=arb)
        except services.ServiceError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        bus.publish("service_updated", name=name)
        return {"ok": True, "service": svc}

    @app.delete("/api/services/{name}")
    async def delete_service(name: str):  # noqa: ANN202
        try:
            await services.delete_service(cfg, name, runtime=deps.runtime, arb=arb)
        except services.ServiceError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except SwitchError as exc:
            return JSONResponse({"error": exc.msg}, status_code=exc.code)
        bus.publish("service_removed", name=name)
        return {"ok": True, "name": name}

    @app.get("/api/stats")
    async def get_stats():  # noqa: ANN202
        return deps.stats.snapshot()

    @app.post("/api/stats/reset")
    async def reset_stats():  # noqa: ANN202
        data = deps.stats.reset()
        bus.publish("stats_reset", detail="统计已清零")
        return {"ok": True, "stats": data}

    @app.get("/api/history")
    async def history(limit: int = 20):  # noqa: ANN202
        return {"items": [r.as_dict() for r in list(arb.history)[-max(1, min(limit, 50)):]][::-1]}

    @app.post("/api/switch")
    async def switch(target: str):  # noqa: ANN202
        # 旧客户端/托盘还在传后端名（comfy/strata/musicgen/tela），按配置映射成类别，
        # 不让升级即报错（§10.1）
        want = _legacy_target(cfg, target)
        targets = _switch_targets(cfg)
        if want != "none" and want not in arb.queues:
            return JSONResponse(
                {"error": f"target 只能是 {targets} 或 none（也接受后端名 {list(cfg.backends)}）"},
                status_code=400)
        if want == "none":
            if arb.lock.locked():
                return JSONResponse({"status": "busy", "owner": arb.owner_category},
                                    status_code=202)
            await arb.unload_all()
            return {"owner": None, "owner_category": None, "owner_backend": None}
        try:
            await arb.switch_to(want)
        except SwitchError as exc:
            return JSONResponse({"error": exc.msg, "owner": arb.owner_category},
                                status_code=exc.code,
                                headers={"Retry-After": str(exc.retry)})
        return {"owner": arb.owner_category, "owner_backend": arb.owner_backend}

    @app.post("/api/unload")
    async def unload():  # noqa: ANN202
        return await switch("none")

    @app.post("/api/probe")
    async def probe(backend: str | None = None):  # noqa: ANN202
        names = [backend] if backend in cfg.backends else list(cfg.backends)
        return {n: await arb.backends[n].probe() for n in names}

    @app.get("/api/metrics")
    async def metrics():  # noqa: ANN202
        return StreamingResponse(iter([arb.prometheus()]), media_type="text/plain; version=0.0.4")

    @app.get("/api/events")
    async def events(request: Request):  # noqa: ANN202
        queue = bus.subscribe()

        async def gen():  # noqa: ANN202
            try:
                yield f"data: {json.dumps({'kind': 'hello', 'ts': time.time()})}\n\n"
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=1.0)
                        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            finally:
                bus.unsubscribe(queue)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    return app
