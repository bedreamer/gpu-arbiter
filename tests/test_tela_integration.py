"""tela 集成用例：第 4 个后端（tela）+ 第 6 个类别（tela，端口 18084）。

为什么单独一个文件：tela 的接入横跨三层，任何一层漏改都**不会报错**，只是行为悄悄错：

* 配置层（DEFAULTS / config.json）—— 漏了就没有 tela 类别，18084 根本不会起监听；
* 核心层（``Backend.probe`` / ``release`` / ``free``）—— 探活读不到 ``vram_loaded``
  就永远把常驻显存的 tela 当成「空载」（占用者认领失效）；卸载不先 drain
  就会打断正在渲染的视频；
* 接口层（``GENERATE_PATHS`` / ``endpoints_payload`` / ``/api/switch``）——
  ``POST /v1/videos`` 不在白名单里，tela 的请求就永远不计数、不进仲裁，
  跨后端切换根本不会发生。

全部用例都不碰真实 tela（127.0.0.1:8765）与真实 GPU：探活 / 卸载走
``httpx.MockTransport`` 并记录请求序列，代理口用 ASGITransport + 假上游。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import make_arb, set_owner

from arbiter.api import (
    GENERATE_PATHS,
    Deps,
    _is_generation,
    _legacy_target,
    create_admin_app,
    create_proxy_app,
)
from arbiter.config import (
    DEFAULTS,
    LEGACY_BACKENDS,
    LEGACY_CATEGORIES,
    LEGACY_LISTEN_PORTS,
    ConfigError,
)
from arbiter.core import Backend, SwitchError
from arbiter.detect import PromptSticky
from arbiter.netinfo import build_endpoints, endpoints_payload

# tela 真实 GET /health 的字段（v0.5.26 实测）：**没有** loaded，只有 vram_loaded。
# 照抄真实形状，才能挡住「读错字段名」这类只在真机上才暴露的退化。
_HEALTH_READY = {
    "ok": True,
    "status": "ready",
    "ready": True,
    "version": "0.5.26",
    "gpu": "NVIDIA GeForce RTX 4090",
    "vram_free_mb": 4000,
    "vram_total_mb": 16000,
    "vram_loaded": True,
    "jobs_in_progress": 0,
    "jobs_queued": 0,
    "idle_unload_seconds": 0,
    "renders": 0,
    "residency": "loaded",
    "perf": {},
}


# --------------------------------------------------------------------------
# 替身
# --------------------------------------------------------------------------
class _TelaStub:
    """tela 的 ``/health`` + ``/free`` 替身：按给定序列回 /health，并记录请求。

    ``health`` 是依次返回的响应体；序列用完后一直回最后一个 —— 用来模拟
    「一直是这个状态」（例如永远忙）。记录形状是 ``(method, path, body)``，
    这样「先探活、忙时不卸载、闲了才 POST /free」可以直接断言。
    """

    def __init__(self, health: list[dict] | None = None):
        self.health = list(health or [_HEALTH_READY])
        self.seen: list[tuple[str, str, bytes]] = []
        self._health_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.method, request.url.path, request.content))
        if request.method == "GET" and request.url.path == "/health":
            body = self.health[min(self._health_calls, len(self.health) - 1)]
            self._health_calls += 1
            return httpx.Response(200, json=body)
        if request.method == "POST" and request.url.path == "/free":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": "unexpected"})

    @property
    def calls(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.seen]


def _tela_backend(cfg, stub) -> Backend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(stub))
    return Backend("tela", cfg, client)


class _FakeUpstream:
    """上游响应替身：只实现 ``_proxy`` 真正用到的方法。

    不用 httpx.MockTransport：``_proxy`` 是 ``send(stream=True)`` + ``aiter_raw()``，
    而 MockTransport 的响应体已被读过，会报 ``httpx.StreamConsumed``。
    """

    def __init__(self, payload: bytes) -> None:
        self.status_code = 200
        self._payload = payload
        self.headers = httpx.Headers({"content-type": "application/json"})

    async def aiter_raw(self):
        yield self._payload

    async def aread(self) -> bytes:
        return self._payload

    async def aclose(self) -> None:
        return None


class _FakeClient:
    """转发客户端替身：记录发出去的路径，返回固定 200。"""

    def __init__(self, seen: list[str], payload: bytes = b'{"id": "vid-1"}') -> None:
        self.seen = seen
        self._payload = payload

    def build_request(self, method: str, url: str, **_kwargs):
        return httpx.Request(method, url)

    async def send(self, request: httpx.Request, stream: bool = False):  # noqa: ARG002
        self.seen.append(request.url.path)
        return _FakeUpstream(self._payload)


def _deps(cfg, arb, seen: list[str] | None = None) -> Deps:
    """把上游换成假客户端：不碰真实 tela，也不触发真实卸载。"""
    return Deps(cfg=cfg, arb=arb, bus=arb.bus, vram=arb.vram,
                client=_FakeClient(seen if seen is not None else []),  # type: ignore[arg-type]
                stats=arb.stats, sticky=PromptSticky(ttl_s=60, max_items=4))


def _call(app, method: str, url: str, body: dict | None = None,
          base_url: str = "http://127.0.0.1") -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
            return await client.request(method, url, json=body)

    return asyncio.run(run())


def _req(method: str) -> SimpleNamespace:
    """``_is_generation`` 只读 method（body 判定在 ``_is_prompt_submit`` 里）。"""
    return SimpleNamespace(method=method, headers={"content-type": "application/json"})


# --------------------------------------------------------------------------
# 1. 配置层
# --------------------------------------------------------------------------
def test_defaults_define_tela_backend():
    """tela 后端指向真实进程地址与两个 tela 专有路径。

    v1.4 起 DEFAULTS 是空中台：旧默认拓扑（tela 在内）改由 LEGACY_BACKENDS 承载。
    """
    tela = LEGACY_BACKENDS["tela"]

    assert tela["base"] == "http://127.0.0.1:8765"
    assert tela["health_path"] == "/health"
    assert tela["unload_path"] == "/free"
    assert tela["need_free_mib"] == 12000
    assert tela["gpu"] == 0
    assert tela["label"] == "Tela"


def test_defaults_define_tela_category():
    """tela 类别：单并发（单卡显存互斥）、独立端口、不参与嗅探。"""
    spec = LEGACY_CATEGORIES["tela"]

    assert spec["backend"] == "tela"
    assert spec["label"] == "Tela 视频"
    assert spec["priority"] == 55
    assert spec["need_free_mib"] == 12000
    assert spec["max_inflight"] == 1
    assert spec["max_queue"] == 16
    assert spec["sniff"] is False
    assert spec["enabled"] is True


def test_defaults_tela_listen_port_and_idle_unload():
    assert LEGACY_LISTEN_PORTS["tela"] == 18084
    # 0 = 关闭：tela 常驻显存，由仲裁切换驱动卸载，不按空闲时间自己卸
    assert DEFAULTS["idle_unload_s"]["tela"] == 0


def test_tela_enabled_last_with_its_port(cfg):
    """enabled_categories 决定起哪些监听口与端点表顺序：tela 必须在其内且排在最后。"""
    names = cfg.enabled_categories

    assert "tela" in names
    assert names[-1] == "tela"
    assert cfg.category("tela")["backend"] == "tela"
    assert cfg.port("tela") == 18084
    # 端点表只列真正会监听的口：少了 tela 客户端就发现不到 18084
    assert build_endpoints(cfg)["tela"][0] == "http://127.0.0.1:18084"


def test_tela_category_params_hot_editable_but_backend_is_not(cfg):
    """并发/空闲卸载可热改；换后端等于换拓扑（卸载方式全变），必须拒。"""
    cfg.patch({"categories": {"tela": {"max_inflight": 2}},
               "idle_unload_s": {"tela": 600}})

    assert cfg.category("tela")["max_inflight"] == 2
    assert cfg.get("idle_unload_s")["tela"] == 600
    with pytest.raises(ConfigError):
        cfg.patch({"categories": {"tela": {"backend": "comfy"}}})


# --------------------------------------------------------------------------
# 2. 探活：tela 的 /health 用 vram_loaded，没有 loaded
# --------------------------------------------------------------------------
def test_probe_tela_reads_vram_loaded_true(cfg):
    """回归：/health 只有 vram_loaded 时，probe 必须报 loaded=True（此前恒为 None）。"""
    probe = asyncio.run(_tela_backend(cfg, _TelaStub()).probe())

    assert probe["ok"] is True
    assert probe["loaded"] is True


def test_probe_tela_reads_vram_loaded_false(cfg):
    """vram_loaded=false 要如实报 False，不能退化成 None（否则卸载后仍被当成占用者）。"""
    body = dict(_HEALTH_READY, vram_loaded=False, residency="unloaded")
    probe = asyncio.run(_tela_backend(cfg, _TelaStub([body])).probe())

    assert probe["ok"] is True
    assert probe["loaded"] is False


def test_probe_tela_without_residency_field_stays_none(cfg):
    """两个字段都没有时留 None：不能编成 False（与 ComfyUI /system_stats 同一约定）。"""
    body = {"ok": True, "status": "ready", "ready": True}
    probe = asyncio.run(_tela_backend(cfg, _TelaStub([body])).probe())

    assert probe["ok"] is True
    assert probe["loaded"] is None


def test_probe_prefers_loaded_field_for_existing_backends(cfg):
    """既有后端语义不变：body 同时带两个字段时以 loaded 为准。"""
    body = {"ok": True, "loaded": False, "vram_loaded": True}
    probe = asyncio.run(_tela_backend(cfg, _TelaStub([body])).probe())

    assert probe["loaded"] is False


# --------------------------------------------------------------------------
# 3. 卸载：先 drain（/health 的 jobs 归零）再 POST /free
# --------------------------------------------------------------------------
def test_tela_release_waits_for_in_progress_then_posts_free(cfg):
    """release：jobs_in_progress>0 时不得 POST /free，归零后才卸载。"""
    stub = _TelaStub([
        dict(_HEALTH_READY, jobs_in_progress=1, jobs_queued=0),
        dict(_HEALTH_READY, jobs_in_progress=0, jobs_queued=0),
    ])

    asyncio.run(_tela_backend(cfg, stub).release(drain_timeout=5))

    assert stub.calls == [("GET", "/health"), ("GET", "/health"), ("POST", "/free")]
    assert json.loads(stub.seen[-1][2] or b"{}") == {}     # 契约：body {}


def test_tela_free_waits_for_queued_then_posts_free(cfg):
    """free：排队任务（jobs_queued>0）同样算忙，归零后才 POST /free。"""
    stub = _TelaStub([
        dict(_HEALTH_READY, jobs_in_progress=0, jobs_queued=1),
        dict(_HEALTH_READY, jobs_in_progress=0, jobs_queued=0),
    ])

    asyncio.run(_tela_backend(cfg, stub).free(drain_timeout=5))

    assert stub.calls == [("GET", "/health"), ("GET", "/health"), ("POST", "/free")]


def test_tela_release_refuses_when_still_busy(cfg):
    """一直忙：到 drain_timeout 就抛 SwitchError，且绝不 POST /free（不能打断渲染）。"""
    stub = _TelaStub([dict(_HEALTH_READY, jobs_in_progress=1, jobs_queued=2)])

    with pytest.raises(SwitchError):
        asyncio.run(_tela_backend(cfg, stub).release(drain_timeout=0.1))

    assert ("POST", "/free") not in stub.calls


def test_tela_release_tolerates_unreachable_backend(cfg):
    """后端没起就当作已让出：探活与卸载都失败也不抛（卸载必须幂等且不致命）。"""

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("tela 没起", request=request)

    asyncio.run(_tela_backend(cfg, boom).release(drain_timeout=1))   # 不抛即通过


# --------------------------------------------------------------------------
# 4. 接口层：GENERATE_PATHS / endpoints / switch
# --------------------------------------------------------------------------
def test_tela_generate_paths_whitelisted():
    """tela 的两条提交口必须在白名单里，否则请求不计数、不进仲裁。"""
    assert {"v1/videos", "v1/images/generations"} <= set(GENERATE_PATHS["tela"])


@pytest.mark.parametrize("path", ["/v1/videos", "/v1/images/generations"])
def test_tela_generation_request_detected(path):
    assert _is_generation(_req("POST"), path, "tela") is True


@pytest.mark.parametrize("path", [
    "/health", "/metrics", "/free", "/v1/models", "/v1/videos/abc",
])
def test_tela_queries_are_not_generation(path):
    """探活与轮询不算生成：否则每几秒一次的轮询会把 GPU 从渲染中的任务抢走。"""
    assert _is_generation(_req("POST"), path, "tela") is False
    assert _is_generation(_req("GET"), path, "tela") is False


def test_tela_get_video_list_is_not_generation():
    """tela 的 GET /v1/videos 是列表查询（POST 才是提交）。"""
    assert _is_generation(_req("GET"), "/v1/videos", "tela") is False


def test_tela_proxy_generation_is_counted_and_forwarded(cfg):
    """18084 的 POST /v1/videos 要计数、占名额、转发原始路径。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "tela")               # 快路径：不排队，免得等调度协程
    seen: list[str] = []
    app = create_proxy_app(_deps(cfg, arb, seen), "tela")

    resp = _call(app, "POST", "/v1/videos", {"prompt": "a cat"},
                 base_url="http://127.0.0.1:18084")

    assert resp.status_code == 200
    assert arb.stats.snapshot()["requests"]["tela"]["total"] == 1
    assert arb.inflight["tela"] == 0     # 请求结束后名额已归还
    assert seen == ["/v1/videos"]        # 转发的是原始路径，不被归一化改写


