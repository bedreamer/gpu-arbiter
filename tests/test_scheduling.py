"""调度与切换矩阵（§5 / §7 / §15）：类别互斥、攒批、优先级、防饿死、背压。

全部用 FakeBackend 替身：真实的跨后端切换要 20–90s 并会动 GPU，
这里只验证「该不该切、切的时候调了哪个动作」。
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest
from conftest import enqueue, make_arb, scheduler, set_owner

from arbiter.core import SwitchError


# --------------------------------------------------------------------------- 切换矩阵
def test_switch_matrix_llm_to_image_is_cross_backend(cfg):
    """llm(strata) -> image(comfy)：卸载对方进程，一次 release。"""
    arb, fakes = make_arb(cfg)
    set_owner(arb, "llm")
    asyncio.run(arb.switch_to("image"))

    assert fakes["strata"].released == 1
    assert fakes["comfy"].released == 0
    assert fakes["comfy"].freed == 0          # 跨后端不走 free
    assert arb.owner_category == "image"
    assert arb.owner_backend == "comfy"
    record = arb.history[-1]
    assert record.kind == "cross"
    assert (record.src, record.dst) == ("llm", "image")


def test_switch_matrix_image_to_audio_is_same_backend(cfg):
    """image -> audio 同属 comfy：只 POST /api/free，绝不卸载进程（§5）。"""
    arb, fakes = make_arb(cfg)
    set_owner(arb, "image")
    asyncio.run(arb.switch_to("audio"))

    assert fakes["comfy"].freed == 1
    assert fakes["comfy"].released == 0
    assert fakes["strata"].released == 0
    assert arb.owner_category == "audio"
    assert arb.owner_backend == "comfy"       # 后端没变
    record = arb.history[-1]
    assert record.kind == "same"
    sw = arb.stats.snapshot()["switches"]
    assert sw["by_kind"]["same"]["ok"] == 1
    assert sw["by_kind"]["cross"]["ok"] == 0


# --------------------------------------------------------------------------- pick_candidate
def test_pick_candidate_prefers_ripe_batch(cfg):
    """攒批优先于优先级：image 攒够 batch_min 就上，哪怕 llm 优先级更高。"""
    arb, _ = make_arb(cfg)
    cfg["switch"].update({"batch_min": 3, "batch_window_s": 0, "cooldown_s": 0,
                          "starvation_s": 0})
    enqueue(arb, "image", 3)
    enqueue(arb, "llm", 1)
    assert arb.pick_candidate() == "image"


def test_pick_candidate_picks_head_waiting_past_window(cfg):
    """队头等超 batch_window_s：即使队列短、优先级低也要选中，避免长尾饿死。"""
    arb, _ = make_arb(cfg)
    cfg["switch"].update({"batch_min": 0, "batch_window_s": 5, "cooldown_s": 0,
                          "starvation_s": 0})
    enqueue(arb, "audio", 1, age_s=10)
    enqueue(arb, "image", 2)
    assert arb.pick_candidate() == "audio"


def test_pick_candidate_uses_priority_when_no_other_rule(cfg):
    arb, _ = make_arb(cfg)
    cfg["switch"].update({"batch_min": 3, "batch_window_s": 5, "cooldown_s": 0,
                          "starvation_s": 0})
    enqueue(arb, "audio", 1)
    enqueue(arb, "video", 1)
    enqueue(arb, "image", 1)
    assert arb.pick_candidate() == "image"    # 80 > 60 > 40


def test_pick_candidate_starvation_forces_low_priority(cfg):
    """audio 等超 starvation_s 就强制上，不能因为 image 一直更优先而被无限推后。"""
    arb, _ = make_arb(cfg)
    cfg["switch"].update({"batch_min": 0, "batch_window_s": 0, "cooldown_s": 0,
                          "starvation_s": 120})
    enqueue(arb, "audio", 1, age_s=200)
    enqueue(arb, "image", 1)
    assert arb.pick_candidate() == "audio"


def test_pick_candidate_starvation_beats_cooldown(cfg):
    """防饿死是硬保证：冷却期内也要上（回归：曾因冷却分支提前 return None 而失效）。"""
    arb, _ = make_arb(cfg)
    cfg["switch"].update({"batch_min": 0, "batch_window_s": 0, "cooldown_s": 900,
                          "starvation_s": 120})
    set_owner(arb, "llm")                      # 优先级 100，刚切过 → 冷却中
    arb.last_switch_at = time.time()

    enqueue(arb, "audio", 1, age_s=5)          # 没等够，冷却期该拦住它
    assert arb.pick_candidate() is None

    arb.queues["audio"].waiting.clear()
    enqueue(arb, "audio", 1, age_s=200)        # 等超 starvation_s
    assert arb.pick_candidate() == "audio"     # 再低的优先级也必须上


def test_pick_candidate_respects_cooldown_but_higher_priority_passes(cfg):
    """冷却期内不切；但候选优先级高于当前 owner 时可以越过（§7.3 第 1 条）。"""
    arb, _ = make_arb(cfg)
    cfg["switch"].update({"batch_min": 0, "batch_window_s": 0, "cooldown_s": 30,
                          "starvation_s": 0})
    set_owner(arb, "image")
    arb.last_switch_at = time.time()

    enqueue(arb, "audio", 1)                  # 40 < image 的 80：冷却期内不让
    assert arb.pick_candidate() is None

    enqueue(arb, "llm", 1)                    # 100 > 80：更高优先级可越过冷却
    assert arb.pick_candidate() == "llm"


# --------------------------------------------------------------------------- 背压与放行
def test_acquire_queue_timeout_raises_503(cfg):
    """调度器没在跑 = 永远轮不到：排队超时必须是 503 + Retry-After，不是挂死。"""
    cfg["switch"]["queue_timeout_s"] = 0.05
    arb, _ = make_arb(cfg)
    with pytest.raises(SwitchError) as exc:
        asyncio.run(arb.acquire("image"))
    assert exc.value.code == 503
    assert exc.value.retry > 0
    assert len(arb.queues["image"].waiting) == 0     # 超时的等待者已被摘掉


def test_acquire_queue_full_raises_429(cfg):
    """队列满立刻 429：无限堆积会把内存吃光（§7.5）。"""
    cfg["categories"]["image"]["max_queue"] = 1
    arb, _ = make_arb(cfg)

    async def scenario():
        first = asyncio.create_task(arb.acquire("image"))
        try:
            await asyncio.sleep(0.01)                # 让它进队
            assert len(arb.queues["image"].waiting) == 1
            with pytest.raises(SwitchError) as exc:
                await arb.acquire("image")
            assert exc.value.code == 429
            assert len(arb.queues["image"].waiting) == 1   # 被拒的那个没进队
        finally:
            first.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await first

    asyncio.run(scenario())


def test_acquire_release_then_exit_zeroes_inflight(cfg):
    """调度器放行 → 拿到 Ticket → exit 后 inflight 归零，批次大小被记下。"""
    arb, _ = make_arb(cfg)

    async def scenario():
        async with scheduler(arb):
            ticket = await asyncio.wait_for(arb.acquire("image"), timeout=5)
            assert ticket.category == "image"
            assert ticket.queued_s >= 0
            assert arb.owner_category == "image"
            assert arb.queues["image"].inflight == 1

            arb.exit("image", ticket.started, 200)
            assert arb.queues["image"].inflight == 0
            assert len(arb.queues["image"].waiting) == 0
            assert arb.queues["image"].served_total == 1
            assert list(arb.queues["image"].last_batches) == [1]

    asyncio.run(scenario())


def test_repeated_same_category_switches_only_once(cfg):
    """§15-1：连续 3 个 image 请求只切 1 次，后 2 个走快路径直接放行。"""
    arb, fakes = make_arb(cfg)

    async def scenario():
        async with scheduler(arb):
            for _ in range(3):
                ticket = await asyncio.wait_for(arb.acquire("image"), timeout=5)
                assert ticket.category == "image"
                arb.exit("image", ticket.started, 200)

    asyncio.run(scenario())
    assert arb.metrics["switches_total"] == 1
    assert fakes["strata"].released == 1        # 只有首请求卸了 strata
    assert arb.stats.snapshot()["requests"]["image"]["ok"] == 3


def test_backlog_of_ten_switches_once(cfg):
    """§15-5：audio 积压 10 个只切 1 次，靠 max_inflight 分批放行把代价摊薄。"""
    arb, _ = make_arb(cfg)

    async def scenario():
        async with scheduler(arb):
            tasks = [asyncio.create_task(arb.acquire("audio")) for _ in range(10)]
            served = 0
            try:
                # 一次可能放行多个（max_inflight），所以按 tasks 是否清空循环，不能固定 10 次
                while tasks:
                    done, _ = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED, timeout=5)
                    assert done, "排队请求没有在 5s 内被放行"
                    for task in done:
                        tasks.remove(task)
                        arb.exit("audio", task.result().started, 200)
                        served += 1
                assert served == 10
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())
    assert arb.metrics["switches_total"] == 1
    assert arb.stats.snapshot()["requests"]["audio"]["ok"] == 10
    assert len(arb.queues["audio"].waiting) == 0


# --------------------------------------------------------------------------- Prometheus
def test_prometheus_exposes_category_metrics(cfg):
    """§10.2 的四个新指标必须出现，控制台与告警都按指标名取数。"""
    arb, _ = make_arb(cfg)
    set_owner(arb, "audio")
    arb.note_detect("audio", "sniff", "pid-1")

    text = arb.prometheus()
    for needle in ("arbiter_owner_category{", "arbiter_category_queue_len{",
                   "arbiter_detect_total{", "arbiter_batch_size{"):
        assert needle in text
    assert 'arbiter_owner_category{category="audio"} 1' in text
    assert 'arbiter_detect_total{category="audio",source="sniff"} 1' in text
