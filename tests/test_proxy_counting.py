"""代理口的「什么算生成请求」与「什么时候才切换」的用例。

这两条边界退化时都不报错，只是面板数字与 GPU 占用变怪：

* 收得太宽：`/system_stats`、`/queue` 这类 3s 一次的探针被当成生成
  （计数虚高，且会把 GPU 从生成中的类别抢走）；
* 收得太窄：llm 的 `POST /v1/chat/completions` 完全不计、不进仲裁
  （`stats.llm.total` 长期为 0，跨后端切换永远不触发）；
* 连上 `/ws` 就切换：打开 WebUI 页面这种「没有任何生成请求」的动作也会抢 GPU。

所以这里既测判定函数本身（路径 × 方法 × 后端矩阵），也测真实代理口的行为
（计数、粘性、owner 不被探针/WS 抢走、转发路径不被归一化改写）。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import make_arb, set_owner

from arbiter.api import Deps, _is_generation, _norm_path, create_proxy_app
from arbiter.detect import PromptSticky


def _req(method: str, content_type: str = "application/json") -> SimpleNamespace:
    """`_is_generation` 只读 method（body 判定在 `_is_prompt_submit` 里）。"""
    return SimpleNamespace(method=method, headers={"content-type": content_type})


# --------------------------------------------------------------------------
# 判定矩阵
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/prompt", "/api/prompt", "prompt", "/api/prompt/"])
def test_comfy_prompt_is_generation(path):
    """ComfyUI 前端（/api/prompt）与 gateway（/prompt）都要算生成。"""
    assert _is_generation(_req("POST"), path, "comfy") is True


@pytest.mark.parametrize("path", [
    "/system_stats", "/api/queue", "/queue", "/history/abc", "/api/history/abc",
    "/view", "/api/view", "/object_info", "/api/free", "/interrupt",
])
def test_comfy_queries_are_not_generation(path):
    assert _is_generation(_req("POST"), path, "comfy") is False


@pytest.mark.parametrize("path", [
    "/v1/chat/completions", "/v1/completions", "/v1/responses",
    "/v1/messages", "/v1/embeddings",
])
def test_strata_generation_paths(path):
    """llm 的真实生成请求：OpenAI 兼容口的一次 POST。"""
    assert _is_generation(_req("POST"), path, "strata") is True


@pytest.mark.parametrize("path", ["/v1/models", "/health", "/v1/chat/completions/extra"])
def test_strata_queries_are_not_generation(path):
    assert _is_generation(_req("POST"), path, "strata") is False


def test_get_is_never_generation():
    assert _is_generation(_req("GET"), "/prompt", "comfy") is False
    assert _is_generation(_req("GET"), "/v1/chat/completions", "strata") is False


def test_unknown_backend_falls_back_to_comfy_rules():
    """自定义后端多半是 ComfyUI 兼容实现：宁可多仲裁，也不要静默漏计。"""
    assert _is_generation(_req("POST"), "/prompt", "mycomfy") is True
    assert _is_generation(_req("POST"), "/v1/chat/completions", "mycomfy") is False


def test_norm_path_strips_api_prefix_only():
    assert _norm_path("/api/prompt") == "prompt"
    assert _norm_path("/api/history/abc") == "history/abc"
    assert _norm_path("/api") == ""
    assert _norm_path("/prompt") == "prompt"
    assert _norm_path("/apix/prompt") == "apix/prompt"   # 只吃完整的 api/ 前缀


# --------------------------------------------------------------------------
# 代理口行为
# --------------------------------------------------------------------------
class _FakeUpstream:
    """上游响应替身：只实现 `_proxy` 真正用到的那几个方法。

    不用 httpx.MockTransport：`_proxy` 是 `send(stream=True)` + `aiter_raw()`，
    而 MockTransport 返回的响应体已被读过，会报 ``httpx.StreamConsumed``。
    """

    def __init__(self, status_code: int = 200, payload: bytes = b"{}",
                 content_type: str = "application/json") -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = httpx.Headers({"content-type": content_type})

    async def aiter_raw(self):
        yield self._payload

    async def aread(self) -> bytes:
        return self._payload

    async def aclose(self) -> None:
        return None


class _FakeClient:
    """转发客户端替身：记录发出去的 URL，返回固定响应。"""

    def __init__(self, factory, seen: list[str] | None = None) -> None:
        self._factory = factory
        self.seen = seen if seen is not None else []

    def build_request(self, method: str, url: str, **_kwargs):
        return httpx.Request(method, url)

    async def send(self, request: httpx.Request, stream: bool = False):  # noqa: ARG002
        self.seen.append(request.url.path)
        return self._factory()


def _deps(cfg, arb, factory, seen: list[str] | None = None) -> Deps:
    """把上游换成假客户端：不碰真实后端，也不触发真实卸载。"""
    return Deps(cfg=cfg, arb=arb, bus=arb.bus, vram=arb.vram,
                client=_FakeClient(factory, seen),  # type: ignore[arg-type]
                stats=arb.stats, sticky=PromptSticky(ttl_s=60, max_items=4))


def _json_response(payload: dict, status_code: int = 200):
    """每次调用都新建一个响应，避开「同一响应被读两次」。"""
    return lambda: _FakeUpstream(status_code, json.dumps(payload).encode())


def _call(app, method: str, url: str, body: dict | None = None) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://127.0.0.1") as client:
            return await client.request(method, url, json=body)

    return asyncio.run(run())


def _counts(arb) -> dict:
    return arb.stats.snapshot()["requests"]


def test_llm_generation_is_counted_and_arbitrated(cfg):
    """回归：llm 的 /v1/chat/completions 必须计数（此前恒为 0）。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "llm")               # 快路径：不排队，免得等调度协程
    deps = _deps(cfg, arb, _json_response({"choices": []}))
    app = create_proxy_app(deps, "llm")

    resp = _call(app, "POST", "/v1/chat/completions",
                 {"model": "x", "messages": [{"role": "user", "content": "hi"}]})

    assert resp.status_code == 200
    assert _counts(arb)["llm"]["total"] == 1
    assert _counts(arb)["llm"]["ok"] == 1
    assert arb.inflight["llm"] == 0      # 请求结束后名额已归还