def test_tela_proxy_query_neither_counts_nor_steals_gpu(cfg):
    """18084 上的 /health、/v1/videos 轮询：不计数、不切换。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "video")
    app = create_proxy_app(_deps(cfg, arb), "tela")

    for _ in range(3):
        assert _call(app, "GET", "/v1/videos",
                     base_url="http://127.0.0.1:18084").status_code == 200

    assert arb.stats.snapshot()["requests"]["tela"]["total"] == 0
    assert arb.owner_category == "video"


def test_endpoints_payload_includes_tela(cfg):
    payload = endpoints_payload(cfg)

    assert payload["tela"][0] == "http://127.0.0.1:18084"
    tela = payload["categories"]["tela"]
    assert tela["backend"] == "tela"
    assert tela["port"] == 18084
    assert tela["sniff"] is False
    assert list(payload["categories"])[-1] == "tela"


def test_proxy_port_serves_tela_endpoints(cfg):
    """18084 的 /__arbiter/endpoints 要能回答（路由须注册在兜底代理之前）。"""
    arb, _ = make_arb(cfg)
    app = create_proxy_app(_deps(cfg, arb), "tela")

    resp = _call(app, "GET", "/__arbiter/endpoints", base_url="http://127.0.0.1:18084")

    assert resp.status_code == 200
    assert resp.json()["categories"]["tela"]["port"] == 18084
    # 走的是本地路由，没有触发 acquire（否则会去切换 / 排队）
    assert arb.inflight == {name: 0 for name in cfg.enabled_categories}


def test_admin_endpoints_and_status_include_tela(cfg):
    arb, _ = make_arb(cfg)
    app = create_admin_app(_deps(cfg, arb))
    base = "http://127.0.0.1:18099"

    endpoints = _call(app, "GET", "/api/endpoints", base_url=base)
    assert endpoints.status_code == 200
    assert endpoints.json()["categories"]["tela"]["port"] == 18084

    status = _call(app, "GET", "/api/status", base_url=base)
    assert status.status_code == 200
    body = status.json()
    assert "tela" in [c["name"] for c in body["categories"]]
    assert "tela" in [b["name"] for b in body["backends"]]
    assert body["config"]["categories"]["tela"]["backend"] == "tela"


def test_admin_switch_to_tela(cfg):
    """POST /api/switch?target=tela：跨后端切换时先让其它后端释放显存。"""
    arb, fakes = make_arb(cfg)
    app = create_admin_app(_deps(cfg, arb))

    resp = _call(app, "POST", "/api/switch?target=tela", base_url="http://127.0.0.1:18099")

    assert resp.status_code == 200
    # 响应沿用 v0.2 的字段名（owner = 类别名），老托盘/脚本照旧能读
    assert resp.json()["owner"] == "tela"
    assert resp.json()["owner_backend"] == "tela"
    assert arb.owner_category == "tela"
    assert fakes["comfy"].released == 1      # 其它后端让出显存
    assert fakes["strata"].released == 1
    assert fakes["tela"].released == 0       # 目标后端不动


def test_switch_legacy_backend_names_still_map_to_categories(cfg):
    """既有客户端还在传后端名：comfy→image、strata→llm 不变，tela 直接命中类别。"""
    assert _legacy_target(cfg, "comfy") == "image"
    assert _legacy_target(cfg, "strata") == "llm"
    assert _legacy_target(cfg, "tela") == "tela"
    assert _legacy_target(cfg, "video") == "video"
    assert _legacy_target(cfg, "nope") == "nope"     # 识别不了的原样返回，由端点报 400
