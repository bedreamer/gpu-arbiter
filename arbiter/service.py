"""通用「服务（Service）」协议：只要对方提供 ``GET health_path`` + ``POST unload_path`` 就能接入。

一个服务 = 一个 HTTP 端点。本模块是「跟一个服务说话」的唯一实现：探活、判忙、drain
（等它自己空下来）、卸载、轻量释放。core 只持有 :class:`Service`，不认识任何具体服务。

三条纪律：

* **零名字分支**：这里没有（也不许有）任何按后端名字的判断。一个服务会做什么，完全由
  ``backends.<name>`` 的字段声明：

  - 判忙：``busy_fields``（空 = 这个服务不判忙，忙不忙靠卸载时的 409 重试）；
  - 卸载：``unload_path`` + ``unload_body``；
  - 轻量释放：``free_path`` 非空才走它，空则退化为卸载。

* **不 import ``arbiter.core``**：core 要 ``from .service import Service``，反过来 import 会循环。
* **卸载不致命**：请求异常 / 4xx 只记日志、不抛 —— 切换卡死在卸载上比漏卸一次更糟。
  唯一会抛的是 :class:`SwitchError`（drain 到 deadline 仍忙、或卸载被 409 顶到 deadline）。

行为与迁移前的 ``core.Backend`` + ``arbiter.unload`` 逐条等价：注释里那些实测结论
（探针读超时按忙处理、409 重试到 deadline、404/405 视为已卸载、连不上当已让出）都是
踩过的坑，别顺手改。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:  # 只为类型标注：运行期不 import config，免得再添一层导入耦合
    from .config import Config

log = logging.getLogger("arbiter.service")

__all__ = ["Service", "SwitchError"]


class SwitchError(Exception):
    """切换失败：携带 HTTP 状态码与 Retry-After 秒数。

    定义在 service.py 而不是 core.py：卸载动作要抛它，而 service 不能 import core
    （core 反过来要 ``from .service import Service``，会循环导入）。
    core.py 写 ``from .service import Service, SwitchError`` 再导出后，
    ``arbiter.core.SwitchError`` 的名字与对象身份都不变（api.py 与测试从 core
    导入的写法继续可用）。
    """

    def __init__(self, code: int, msg: str, retry: int = 10):
        self.code, self.msg, self.retry = code, msg, retry
        super().__init__(msg)


def _is_busy_value(value: Any) -> bool:
    """判忙口径：非空（列表 / 字符串 / 对象）、非 0 数字、True → 忙。

    与迁移前等价：ComfyUI 的 ``queue_running`` / ``queue_pending`` 是列表（非空即忙），
    tela 的 ``jobs_in_progress`` / ``jobs_queued`` 是计数（非 0 即忙）。
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, (str, bytes, bytearray, list, tuple, dict, set, frozenset)):
        return len(value) > 0
    return bool(value)