def test_llm_query_is_not_counted(cfg):
    arb, _ = make_arb(cfg)
    set_owner(arb, "llm")
    deps = _deps(cfg, arb, _json_response({"data": []}))
    app = create_proxy_app(deps, "llm")

    assert _call(app, "GET", "/v1/models").status_code == 200
    assert _counts(arb)["llm"]["total"] == 0


@pytest.mark.parametrize("path", ["/prompt", "/api/prompt"])
def test_comfy_prompt_counts_and_keeps_sticky(cfg, path):
    """两种前缀都要计数；粘性表也照旧写入（WebUI 走 /api/prompt）。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "image")
    deps = _deps(cfg, arb, _json_response({"prompt_id": "p1"}))
    app = create_proxy_app(deps, "image")

    resp = _call(app, "POST", path, {"1": {"class_type": "KSampler"}})

    assert resp.status_code == 200
    assert _counts(arb)["image"]["total"] == 1
    assert deps.sticky.get("p1") == "image"


def test_comfy_probe_neither_counts_nor_steals_gpu(cfg):
    """探针只读状态：不计数、不排队、不把 owner 从 video 抢到 image。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "video")
    deps = _deps(cfg, arb, _json_response({"system": {}}))
    app = create_proxy_app(deps, "image")

    for _ in range(5):
        assert _call(app, "GET", "/system_stats").status_code == 200

    assert _counts(arb)["image"]["total"] == 0
    assert arb.owner_category == "video"


def test_forward_keeps_original_path(cfg):
    """归一化只用于判定：转发给后端的仍是原始路径（否则 /api/free 会 404）。"""
    seen: list[str] = []

    arb, _ = make_arb(cfg)
    set_owner(arb, "image")
    app = create_proxy_app(_deps(cfg, arb, _json_response({"prompt_id": "p1"}), seen), "image")

    assert _call(app, "POST", "/api/prompt", {"1": {"class_type": "KSampler"}}).status_code == 200
    assert seen == ["/api/prompt"]


def test_websocket_does_not_switch_owner(cfg):
    """打开 WebUI（连 /ws）不得改变占用者：切换只由生成请求触发。"""
    from starlette.testclient import TestClient

    arb, _ = make_arb(cfg)
    set_owner(arb, "video")
    app = create_proxy_app(_deps(cfg, arb, _json_response({})), "image")

    client = TestClient(app)
    try:
        with client.websocket_connect("/ws"):
            pass
    except Exception:  # noqa: BLE001  后端不可达或未装 websockets 时 handler 会关连接
        pass

    assert arb.owner_category == "video"
    assert arb.owner_backend == "comfy"
