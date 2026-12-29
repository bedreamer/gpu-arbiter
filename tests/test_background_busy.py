"""「inflight 归零 ≠ 显卡空闲」的回归用例。

背景（2026-12-24 实测）：视频生成切到 ComfyUI 后总是超时。ComfyUI 的 ``/prompt``
0.2s 就返回 prompt_id，生成在它自己的队列里跑 20+ 分钟，而 arbiter 的 ``inflight``
只覆盖 HTTP 请求寿命，于是出现三条连锁故障：

1. ``_comfy_idle`` 探针读超时被当成「队列空闲」→ 直接 POST ``/api/free``
   把正在生成的视频打断（日志：165 次轮询后一次读超时 → 立刻 free）；
2. ``_schedule_once`` 见 ``inflight == 0`` 就认为 owner 空闲 → 把 GPU 切给别的类别；
3. 切换失败（显存其实没放出来）后把 owner 置 None → 控制台显示「空闲」，
   而 ComfyUI 仍占着显卡（用户看到的现象）。

三条各有一组用例守着：探针失败按忙处理 / 后台有活就别切走 / 显存还被占就别报空闲。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from conftest import enqueue, make_arb, set_owner

from arbiter.api import Deps, _prompt_submitted
from arbiter.core import Backend, SwitchError
from arbiter.detect import PromptSticky


class _ProbeClient:
    """只实现 ``_comfy_idle`` / ``has_pending`` 用到的 ``get()``：永远抛同一个异常。"""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls = 0

    async def get(self, url: str, timeout: float | None = None):  # noqa: ARG002
        self.calls += 1
        raise self.exc


class _QueueClient:
    """返回固定 ``/api/queue`` 快照的客户端替身。"""

    def __init__(self, payload: dict) -> None:
        self.payload = payload

    async def get(self, url: str, timeout: float | None = None):  # noqa: ARG002
        return httpx.Response(200, json=self.payload)


def _no_policy(cfg) -> None:
    """关掉冷却/攒批/防饿死，让调度判定只看「owner 忙不忙」这一条。"""
    cfg["switch"].update({"batch_min": 0, "batch_window_s": 0,
                          "cooldown_s": 0, "starvation_s": 0})


# --------------------------------------------------------------------------- 探针
def test_comfy_idle_probe_timeout_keeps_waiting(cfg):
    """探针读超时按「忙」处理：等到 deadline 抛 503，绝不 fail-open 去 free。"""
    client = _ProbeClient(httpx.ReadTimeout("read timeout"))
    backend = Backend("comfy", cfg, client)  # type: ignore[arg-type]

    with pytest.raises(SwitchError) as exc:
        asyncio.run(backend._comfy_idle(0.2))  # noqa: SLF001

    assert exc.value.code == 503
    assert "拒绝卸载" in exc.value.msg
    assert client.calls >= 1


def test_comfy_idle_connect_error_returns(cfg):
    """后端根本没起（连不上）→ 立即返回，不白等 drain_timeout。"""
    client = _ProbeClient(httpx.ConnectError("connection refused"))
    backend = Backend("comfy", cfg, client)  # type: ignore[arg-type]

    asyncio.run(backend._comfy_idle(30))  # noqa: SLF001

    assert client.calls == 1


def test_has_pending_reads_comfy_queue(cfg):
    """``has_pending`` 认 ComfyUI 的 queue_running / queue_pending 两个字段。"""
    busy = Backend("comfy", cfg, _QueueClient(  # type: ignore[arg-type]
        {"queue_running": [["1"]], "queue_pending": []}))
    pending = Backend("comfy", cfg, _QueueClient(  # type: ignore[arg-type]
        {"queue_running": [], "queue_pending": [["2"]]}))
    idle = Backend("comfy", cfg, _QueueClient(  # type: ignore[arg-type]
        {"queue_running": [], "queue_pending": []}))

    assert asyncio.run(busy.has_pending()) is True
    assert asyncio.run(pending.has_pending()) is True
    assert asyncio.run(idle.has_pending()) is False


# --------------------------------------------------------------------------- 调度
def test_scheduler_holds_owner_while_backend_busy(cfg):
    """inflight 归零但 ComfyUI 队列还在跑：不切走，等待者留在队里等。"""
    _no_policy(cfg)
    arb, fakes = make_arb(cfg)
    set_owner(arb, "video")

    async def _busy() -> bool:
        return True

    fakes["comfy"].has_pending = _busy          # type: ignore[attr-defined]
    enqueue(arb, "llm", 1)

    asyncio.run(arb._schedule_once())            # noqa: SLF001

    assert arb.owner_category == "video"
    assert fakes["strata"].released == 0
    assert len(arb.queues["llm"].waiting) == 1   # 没被误拒，仍在排队


def test_scheduler_switches_when_backend_reports_idle(cfg):
    """后端队列真空了：照旧切走，不能因为新加的守卫卡死调度。"""
    _no_policy(cfg)
    arb, fakes = make_arb(cfg)
    set_owner(arb, "video")

    async def _idle() -> bool:
        return False

    fakes["comfy"].has_pending = _idle           # type: ignore[attr-defined]

    async def scenario():
        # 等待者用真 future：切走成功后 drain_waiting 会 set_result 放行它
        fut = asyncio.get_running_loop().create_future()
        arb.queues["llm"].waiting.append(
            SimpleNamespace(fut=fut, enqueued_at=time.time()))
        await arb._schedule_once()               # noqa: SLF001
        return fut

    fut = asyncio.run(scenario())

    assert arb.owner_category == "llm"
    assert fakes["comfy"].released == 1
    assert fut.done()                            # 等待者被放行


# --------------------------------------------------------------------------- 占用者
def test_failed_switch_keeps_owner_when_vram_still_busy(cfg):
    """free() 返回 200 但显存没真释放：保持原占用者，不能报「空闲」。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "video")
    arb.vram.latest = {"total_mib": 16384, "used_mib": 9000, "free_mib": 7384}

    async def _boom(_category: str) -> None:
        raise SwitchError(503, "等待显存超时：llm 需要 12000 MiB，当前空闲 7384 MiB")

    arb._wait_vram = _boom                       # type: ignore[method-assign]

    with pytest.raises(SwitchError):
        asyncio.run(arb._switch_locked("llm"))   # noqa: SLF001

    assert arb.owner_category == "video"
    assert arb.owner_backend == "comfy"


