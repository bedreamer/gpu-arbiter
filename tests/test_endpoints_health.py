"""端点发布与 /health ``loaded`` 的用例。

两块都是「应用侧要看的事实」，很容易悄悄退化：

* ``/health`` 里的 ``loaded`` 说明后端到底占不占显存（Strata 永远回 200）；
* ``/__arbiter/endpoints`` 让应用能自己发现四类地址，不必知道端口约定。
"""

from __future__ import annotations

import asyncio

import httpx
from conftest import make_arb

from arbiter import __version__
from arbiter.api import Deps, create_admin_app, create_proxy_app
from arbiter.core import Backend
from arbiter.detect import PromptSticky
from arbiter.netinfo import endpoints_payload


def _backend(cfg, response: httpx.Response) -> Backend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response))
    return Backend("strata", cfg, client)


def test_probe_reads_loaded_and_model(cfg):
    body = {"status": "ok", "loaded": False, "model": "qwen4-35b", "service": "strata"}
    probe = asyncio.run(_backend(cfg, httpx.Response(200, json=body)).probe())

    assert probe["ok"] is True
    assert probe["loaded"] is False          # 200 但没加载：显存其实是空的
    assert probe["model"] == "qwen4-35b"


def test_probe_without_loaded_field(cfg):
    """ComfyUI 的 /system_stats 不报 loaded：要如实留 None，不能编成 False。"""
    probe = asyncio.run(_backend(cfg, httpx.Response(200, json={"system": {}})).probe())

    assert probe["ok"] is True
    assert probe["loaded"] is None


def test_probe_tolerates_non_json_body(cfg):
    probe = asyncio.run(_backend(cfg, httpx.Response(200, text="pong")).probe())

    assert probe["ok"] is True
    assert probe["loaded"] is None


def test_adopt_loaded_backend_claims_owner(cfg):
    arb, fakes = make_arb(cfg)
    fakes["strata"].last_probe = {"ok": True, "loaded": True, "model": "qwen4"}

    assert arb._adopt_loaded_backend() == "llm"       # noqa: SLF001
    assert arb.owner_category == "llm"
    assert arb.owner_backend == "strata"


def test_adopt_skips_when_not_loaded_or_owner_exists(cfg):
    arb, fakes = make_arb(cfg)
    fakes["strata"].last_probe = {"ok": True, "loaded": False}
    assert arb._adopt_loaded_backend() is None        # noqa: SLF001
    assert arb.owner_category is None

    fakes["strata"].last_probe = {"ok": True, "loaded": True}
    arb._set_owner("image")                           # noqa: SLF001
    assert arb._adopt_loaded_backend() is None        # noqa: SLF001
    assert arb.owner_category == "image"              # 不抢已有占用者


def test_reconcile_publishes_owner_adopt(cfg):
    arb, fakes = make_arb(cfg)
    bus = arb.bus
    queue = bus.subscribe()
    fakes["strata"].last_probe = {"ok": True, "loaded": True}

    arb._reconcile_owner()                            # noqa: SLF001

    event = queue.get_nowait()
    assert event["kind"] == "owner_adopt"
    assert event["category"] == "llm"


def test_endpoints_payload_flat_and_structured(cfg):
    payload = endpoints_payload(cfg)

    # 扁平部分与旧 build_endpoints 一致：老客户端/老前端零改动
    assert set(payload) >= {"admin", "llm", "image", "video", "audio"}
    assert all(url.startswith("http://127.0.0.1:") for url in payload["image"])

    cats = payload["categories"]
    assert list(cats) == cfg.enabled_categories
    assert cats["llm"]["backend"] == "strata"
    assert cats["image"]["sniff"] is True
    assert cats["audio"]["port"] == cfg.port("audio")
    assert cats["audio"]["urls"] == payload["audio"]


def test_proxy_port_serves_endpoints_without_auth(cfg):
    """代理口要能直接回答四类地址：路由必须注册在兜底代理之前。"""
    arb, _ = make_arb(cfg)
    deps = Deps(cfg=cfg, arb=arb, bus=arb.bus, vram=arb.vram, client=arb.client,
                stats=arb.stats, sticky=PromptSticky(ttl_s=60, max_items=4))
    app = create_proxy_app(deps, "image")

    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://127.0.0.1:18088") as client:
            return await client.get("/__arbiter/endpoints")

    resp = asyncio.run(call())
    assert resp.status_code == 200
    body = resp.json()
    assert body["categories"]["video"]["port"] == cfg.port("video")
    # 走的是本地路由，没有触发 acquire（否则会去切换/排队）
    assert arb.inflight == {name: 0 for name in cfg.enabled_categories}


def test_admin_index_and_static_are_not_stale_cached(cfg):
    """静态资源必须每次回源校验，且资源 URL 带版本号。

    默认不设 Cache-Control 时浏览器按 Last-Modified 做启发式缓存：升级后还在跑旧
    app.js，界面上就会「少了一个类别」（实测踩过）。
    """
    arb, _ = make_arb(cfg)
    deps = Deps(cfg=cfg, arb=arb, bus=arb.bus, vram=arb.vram, client=arb.client,
                stats=arb.stats, sticky=PromptSticky(ttl_s=60, max_items=4))
    app = create_admin_app(deps)

    async def call(path: str) -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://127.0.0.1:18099") as client:
            return await client.get(path)

    page = asyncio.run(call("/"))
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-cache"
    assert f"/static/app.js?v={__version__}" in page.text
    assert f"/static/style.css?v={__version__}" in page.text
    assert f"/static/tables.js?v={__version__}" in page.text
    assert f"/static/ui.js?v={__version__}" in page.text
    assert f"/static/services.js?v={__version__}" in page.text
    assert f"/static/onboarding.js?v={__version__}" in page.text
    assert f"/static/vram.js?v={__version__}" in page.text

    asset = asyncio.run(call("/static/app.js"))
    assert asset.status_code == 200
    assert asset.headers["cache-control"] == "no-cache"
    assert "music" in asset.text          # 新前端必须带着第五个类别
