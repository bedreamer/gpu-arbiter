"""auto_unload 开关在 core.py 的接线行为（brief「行为语义」1-5）。

不连真实后端 / 不碰 GPU：后端用 conftest 的 FakeBackend（记录 release / free 次数），
_wait_vram 用 WaitVramSpy 包装（need_free_mib=0 时原实现立即返回，不会去调 nvidia-smi）。

守的几条：
- 关掉某场景 → 跳过卸载，但**仍要** _wait_vram（显存不够就等到超时 503 是预期行为）
- 跳过卸载不得把 released 置 True（它参与失败时的 keep_src 判定，不能谎报空闲）
- 手动 unload_all() 不受任何开关影响
- 类别覆盖 > 全局 > enabled 总闸
"""

from __future__ import annotations

import asyncio
import time

import pytest
from conftest import make_arb, set_owner

from arbiter.core import SwitchError


class WaitVramSpy:
    """_wait_vram 替身：记录被调用的类别与调用瞬间的 owner。

    断言「跳过卸载后仍然等显存」不能只看有没有抛错 —— need_free_mib 被 make_arb 置 0
    时原实现会立即返回，所以必须记录调用本身。
    """

    def __init__(self, arb) -> None:
        self.arb = arb
        self.calls: list[str] = []
        self.owner_at_call: list[str | None] = []
        self._orig = arb._wait_vram
        arb._wait_vram = self  # type: ignore[method-assign]

    async def __call__(self, category: str) -> None:
        self.calls.append(category)
        self.owner_at_call.append(self.arb.owner_category)
        await self._orig(category)


def _make_idle(cfg, arb, owner: str, sec: int = 5) -> None:
    """把 owner 摆成「已空闲超过阈值」：idle_unload_s 生效且 last_used 足够旧。"""
    cfg.patch({"idle_unload_s": {owner: sec}})
    set_owner(arb, owner)
    arb.last_used[owner] = time.time() - sec - 60


# --------------------------------------------------------------- 跨后端切换 switch_cross
def test_switch_cross_off_skips_release_but_still_waits_vram(cfg):
    """switch_cross=False：跨后端切换不卸载其他后端，但仍 _set_owner(None) + _wait_vram。"""
    cfg.patch({"auto_unload": {"switch_cross": False}})
    arb, fakes = make_arb(cfg)
    set_owner(arb, "llm")
    spy = WaitVramSpy(arb)

    asyncio.run(arb.switch_to("image"))

    assert arb.owner_category == "image"
    assert arb.owner_backend == "comfy"
    assert fakes["strata"].released == 0        # 跳过卸载
    assert fakes["comfy"].released == 0
    assert fakes["tela"].released == 0
    assert spy.calls == ["image"]               # 仍然等显存
    assert spy.owner_at_call == [None]          # 等之前先让出占用者
    assert arb.metrics["switches_total"] == 1


def test_switch_cross_off_failure_keeps_owner(cfg):
    """跳过卸载时 released 必须保持 False：切换失败不能谎报空闲（keep_src 判定）。"""
    cfg.patch({"auto_unload": {"switch_cross": False}})
    arb, fakes = make_arb(cfg, healthy=False)
    set_owner(arb, "llm")

    with pytest.raises(SwitchError):
        asyncio.run(arb.switch_to("image"))

    assert fakes["strata"].released == 0
    assert arb.owner_category == "llm"          # 没卸载过 → 占用者仍在
    assert arb.owner_backend == "strata"
    assert arb.metrics["switch_failures_total"] == 1


def test_default_cross_switch_releases_other_backends(cfg):
    """默认全开：跨后端切换照旧卸载其他后端（与 test_core 的断言同口径）。"""
    arb, fakes = make_arb(cfg)
    set_owner(arb, "llm")
    spy = WaitVramSpy(arb)

    asyncio.run(arb.switch_to("image"))

    assert arb.owner_category == "image"
    assert arb.owner_backend == "comfy"
    assert fakes["strata"].released == 1        # 其他后端逐个卸
    assert fakes["tela"].released == 1
    assert fakes["comfy"].released == 0         # 目标后端不卸
    assert spy.calls == ["image"]
    assert arb.metrics["switches_total"] == 1