def test_failed_switch_clears_owner_when_vram_really_freed(cfg):
    """显存确实空出来了：照旧诚实标记为空闲（旧行为不能被改坏）。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "video")
    arb.vram.latest = {"total_mib": 16384, "used_mib": 200, "free_mib": 16184}

    async def _boom(_category: str) -> None:
        raise SwitchError(503, "llm 不可用（无响应）")

    arb._wait_vram = _boom                       # type: ignore[method-assign]

    with pytest.raises(SwitchError):
        asyncio.run(arb._switch_locked("llm"))   # noqa: SLF001

    assert arb.owner_category is None


# --------------------------------------------------------------------------- 名额归还
def test_prompt_submitted_releases_inflight_on_read_error(cfg):
    """``/prompt`` 响应体读失败也要归还 inflight（video 的 max_inflight=1，漏一次就堵死）。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "video")
    arb.inflight["video"] = 1                    # 模拟 acquire 已占名额

    class _BrokenUpstream:
        status_code = 200
        headers = httpx.Headers({"content-type": "application/json"})

        async def aread(self) -> bytes:
            raise httpx.ReadError("connection reset")

        async def aclose(self) -> None:
            return None

    deps = Deps(cfg=cfg, arb=arb, bus=arb.bus, vram=arb.vram,
                client=httpx.AsyncClient(), stats=arb.stats,
                sticky=PromptSticky(ttl_s=60, max_items=4))

    resp = asyncio.run(_prompt_submitted(
        deps, _BrokenUpstream(), "video", "port", {}, 0.0))  # type: ignore[arg-type]

    assert resp.status_code == 502
    assert arb.inflight["video"] == 0