class Service:
    """一个「服务」的客户端：探活 / 判忙 / drain / 卸载 / 轻量释放。

    与迁移前的 ``core.Backend`` + ``arbiter.unload`` 行为等价，唯一的区别是：
    怎么跟这个服务说话由配置声明（``backends.<name>`` 的字段），不再按名字 if/elif。
    """

    def __init__(self, name: str, cfg: Config, client: httpx.AsyncClient):
        self.name = name
        self.cfg = cfg
        self.client = client
        self.last_probe: dict | None = None

    # ---------- 配置视图 ----------
    @property
    def conf(self) -> dict:
        # 每次读最新配置，支持热更新后立即生效
        return self.cfg.backend(self.name)

    @property
    def label(self) -> str:
        return self.conf.get("label") or self.name

    @property
    def base(self) -> str:
        return str(self.conf["base"]).rstrip("/")

    def _health_path(self) -> str:
        return str(self.conf.get("health_path") or "/health")

    def _busy_path(self) -> str:
        # busy_path 留空 = 复用 health_path（tela 的 /health 自带 jobs 计数，不用额外端点）
        return str(self.conf.get("busy_path") or self._health_path())

    def _unload_path(self) -> str:
        return str(self.conf.get("unload_path") or "/unload")

    def _busy_fields(self) -> list[str]:
        """判忙字段（来自配置）；空列表 = 这个服务不判忙。"""
        fields = self.conf.get("busy_fields") or []
        return [f for f in fields if isinstance(f, str) and f]

    # ---------- 健康 ----------
    async def probe(self, timeout: float = 5.0) -> dict:
        """探活。顺手把 /health 里的「占不占显存」抓出来：

        Strata 的 /health 永远回 200，真正说明「占不占显存」的是 ``loaded``
        （false = 模型没加载，显存其实是空的）。只看 HTTP 码会把它当成一直在占着。

        字段名因后端而异：Strata 用 ``loaded``，tela 用 ``vram_loaded``（语义相同：
        true = 显存里还驻着模型）。两个都有时以 ``loaded`` 为准，避免认错。
        """
        t0 = time.perf_counter()
        loaded = None
        model = None
        try:
            r = await self.client.get(self.base + self._health_path(), timeout=timeout)
            ok = r.status_code < 500
            detail = f"HTTP {r.status_code}"
            if ok:
                try:
                    body = r.json()
                except Exception:  # noqa: BLE001  不是 JSON 就是纯探活，不算错
                    body = None
                if isinstance(body, dict):
                    if "loaded" in body:
                        loaded = bool(body.get("loaded"))
                    elif "vram_loaded" in body:
                        # tela 的 /health 用 vram_loaded 自报占不占显存
                        loaded = bool(body.get("vram_loaded"))
                    if isinstance(body.get("model"), str):
                        model = body["model"]
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, str(exc)[:160]
        self.last_probe = {
            "ok": ok, "detail": detail, "loaded": loaded, "model": model,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "at": time.time(),
        }
        return self.last_probe

    async def wait_healthy(self, timeout: float) -> None:
        deadline = time.time() + timeout
        detail = "无响应"
        while time.time() < deadline:
            res = await self.probe()
            if res["ok"]:
                return
            detail = res["detail"]
            await asyncio.sleep(1)
        raise SwitchError(503, f"{self.label} 不可用（{detail}）", retry=20)

    # ---------- 判忙 ----------
    async def _busy_once(self, timeout: float = 5.0) -> bool | None:
        """查一次忙闲。**请求异常向上抛**：drain 要区分「连不上」与「读超时」。

        返回 None = 这个服务不判忙，或判忙复用 health_path 时响应不是 JSON 对象。
        显式配了 busy_path（独立判忙端点）却读不出 JSON 对象 → 抛 ValueError，
        让 drain 按忙处理（迁移前 comfy 就是这样兜底的，放行会打断正在生成的任务）。
        """
        fields = self._busy_fields()
        if not fields:
            return None
        r = await self.client.get(self.base + self._busy_path(), timeout=timeout)
        explicit = bool(self.conf.get("busy_path"))
        try:
            body = r.json()
        except Exception:  # noqa: BLE001  不是 JSON 的响应里没有队列信息
            if explicit:
                # 独立判忙端点回 200 但读不出 JSON（反代错误页 / HTML 500）：
                # 迁移前 comfy 走 r.json() 抛异常 → drain 按忙；这里必须同样按忙，
                # 否则紧接着 POST 卸载会打断正在生成的视频。
                raise ValueError(f"{self.label} 判忙响应不是 JSON") from None
            return None
        if not isinstance(body, dict):
            if explicit:
                raise ValueError(f"{self.label} 判忙响应不是 JSON 对象")
            return None
        return any(_is_busy_value(body.get(field)) for field in fields)

    async def busy(self, timeout: float = 5.0) -> bool | None:
        """服务是否还有「后台在跑」的活（``busy_fields`` 任一字段非空/非 0/True 即忙）。

        这类服务的 ``/prompt`` 0.2s 就返回，生成还在它自己的队列里跑 20+ 分钟 ——
        只看 HTTP inflight 会把「正在生成」误判成「空闲」。

        返回 ``None`` = 判断不了（该服务不判忙 / 探针失败 / 响应不是 JSON 对象），
        调用方按「不忙」处理，由 :meth:`drain` 兜底（那里探针失败按忙处理）。
        """
        try:
            return await self._busy_once(timeout)
        except Exception:  # noqa: BLE001  探针失败一律算「判断不了」
            return None

    async def has_pending(self) -> bool | None:
        """兼容名：等价于 :meth:`busy`（core 的调度器与既有测试都叫它 has_pending）。"""
        return await self.busy()

    async def drain(self, drain_timeout: float) -> None:
        """等这个服务自己空下来（最多 ``drain_timeout`` 秒），空不下来就抛 SwitchError。

        ``busy_fields`` 为空的服务没有判忙口径 → 立即返回（忙不忙交给卸载时的 409 重试）。
        """
        if not self._busy_fields():
            return
        deadline = time.time() + drain_timeout
        while True:
            try:
                state = await self._busy_once(5.0)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                return                       # 服务没起（连不上）→ 无需等待
            except Exception as exc:  # noqa: BLE001
                # 探针读超时 ≠ 队列空闲：视频在跑时 /api/queue 也可能 5s 读不回来。
                # 这里放行会紧接着 POST 卸载，把正在生成的视频打断（实测踩过：
                # 165 次轮询后一次读超时 → 直接 free → 视频停在 85%）。
                log.warning("%s 判忙探针失败（%s），按忙处理继续等", self.label, exc)
                state = True
            if state is not True:
                return
            if time.time() >= deadline:
                raise SwitchError(
                    503, f"{self.label} 仍有任务，拒绝卸载以免打断生成", retry=20
                )
            await asyncio.sleep(1)

    # ---------- 让出显存 ----------
    async def _post_unload(self, path: str, body: dict, drain_timeout: float) -> None:
        """POST 一个卸载端点（unload 与 free 共用同一套状态码语义）。

        2xx → 成功；409 = 还在生成 → 重试到 deadline 再抛 SwitchError；
        404/405 = 这个版本没该端点 → 当作已卸载，不让切换卡死；
        其他 ≥400 与请求异常只记告警 —— 卸载必须幂等且不致命。
        """
        deadline = time.time() + drain_timeout
        while True:
            try:
                r = await self.client.post(self.base + path, json=body, timeout=60)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s 卸载请求失败: %s", self.label, exc)
                return
            if r.status_code < 400:
                log.info("%s 已卸载显存（%s -> HTTP %s）", self.label, path, r.status_code)
                return
            if r.status_code == 409:  # 正在生成
                if time.time() > deadline:
                    raise SwitchError(503, f"{self.label} 仍在生成，无法卸载", retry=15)
                await asyncio.sleep(1)
                continue
            if r.status_code in (404, 405):
                log.info("%s 无 %s（HTTP %s），按已卸载处理", self.label, path, r.status_code)
                return
            log.warning("%s %s -> %s %s", self.label, path, r.status_code, r.text[:160])
            return

    async def unload(self, drain_timeout: float) -> None:
        """POST ``unload_path``（body 取 ``unload_body``）：让服务把显存让出来。"""
        body = self.conf.get("unload_body") or {}
        await self._post_unload(self._unload_path(), body, drain_timeout)

    async def release(self, drain_timeout: float) -> None:
        """进程级卸载：跨服务切换时用，代价 20–90s。= drain + unload。"""
        await self.drain(drain_timeout)
        await self.unload(drain_timeout)

    async def free(self, drain_timeout: float) -> None:
        """只释放显存、保留进程：同服务换类时用，代价 5–15s。= drain + 释放。

        ``free_path`` 非空 → 走轻量释放端点（同 unload 语义，body 取 ``free_body``）；
        为空 → 退化为 :meth:`unload`（这个服务没有「只卸模型、进程常驻」这层语义）。
        """
        await self.drain(drain_timeout)
        path = str(self.conf.get("free_path") or "")
        if not path:
            await self.unload(drain_timeout)
            return
        body = self.conf.get("free_body") or {}
        await self._post_unload(path, body, drain_timeout)

    async def _comfy_idle(self, drain_timeout: float) -> None:
        """兼容入口：旧测试直接调 ``backend._comfy_idle(...)``，等价于 :meth:`drain`。"""
        await self.drain(drain_timeout)

    # ---------- 描述 ----------
    def describe(self, inflight: int, last_used: float) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "base": self.base,
            "need_free_mib": int(self.conf.get("need_free_mib") or 0),
            "gpu": int(self.conf.get("gpu") or 0),
            "inflight": inflight,
            "last_used": last_used,
            "last_probe": self.last_probe,
        }