# --------------------------------------------------------------- 同后端换类 switch_same
def test_switch_same_off_skips_free_but_still_waits_vram(cfg):
    """switch_same=False：同后端换类不 free()，但仍等显存。"""
    cfg.patch({"auto_unload": {"switch_same": False}})
    arb, fakes = make_arb(cfg)
    set_owner(arb, "image")
    spy = WaitVramSpy(arb)

    asyncio.run(arb.switch_to("video"))

    assert arb.owner_category == "video"
    assert arb.owner_backend == "comfy"
    assert fakes["comfy"].freed == 0            # 跳过 free
    assert fakes["comfy"].released == 0         # 同后端分支本来就不 release
    assert spy.calls == ["video"]
    assert arb.metrics["switches_total"] == 1


def test_switch_same_off_failure_keeps_owner(cfg):
    """同后端跳过 free 时失败：owner 保持原类别，不能谎报空闲。"""
    cfg.patch({"auto_unload": {"switch_same": False}})
    arb, fakes = make_arb(cfg, healthy=False)
    set_owner(arb, "image")

    with pytest.raises(SwitchError):
        asyncio.run(arb.switch_to("video"))

    assert fakes["comfy"].freed == 0
    assert arb.owner_category == "image"
    assert arb.owner_backend == "comfy"


def test_default_same_switch_frees_once(cfg):
    """默认全开：同后端换类照旧 free() 一次。"""
    arb, fakes = make_arb(cfg)
    set_owner(arb, "image")

    asyncio.run(arb.switch_to("video"))

    assert arb.owner_category == "video"
    assert fakes["comfy"].freed == 1
    assert fakes["comfy"].released == 0
    assert fakes["strata"].released == 0


# --------------------------------------------------------------- enabled 总闸
def test_enabled_false_skips_both_switch_paths(cfg):
    """enabled=False：跨后端与同后端两条自动卸载路径都跳过，但都仍等显存。"""
    cfg.patch({"auto_unload": {"enabled": False}})
    arb, fakes = make_arb(cfg)
    set_owner(arb, "llm")
    spy = WaitVramSpy(arb)

    asyncio.run(arb.switch_to("image"))         # 跨后端
    assert fakes["strata"].released == 0
    assert fakes["tela"].released == 0
    assert arb.owner_category == "image"
    assert spy.calls == ["image"]

    asyncio.run(arb.switch_to("video"))         # 同后端换类
    assert fakes["comfy"].freed == 0
    assert arb.owner_category == "video"
    assert spy.calls == ["image", "video"]


# --------------------------------------------------------------- 类别覆盖
def test_category_override_switch_same_skips_free_only_for_that_category(cfg):
    """categories.video.switch_same=False：只有 video 当 target 时跳过 free。"""
    cfg.patch({"auto_unload": {"categories": {"video": {"switch_same": False}}}})
    arb, fakes = make_arb(cfg)
    set_owner(arb, "image")

    asyncio.run(arb.switch_to("video"))         # target=video → 覆盖为 False
    assert arb.owner_category == "video"
    assert fakes["comfy"].freed == 0

    asyncio.run(arb.switch_to("audio"))         # target=audio → 没覆盖，继承全局 True
    assert arb.owner_category == "audio"
    assert fakes["comfy"].freed == 1


def test_category_override_switch_cross_skips_release_for_that_target(cfg):
    """categories.image.switch_cross=False：只有切到 image 时跳过卸载其他后端。"""
    cfg.patch({"auto_unload": {"categories": {"image": {"switch_cross": False}}}})
    arb, fakes = make_arb(cfg)
    set_owner(arb, "llm")
    spy = WaitVramSpy(arb)

    asyncio.run(arb.switch_to("image"))
    assert arb.owner_category == "image"
    assert fakes["strata"].released == 0
    assert fakes["tela"].released == 0
    assert spy.calls == ["image"]

    asyncio.run(arb.switch_to("llm"))           # target=llm 没覆盖 → 继承全局 True
    assert arb.owner_category == "llm"
    assert fakes["comfy"].released == 1
    assert fakes["tela"].released == 1


