"""测试共用夹具与替身：不依赖真实 GPU、不依赖真实后端进程。

为什么单独抽出来：v0.3 的用例分散到 ``test_core`` / ``test_scheduling`` /
``test_detect`` 三个文件，三处都需要同一份 Config 夹具与 FakeBackend。
复制三份的话，改一处漏两处（比如给 Backend 加 ``free()``）就会让一半用例假绿。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from arbiter.config import LEGACY_BACKENDS, LEGACY_CATEGORIES, LEGACY_LISTEN_PORTS, Config
from arbiter.core import Arbiter, EventBus, SwitchError
from arbiter.vram import VramMonitor

# v1.4 起 DEFAULTS 是「空中台」（0 服务，靠「添加服务」创建）；下面这套旧默认拓扑是
# 既有 200+ 条用例的共同前提（3 后端 / 5 类别 / 18080-18088-18081-18082-18084）。
# 唯一出处是 config.LEGACY_*（v0.2 旧配置推导也用它们），不在测试里另拄一份。
_LEGACY_TOPOLOGY = {
    "backends": LEGACY_BACKENDS,
    "categories": LEGACY_CATEGORIES,
    "listen": {"categories": dict(LEGACY_LISTEN_PORTS)},
}


@pytest.fixture()
def cfg(tmp_path):
    """旧默认拓扑配置（3 后端 / 5 类别全启用）。空配置 = 0 服务，见 test_services_api。"""
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_LEGACY_TOPOLOGY), encoding="utf-8")
    return Config(path)


class FakeBackend:
    """后端替身：只记录 release/free 调用次数，probe 永远健康。

    真实后端会连 GPU 并触发 20–90s 的进程卸载，单测里必须换掉。
    两个动作的语义不能混（§5）：
    ``release`` = 跨后端切走（卸进程）；``free`` = 同后端换类（只放显存）。
    """

    def __init__(self, name: str, healthy: bool = True):
        self.name = name
        self.healthy = healthy
        self.released = 0
        self.freed = 0
        self.label = name.upper()
        self.base = f"http://{name}.test"
        self.last_probe: dict | None = None

    async def probe(self, timeout: float = 5.0) -> dict:
        self.last_probe = {"ok": self.healthy, "detail": "fake", "latency_ms": 0.1, "at": 0.0}
        return self.last_probe

    async def wait_healthy(self, timeout: float) -> None:
        if not self.healthy:
            raise SwitchError(503, f"{self.name} 不可用", retry=20)

    async def release(self, drain_timeout: float) -> None:
        self.released += 1

    async def free(self, drain_timeout: float) -> None:
        self.freed += 1

    def describe(self, inflight: int, last_used: float) -> dict:
        return {"name": self.name, "label": self.label, "base": self.base,
                "need_free_mib": 0, "gpu": 0, "inflight": inflight,
                "last_used": last_used, "last_probe": self.last_probe}


def make_arb(cfg, healthy: bool = True) -> tuple[Arbiter, dict[str, FakeBackend]]:
    """造一个全替身的 Arbiter：不启调度协程、不启显存采样。

    ``need_free_mib`` 一律置 0：否则 ``_wait_vram`` 会去调 nvidia-smi，
    在没显卡的机器上要白等一个 ``vram_timeout_s``。
    """
    client = httpx.AsyncClient()
    arb = Arbiter(cfg, EventBus(), VramMonitor(interval=999), client)
    fakes = {n: FakeBackend(n, healthy) for n in cfg.backends}
    arb.backends = fakes  # type: ignore[assignment]
    for name in cfg.backends:
        cfg.backend(name)["need_free_mib"] = 0
    for name in cfg.categories:
        cfg.category(name)["need_free_mib"] = 0
    return arb, fakes


def set_owner(arb: Arbiter, category: str | None) -> None:
    """把占用者摆到指定类别。

    必须走 Arbiter 自己的入口：``owner_category`` 与 ``owner_backend`` 是成对的
    不变式（§3），手工分别赋值很容易造出「类别 llm 但后端 comfy」的非法状态。
    """
    arb._set_owner(category)  # noqa: SLF001


class _PendingFut:
    """未完成的 future 替身：策略判定只看 ``done()``，不会真的放行。"""

    def done(self) -> bool:
        return False


def enqueue(arb: Arbiter, category: str, count: int = 1, age_s: float = 0.0) -> None:
    """往某类队列塞假等待者（不 await），用于调度策略的纯判定测试。

    ``age_s`` 直接回拨入队时间，这样测「队头等超 batch_window_s」不用真 sleep。
    """
    q = arb.queues[category]
    for _ in range(count):
        q.waiting.append(SimpleNamespace(fut=_PendingFut(), enqueued_at=time.time() - age_s))


@contextlib.asynccontextmanager
async def scheduler(arb: Arbiter):
    """临时起一个调度协程，退出时取消干净。

    不清理会留下 pending task：asyncio.run 关循环时报 "Task was destroyed but it
    is pending"，而且下一个用例可能拿到脏状态。
    """
    task = asyncio.create_task(arb.scheduler_loop())
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
