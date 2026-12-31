"""``GET /api/vram``：显存明细 + 进程表（第十轮契约）。

只测端点契约：monkeypatch ``snapshot_all`` 返回固定 dict → 200 且 JSON 原样回；
``detail`` / ``processes`` 为 None 时仍 200（不 500）；GET 不需要请求体、POST 不接受（405）。
不跑 nvidia-smi、不碰 GPU。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from conftest import make_arb

import arbiter.api as api_mod
import arbiter.vram as vram_mod
from arbiter.api import Deps, create_admin_app
from arbiter.detect import PromptSticky

BASE = "http://127.0.0.1:18099"

SNAPSHOT = {
    "ok": True,
    "gpu": 0,
    "detail": {
        "index": 0,
        "name": "NVIDIA GeForce RTX 4080 SUPER",
        "driver": "610.88",
        "total_mib": 16376,
        "used_mib": 1095,
        "free_mib": 14953,
        "util_pct": 0,
        "temp_c": 44,
        "fan_pct": 0,
        "power_w": 10.43,
        "power_limit_w": 320.0,
    },
    "processes": [
        {"pid": 5348, "name": "C:\\...\\tela.exe", "short": "tela.exe",
         "type": "C", "used_mib": None},
        {"pid": 2084, "name": "C:\\...\\git-credential-manager.exe",
         "short": "git-credential-manager.exe", "type": "C+G", "used_mib": None},
    ],
    "per_process_memory": False,
    "ts": 1735600000.0,
}


def _app(cfg):
    arb, _ = make_arb(cfg)
    deps = Deps(cfg=cfg, arb=arb, bus=arb.bus, vram=arb.vram, client=arb.client,
                stats=arb.stats, sticky=PromptSticky(ttl_s=60, max_items=4), runtime=None)
    return create_admin_app(deps)


def _call(app, method: str, path: str, body: dict | None = None) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            return await client.request(method, path, json=body)

    return asyncio.run(run())


def _patch_snapshot(monkeypatch, result: dict) -> list[int]:
    """把 snapshot_all 换成固定返回值，并记录被调用时的 gpu 参数。

    api.py 可能 ``from .vram import snapshot_all``（模块级别名）也可能走
    ``vram.snapshot_all(...)``：两种导入方式都打上补丁，不依赖实现选哪种。
    """
    calls: list[int] = []

    def fake(gpu: int = 0) -> dict:
        calls.append(gpu)
        return result

    monkeypatch.setattr(vram_mod, "snapshot_all", fake)
    if hasattr(api_mod, "snapshot_all"):
        monkeypatch.setattr(api_mod, "snapshot_all", fake)
    return calls


# --------------------------------------------------------------------------- 200 原样回
def test_vram_endpoint_returns_snapshot_as_is(cfg, monkeypatch):
    """GET /api/vram → 200，JSON 就是 snapshot_all 的返回值（原样，不增删字段）。"""
    app = _app(cfg)
    calls = _patch_snapshot(monkeypatch, SNAPSHOT)

    resp = _call(app, "GET", "/api/vram")

    assert resp.status_code == 200
    assert resp.json() == SNAPSHOT
    assert calls == [0]                      # 没配 gpu 键 → 默认 0


def test_vram_endpoint_passes_configured_gpu(cfg, monkeypatch):
    """配置里有 gpu 键时按它查（多卡机器指到第 2 张卡）。"""
    cfg.data["gpu"] = 1
    app = _app(cfg)
    calls = _patch_snapshot(monkeypatch, SNAPSHOT)

    resp = _call(app, "GET", "/api/vram")

    assert resp.status_code == 200
    assert calls == [1]


@pytest.mark.parametrize("detail,processes", [
    (None, None),          # 探不到卡 / 没有 nvidia-smi：两个都 None
    (None, []),            # 没有明细但确认没进程
    (SNAPSHOT["detail"], None),   # 有明细但进程表拿不到
])
def test_vram_endpoint_tolerates_missing_detail_or_processes(cfg, monkeypatch, detail, processes):
    """detail / processes 为 None 时仍 200（控制台自己渲染「不可用」），绝不 500。"""
    app = _app(cfg)
    result = {
        "ok": detail is not None,
        "gpu": 0,
        "detail": detail,
        "processes": processes,
        "per_process_memory": False,
        "ts": 1735600000.0,
    }
    _patch_snapshot(monkeypatch, result)

    resp = _call(app, "GET", "/api/vram")

    assert resp.status_code == 200
    assert resp.json() == result


# --------------------------------------------------------------------------- 方法与请求体
def test_vram_endpoint_needs_no_body_and_rejects_post(cfg, monkeypatch):
    """GET 不带任何参数/请求体也 200；POST 不被接受（405 Method Not Allowed）。"""
    app = _app(cfg)
    _patch_snapshot(monkeypatch, SNAPSHOT)

    got = _call(app, "GET", "/api/vram")
    assert got.status_code == 200

    posted = _call(app, "POST", "/api/vram")
    assert posted.status_code == 405

    posted_body = _call(app, "POST", "/api/vram", {"gpu": 0})
    assert posted_body.status_code == 405