# --------------------------------------------------------------- 空闲卸载 idle
def test_idle_once_unloads_when_idle_enabled(cfg):
    """对照：默认全开且 owner 已空闲超阈值 → 卸载 owner 的后端并清空占用者。"""
    arb, fakes = make_arb(cfg)
    _make_idle(cfg, arb, "image")

    asyncio.run(arb._idle_once())               # noqa: SLF001

    assert fakes["comfy"].released == 1
    assert arb.owner_category is None


def test_idle_once_returns_when_enabled_false(cfg):
    """enabled=False：_idle_once 直接 return，不调 _release_backend。"""
    cfg.patch({"auto_unload": {"enabled": False}})
    arb, fakes = make_arb(cfg)
    _make_idle(cfg, arb, "image")

    asyncio.run(arb._idle_once())               # noqa: SLF001

    assert fakes["comfy"].released == 0
    assert arb.owner_category == "image"


def test_idle_once_returns_when_idle_switch_off(cfg):
    """全局 auto_unload.idle=False：即使 idle_unload_s>0 且已空闲也不卸载。"""
    cfg.patch({"auto_unload": {"idle": False}})
    arb, fakes = make_arb(cfg)
    _make_idle(cfg, arb, "image")

    asyncio.run(arb._idle_once())               # noqa: SLF001

    assert fakes["comfy"].released == 0
    assert arb.owner_category == "image"


def test_idle_once_category_override_uses_owner_category(cfg):
    """categories.image.idle=False：只有 owner=image 时跳过；owner=video 照旧卸载。"""
    cfg.patch({"auto_unload": {"categories": {"image": {"idle": False}}}})
    arb, fakes = make_arb(cfg)

    _make_idle(cfg, arb, "image")
    asyncio.run(arb._idle_once())               # noqa: SLF001
    assert fakes["comfy"].released == 0
    assert arb.owner_category == "image"

    _make_idle(cfg, arb, "video")               # 同后端另一类别，没覆盖
    asyncio.run(arb._idle_once())               # noqa: SLF001
    assert fakes["comfy"].released == 1
    assert arb.owner_category is None


def test_idle_unload_s_zero_still_disables(cfg):
    """idle 开关开着，但 idle_unload_s=0（默认）→ 仍然不卸载。"""
    arb, fakes = make_arb(cfg)
    set_owner(arb, "image")
    arb.last_used["image"] = time.time() - 100
    assert cfg["idle_unload_s"].get("image", 0) == 0

    asyncio.run(arb._idle_once())               # noqa: SLF001

    assert fakes["comfy"].released == 0
    assert arb.owner_category == "image"


# --------------------------------------------------------------- 手动卸载
def test_unload_all_runs_even_when_enabled_false(cfg):
    """手动 unload_all() 不受 enabled 总闸影响：关掉自动卸载不能把显存锁死。"""
    cfg.patch({"auto_unload": {"enabled": False}})
    arb, fakes = make_arb(cfg)
    set_owner(arb, "image")

    asyncio.run(arb.unload_all())

    assert fakes["comfy"].released == 1
    assert fakes["strata"].released == 1
    assert fakes["tela"].released == 1
    assert arb.owner_category is None
    assert arb.owner_backend is None


def test_unload_all_runs_with_all_scene_switches_off(cfg):
    """三个场景开关全关（enabled 仍为 True）时，手动卸载照样执行。"""
    cfg.patch({"auto_unload": {"switch_cross": False, "switch_same": False, "idle": False}})
    arb, fakes = make_arb(cfg)
    set_owner(arb, "llm")

    asyncio.run(arb.unload_all())

    assert fakes["comfy"].released == 1
    assert fakes["strata"].released == 1
    assert fakes["tela"].released == 1
    assert arb.owner_category is None
