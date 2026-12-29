"""仲裁核心：事件总线、后端适配器、类别队列与显存独占状态机。

v1.3 起「后端」这一层收敛成通用「服务（Service，见 arbiter.service）」：

* Category（``llm`` / ``image`` / ``video`` / ``audio``）—— 业务语义、端口、队列、
  并发上限、显存需求、优先级；
* Service（``backends.<name>``）—— 一个 HTTP 端点，只要提供 /health + /unload 就能
  接入；怎么跟它说话全由配置字段声明，core 不认识任何具体服务名。

不变式（所有切换都必须维持）：

  1. 任意时刻只有一个 ``owner_category``，且
     ``owner_backend == categories[owner_category].backend``；
  2. 在途请求数 > 0 时绝不卸载该后端（先 drain 到 0 才动手）；
  3. 卸载动作幂等，且失败不致命（后端没起就当作已让出）；
  4. 任何等待都有上限，超时抛 SwitchError(503 + Retry-After)，绝不无限挂起；
  5. 只有一个调度协程决定「下一个谁上 GPU」（单写者），避免并发切换互相打断。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Config
from .service import Service, SwitchError
from .stats import Stats
from .vram import VramMonitor, query

log = logging.getLogger("arbiter.core")

#: 显存采样里「已被占用」的判定门槛（MiB）。桌面/驱动自身会占几百 MiB，不能按 >0 判；
#: 而一次模型加载至少 7 GiB，1024 足够把「空载」与「有模型驻着」分开。
VRAM_BUSY_MIB = 1024

#: 「后端还有后台任务吗」探针的结果缓存秒数（调度循环 0.2s 一跳，必须限流）。
BUSY_PROBE_TTL_S = 1.0


# SwitchError 的定义在 arbiter/service.py（服务动作要抛它，而 service 不能 import core）。
# 上面的 from .service import SwitchError 把它 re-export 回来，名字与对象身份都不变，
# api.py 与测试的 ``from arbiter.core import SwitchError`` 照旧可用。
#
# 兼容别名：v1.3 起「后端」就是「服务」，Backend 类已并入 Service（实现在 service.py）。
# tests 里的 ``from arbiter.core import Backend`` 与 isinstance/构造写法照旧可用。
Backend = Service


class EventBus:
    """极简发布订阅，供 SSE 使用。慢消费者直接丢事件，不阻塞仲裁。"""

    def __init__(self, maxsize: int = 256):
        self.maxsize = maxsize
        self._subs: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self.maxsize)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, event_kind: str, **data: Any) -> None:
        # 第一个参数叫 event_kind 而不是 kind：事件体里也可能带「切换种类」之类的字段，
        # 同名会让 publish(kind=...) 报 multiple values（踩过）。
        event = {"kind": event_kind, "ts": time.time(), **data}
        for q in list(self._subs):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(event)


@dataclass
class Ticket:
    """一次已获准上 GPU 的凭据：请求结束时凭它归还并发名额。"""

    category: str
    started: float          # time.perf_counter()
    queued_s: float = 0.0   # 在队列里等了多久（秒）


@dataclass(eq=False)
class _Waiter:
    """队列里的一个等待者。eq=False：按对象身份识别，避免 deque.remove 认错。"""

    fut: asyncio.Future
    enqueued_at: float


class CategoryQueue:
    """一个类别的等待队列与并发计数。

    ``waiting`` 里是 Future：调度器放行时 ``set_result(Ticket)``，请求侧 await 它。
    ``inflight`` 的唯一事实来源是 Arbiter 的 ``inflight`` 字典（这里只是转发），
    避免两处计数漂移。
    """

    def __init__(self, name: str, spec: dict, counter: dict[str, int]):
        self.name = name
        self.backend = str(spec["backend"])
        self.max_inflight = int(spec.get("max_inflight") or 1)
        self.max_queue = int(spec.get("max_queue") or 1)
        self.need_free_mib = int(spec.get("need_free_mib") or 0)
        self.priority = int(spec.get("priority") or 0)
        self.waiting: deque[_Waiter] = deque()
        self.served_total = 0
        self.last_batches: deque[int] = deque(maxlen=10)
        self._counter = counter

    @property
    def inflight(self) -> int:
        return self._counter.get(self.name, 0)

    @inflight.setter
    def inflight(self, value: int) -> None:
        self._counter[self.name] = max(0, int(value))

    @property
    def head_wait_s(self) -> float:
        """队头已经等了多久：调度器判断「攒批窗口到期」与「快饿死了」的依据。"""
        if not self.waiting:
            return 0.0
        return max(0.0, time.time() - self.waiting[0].enqueued_at)

    def has_capacity(self) -> bool:
        return self.inflight < self.max_inflight

    def snapshot(self) -> dict:
        return {
            "name": self.name,
            "backend": self.backend,
            "inflight": self.inflight,
            "queue_len": len(self.waiting),
            "head_wait_s": round(self.head_wait_s, 1),
            "max_inflight": self.max_inflight,
            "max_queue": self.max_queue,
            "need_free_mib": self.need_free_mib,
            "priority": self.priority,
            "served_total": self.served_total,
            "recent_batches": list(self.last_batches),
        }


@dataclass
class SwitchRecord:
    ts: float
    src: str | None
    dst: str
    cost_s: float
    ok: bool
    detail: str = ""
    kind: str = "cross"   # cross（跨后端）/ same（同后端换类）/ boot（冷启动）

    def as_dict(self) -> dict:
        return {
            "ts": self.ts,
            "time": time.strftime("%H:%M:%S", time.localtime(self.ts)),
            "from": self.src,
            "to": self.dst,
            "cost_s": self.cost_s,
            "ok": self.ok,
            "detail": self.detail,
            "kind": self.kind,
        }


class Arbiter:
    def __init__(self, cfg: Config, bus: EventBus, vram: VramMonitor,
                 client: httpx.AsyncClient, stats: Stats | None = None):
        self.cfg = cfg
        self.bus = bus
        self.vram = vram
        self.client = client
        self.names = list(cfg.enabled_categories)
        self.stats = stats or Stats(None, self.names)
        self.lock = asyncio.Lock()
        self.owner_category: str | None = None
        self.owner_backend: str | None = None
        # 计数以类别为键；CategoryQueue 通过 counter 引用同一份字典，不复制
        self.inflight: dict[str, int] = {n: 0 for n in self.names}
        self.ws_conn: dict[str, int] = {n: 0 for n in self.names}
        self.last_used: dict[str, float] = {n: 0.0 for n in self.names}
        self.queues = {n: CategoryQueue(n, cfg.category(n), self.inflight) for n in self.names}
        self.backends = {n: Service(n, cfg, client) for n in cfg.backends}
        self.history: deque[SwitchRecord] = deque(maxlen=50)
        self.detect_recent: deque[dict] = deque(maxlen=20)
        self.detect_counts: dict[tuple[str, str], int] = {}
        self.last_switch_at = 0.0
        self.started_at = time.time()
        self.metrics = {
            "switches_total": 0,
            "switch_failures_total": 0,
            "requests_total": 0,
            "rejected_total": 0,
            "switch_seconds_total": 0.0,
        }
        self._wake = asyncio.Event()
        # 后台任务探针的结果缓存：owner 忙时调度循环每 0.2s 就会问一次，
        # 不缓存会把 /api/queue 打成 5 QPS（探针自己先被拖超时）。
        self._busy_cache: dict[str, tuple[float, bool]] = {}
        self._scheduler_task: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None
        self._monitor_task: asyncio.Task | None = None

    # ---------- 小工具 ----------
    @property
    def owner(self) -> str | None:
        """兼容 v0.2 语义（托盘/旧客户端读的是 owner）：返回类别名。"""
        return self.owner_category

    def _set_owner(self, category: str | None) -> None:
        """唯一改占用者的入口：类别与后端必须同步改，否则不变式 1 会被破坏。"""
        self.owner_category = category
        self.owner_backend = self.cfg.category(category)["backend"] if category else None
        if category:
            self.last_used[category] = time.time()

    def _queue(self, category: str) -> CategoryQueue:
        q = self.queues.get(category)
        if q is None:
            raise SwitchError(400, f"未知类别: {category}", retry=0)
        return q

    def _backend_of(self, category: str) -> str:
        return str(self.cfg.category(category)["backend"])

    def backend_inflight(self, backend: str) -> int:
        """该后端下所有类别的在途请求之和：drain 时按后端汇总，不能只看一个类别。"""
        return sum(q.inflight for q in self.queues.values() if q.backend == backend)

    def _backend_last_used(self, backend: str) -> float:
        stamps = [self.last_used[n] for n, q in self.queues.items() if q.backend == backend]
        return max(stamps) if stamps else 0.0

    # ---------- 运行期增删类别（控制台「添加 / 删除服务」） ----------
    def add_category(self, name: str) -> None:
        """运行期新增一个类别（= 一个新服务）：建队列 / 后端 / 三张计数表。

        幂等：同名已在则直接返回。前提是配置里已经有这个类别与它的后端
        （api.py 的 POST /api/services 先写配置，再调这里）。
        """
        if name in self.queues:
            return
        if name not in self.cfg.categories:
            raise SwitchError(400, f"未知类别: {name}", retry=0)
        spec = self.cfg.category(name)
        self.inflight.setdefault(name, 0)
        self.ws_conn.setdefault(name, 0)
        self.last_used.setdefault(name, 0.0)
        self.queues[name] = CategoryQueue(name, spec, self.inflight)
        backend = str(spec["backend"])
        if backend not in self.backends:
            self.backends[backend] = Service(backend, self.cfg, self.client)
        if name not in self.names:
            self.names.append(name)
        self._sync_stats_names()
        self._wake.set()                 # 让调度器立刻看到新队列
        log.info("新增类别 %s（backend=%s，端口=%s）", name, backend, self.cfg.port(name))

    def remove_category(self, name: str) -> None:
        """运行期删除一个类别：删队列与三张计数表；后端无其他类别引用时一并删掉。

        幂等：不存在则无操作。若被删的正是当前占用者，先把占用者置空
        （调用方应在此之前卸载过它，这里只是不留下悬空的 owner）。
        """
        q = self.queues.pop(name, None)
        self.inflight.pop(name, None)
        self.ws_conn.pop(name, None)
        self.last_used.pop(name, None)
        self._busy_cache.pop(name, None)
        if name in self.names:
            self.names.remove(name)
        if self.owner_category == name:
            self._set_owner(None)
        self._sync_stats_names()
        backend = q.backend if q is not None else None
        if backend and not any(qq.backend == backend for qq in self.queues.values()):
            self.backends.pop(backend, None)
            log.info("后端 %s 已无类别引用，一并删除", backend)
        if q is not None:
            log.info("已删除类别 %s", name)

    def _sync_stats_names(self) -> None:
        """把类别名同步给 stats：它按 names 建表与 reset，不同步会让新类别的计数被清掉。"""
        names = getattr(self.stats, "names", None)
        if isinstance(names, list):
            names[:] = list(self.queues)

    # ---------- 生命周期 ----------
    async def startup(self) -> None:
        self.vram.start()
        self._scheduler_task = asyncio.create_task(self.scheduler_loop(), name="scheduler")
        self._idle_task = asyncio.create_task(self._idle_loop(), name="idle-unload")
        self._monitor_task = asyncio.create_task(self._monitor_loop(), name="monitor")
        # 全部探活一次，控制台首屏就有健康状态（同时拿到 loaded）
        await self.refresh_probes(timeout=3)
        await self._detect_initial_owner()
        if self.owner_category:
            self.last_used[self.owner_category] = time.time()
        log.info("启动完成，初始占用者=%s(%s)", self.owner_category, self.owner_backend)
        self.bus.publish("boot", owner=self.owner_category, backend=self.owner_backend)

    def _adopt_loaded_backend(self) -> str | None:
        """根据后端自报的 ``loaded`` 认领占用者（startup 与定期对账共用）。

        只看「已加载」的方向：反过来（owner=llm 但 loaded=false）不自动释放，
        否则手动切过去还没发请求时，占用者会被对账循环马上丢掉。
        """
        if self.owner_category is not None:
            return None
        for name, q in self.queues.items():
            backend = self.backends.get(q.backend)
            if backend is None:
                continue
            if (backend.last_probe or {}).get("loaded") is True:
                self._set_owner(name)
                return name
        return None

    async def _detect_initial_owner(self) -> None:
        """Strata 已加载时它天然占着显存，直接认领，避免首请求多做一次无谓卸载。

        复用 startup() 刚做过的那次探活，不再多打一个 /health。
        """
        if self._adopt_loaded_backend():
            log.info("启动时发现 %s 已加载模型，认领为占用者", self.owner_category)

    async def shutdown(self) -> None:
        for task in (self._scheduler_task, self._idle_task, self._monitor_task):
            if task is None:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._scheduler_task = self._idle_task = self._monitor_task = None
        await self.vram.stop()

    # ---------- 健康与占用者对账 ----------
    async def refresh_probes(self, timeout: float = 5.0) -> None:
        """刷新全部后端的探活结果（含 /health 的 loaded）。"""
        for backend in self.backends.values():
            await backend.probe(timeout=timeout)

    async def _monitor_loop(self, interval: float = 10.0) -> None:
        """定期刷新探活 + 用 loaded 对账占用者。

        没有它的话 last_probe 只在启动时算一次：控制台的健康灯与「模型是否已加载」
        会一直显示陈旧状态；而且用户在 Arbiter 之外直接让 Strata 加载模型时，
        Arbiter 还以为 GPU 空着，下一个请求会白等一次显存。
        """
        while True:
            await asyncio.sleep(interval)
            try:
                await self.refresh_probes()
                self._reconcile_owner()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("健康对账异常: %s", exc)

    def _reconcile_owner(self) -> None:
        if self.lock.locked():
            return                      # 正在切换，别抢占用者
        adopted = self._adopt_loaded_backend()
        if adopted:
            self.bus.publish("owner_adopt", category=adopted)
            log.info("后端自报已加载，认领占用者=%s", adopted)

    # ---------- 计数 ----------
    def enter(self, category: str) -> float:
        """快路径计数（不排队、不切换）。返回起始时间戳供 exit() 算延迟。"""
        q = self._queue(category)
        q.inflight += 1
        self.metrics["requests_total"] += 1
        self.last_used[category] = time.time()
        return time.perf_counter()

    def exit(self, category: str, started: float | None = None,
             status_code: int | None = None, rejected: bool = False) -> None:
        """结束一次调用并计入统计（started 为空 = 不计延迟/不记账）。"""
        q = self.queues.get(category)
        if q is not None:
            q.inflight -= 1
            if q.inflight == 0:
                self.bus.publish("batch_done", category=category)
        self.last_used[category] = time.time()
        if started is not None:
            latency_ms = (time.perf_counter() - started) * 1000
            self.stats.record_request(category, status_code, latency_ms, rejected)
        # 空出名额要立刻通知调度器，否则排队请求白等一个轮询周期
        self._wake.set()

    def reject(self, category: str, status_code: int = 503) -> None:
        """请求没打到后端（切换失败/排队超时）——单独计一类。"""
        self.stats.record_request(category, status_code, 0.0, rejected=True)

    # ---------- 对外主入口 ----------
    async def acquire(self, category: str) -> Ticket:
        """取一个上 GPU 的凭据：快路径直接放行，否则排队等调度器。

        快路径要求「没有切换正在进行」：否则 drain 期间新请求会不断把 inflight
        顶起来，切换永远等不到归零。
        """
        q = self._queue(category)
        if (self.owner_category == category and q.has_capacity()
                and not self.lock.locked()):
            q.inflight += 1
            self.metrics["requests_total"] += 1
            self.last_used[category] = time.time()
            return Ticket(category, time.perf_counter(), 0.0)
        if len(q.waiting) >= q.max_queue:
            self.metrics["rejected_total"] += 1
            raise SwitchError(429, f"{category} 队列已满（{q.max_queue}），稍后重试", retry=5)
        waiter = _Waiter(asyncio.get_running_loop().create_future(), time.time())
        q.waiting.append(waiter)
        self.bus.publish("queue_enqueue", category=category, queue_len=len(q.waiting))
        self._wake.set()
        timeout = float(self.cfg["switch"]["queue_timeout_s"])
        try:
            ticket = await asyncio.wait_for(waiter.fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._drop_waiter(q, waiter)
            self.metrics["rejected_total"] += 1
            raise SwitchError(503, f"{category} 排队超过 {timeout:.0f}s", retry=15) from None
        except asyncio.CancelledError:
            self._drop_waiter(q, waiter)
            raise
        self.metrics["requests_total"] += 1
        return ticket

    @staticmethod
    def _drop_waiter(q: CategoryQueue, waiter: _Waiter) -> None:
        # 已被调度器放行或清理是正常竞态，不算错误
        with contextlib.suppress(ValueError):
            q.waiting.remove(waiter)

    async def switch_to(self, category: str) -> None:
        """强制把 GPU 交给某个类别（管理端手动切换）。不占 inflight。"""
        self._queue(category)
        if self.owner_category == category:
            return
        async with self.lock:
            if self.owner_category == category:
                return
            await self._switch_locked(category)

    async def unload_all(self) -> None:
        """卸载全部后端进程，占用者置空。

        手动卸载不受 auto_unload 影响：开关只管「自动」卸载（切换 / 空闲），
        管理端点「全部卸载」必须照做 —— 否则关掉自动卸载就等于把显存锁死。
        """
        async with self.lock:
            for backend in self.backends:
                await self._release_backend(backend)
            self._set_owner(None)
            self.bus.publish("unload_all")

    # ---------- 切换 ----------
    async def _switch_locked(self, target: str) -> None:
        """执行一次切换。调用方必须持有 self.lock。"""
        if self.owner_category == target:
            return
        t0 = time.time()
        src = self.owner_category
        src_backend = self.owner_backend
        target_backend = self._backend_of(target)
        cross = src_backend != target_backend
        kind = "boot" if src is None else ("cross" if cross else "same")
        log.info("切换 %s(%s) -> %s(%s) [%s]", src, src_backend, target, target_backend, kind)
        self.bus.publish("switch_start", src=src, dst=target, switch_kind=kind)
        released = False
        try:
            if src is not None:
                await self._drain_category(src)
            if cross:
                # 开关只管「要不要卸载」，不管「要不要等显存」：跳过卸载时仍然要
                # _set_owner(None) + _wait_vram（显存不够就等到超时 503，预期行为）。
                # 跳过时 released 保持 False（它参与 except 里的 keep_src 判定）。
                if self.cfg.auto_unload_enabled("switch_cross", target):
                    for backend in self.backends:
                        if backend != target_backend:
                            await self._release_backend(backend)
                    released = True
                else:
                    log.info("跳过自动卸载其他后端（auto_unload.switch_cross 关闭）: %s -> %s",
                             src, target)
                self._set_owner(None)
                await self._wait_vram(target)
            elif src is not None:
                # 同后端换类：只 free，不碰进程（§5）
                if self.cfg.auto_unload_enabled("switch_same", target):
                    await self.backends[target_backend].free(
                        float(self.cfg["switch"]["drain_timeout_s"]))
                    released = True
                else:
                    log.info("跳过自动释放显存（auto_unload.switch_same 关闭）: %s -> %s",
                             src, target)
                await self._wait_vram(target)
            await self.backends[target_backend].wait_healthy(
                float(self.cfg["switch"]["probe_timeout_s"]))
        except SwitchError as exc:
            # 已经让出显存：诚实标记为空闲；还没动手：保留原占用者，不要谎报。
            # 例外：free() 收到 200 不等于显存真释放（/api/free 可能被正在跑的任务挡下），
            # 显存探针仍显示被占时保持原占用者 —— 否则控制台显示「空闲」而 ComfyUI 还在跑。
            keep_src = src is not None and (not released or self._vram_busy())
            self._set_owner(src if keep_src else None)
            self._record_failure(src, target, t0, exc, kind, cross)
            raise
        cost = time.time() - t0
        self._set_owner(target)
        self.last_switch_at = time.time()
        self.metrics["switches_total"] += 1
        self.metrics["switch_seconds_total"] += cost
        self.stats.record_switch(src, target, True, cost, cross=cross)
        self.history.append(SwitchRecord(time.time(), src, target, round(cost, 1), True,
                                         "", kind))
        self.bus.publish("switch_done", src=src, dst=target, cost_s=round(cost, 1),
                         switch_kind=kind)
        log.info("切换完成 %s -> %s（%s），%.1fs", src, target, kind, cost)

    def _record_failure(self, src: str | None, target: str, t0: float,
                        exc: SwitchError, kind: str, cross: bool) -> None:
        cost = time.time() - t0
        self.stats.record_switch(src, target, False, cost, cross=cross)
        self.metrics["switch_failures_total"] += 1
        self.history.append(SwitchRecord(time.time(), src, target, round(cost, 1), False,
                                         exc.msg, kind))
        self.bus.publish("switch_failed", src=src, dst=target, detail=exc.msg,
                         switch_kind=kind)
        log.warning("切换失败 %s -> %s: %s", src, target, exc.msg)

    def _vram_busy(self) -> bool:
        """最新一次显存采样是否显示「还有东西占着」。采样不可用时按「不占」处理。"""
        info = self.vram.latest or {}
        used = info.get("used_mib")
        if used is None:
            return False
        return int(used) > VRAM_BUSY_MIB

    async def _owner_busy(self, owner: str) -> bool:
        """owner 的后端是否还有后台任务在跑（ComfyUI / tela 这类异步提交后端）。

        inflight 只覆盖 HTTP 请求寿命：ComfyUI 的 /prompt 0.2s 返回、生成却要 20+ 分钟，
        所以「inflight==0」不能当成「显卡空闲」。探针判断不了时返回 False，
        交给 Service.drain 拦（那里探针失败按忙处理）。
        结果缓存 BUSY_PROBE_TTL_S 秒（调度循环 0.2s 一跳，不缓存会把探针打成 5 QPS）。
        """
        now = time.time()
        hit = self._busy_cache.get(owner)
        if hit is not None and now - hit[0] < BUSY_PROBE_TTL_S:
            return hit[1]
        backend = self.backends.get(self._backend_of(owner))
        probe = getattr(backend, "has_pending", None)
        if probe is None:
            return False
        busy = bool(await probe())
        self._busy_cache[owner] = (now, busy)
        return busy

    async def _drain_category(self, category: str) -> None:
        """等某个类别的在途请求归零，超时则拒绝卸载（不能打断正在采样的任务）。"""
        q = self.queues.get(category)
        if q is None:
            return
        drain = float(self.cfg["switch"]["drain_timeout_s"])
        deadline = time.time() + drain
        while q.inflight > 0 and time.time() < deadline:
            await asyncio.sleep(0.2)
        if q.inflight > 0:
            raise SwitchError(503, f"{category} 仍有 {q.inflight} 个请求在跑", retry=10)

    async def _release_backend(self, backend: str) -> None:
        drain = float(self.cfg["switch"]["drain_timeout_s"])
        deadline = time.time() + drain
        while self.backend_inflight(backend) > 0 and time.time() < deadline:
            await asyncio.sleep(0.2)
        left = self.backend_inflight(backend)
        if left > 0:
            raise SwitchError(503, f"{backend} 仍有 {left} 个请求在跑", retry=10)
        await self.backends[backend].release(drain)

    async def _release(self, name: str) -> None:
        """兼容 v0.2 调用名：name 是后端名。"""
        await self._release_backend(name)

    async def _wait_vram(self, category: str) -> None:
        spec = self.cfg.category(category)
        need = int(spec.get("need_free_mib") or 0)
        if need <= 0:
            return
        gpu = int(self.cfg.backend(spec["backend"]).get("gpu") or 0)
        deadline = time.time() + float(self.cfg["switch"]["vram_timeout_s"])
        last = None
        while time.time() < deadline:
            info = query(gpu)
            last = None if info is None else info["free_mib"]
            if last is None or last >= need:
                return
            await asyncio.sleep(float(self.cfg["switch"]["poll_s"]))
        self.metrics["rejected_total"] += 1
        raise SwitchError(
            503, f"等待显存超时：{category} 需要 {need} MiB，当前空闲 {last} MiB", retry=15)

    # ---------- 调度 ----------
    async def scheduler_loop(self) -> None:
        """唯一的调度写者：谁上 GPU 只在这里决定，避免并发切换互相打断。"""
        while True:
            # 定期醒来兜底：只靠事件会漏掉「先检查后置位」的竞态
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=0.2)
            self._wake.clear()
            try:
                await self._schedule_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("调度循环异常: %s", exc)
                await asyncio.sleep(0.5)

    async def _schedule_once(self) -> None:
        if self.lock.locked():
            return                       # 有切换在进行，别插队
        owner = self.owner_category
        if owner is not None:
            q = self.queues.get(owner)
            # 只在「当前类正在服务且还有空位」或「它自己还有人在等」时让着它：
            # 否则空闲的 owner 会把别人的请求饿到天荒地老（§7.2 的原意）。
            if q is not None and q.has_capacity() and (q.inflight > 0 or q.waiting):
                self.drain_waiting(owner)
                return
        cand = self.pick_candidate()
        if cand is None:
            return
        # 异步提交型后端（ComfyUI 的 /prompt 0.2s 就返回）：inflight 归零 ≠ 显卡空闲。
        # 切走前再问一次后端队列，还有后台任务就按住不切（否则正在跑的视频会被打断）。
        if owner is not None and owner != cand and await self._owner_busy(owner):
            return
        try:
            async with self.lock:
                await self._switch_locked(cand)
        except SwitchError as exc:
            self.fail_waiting(cand, exc)
            return
        self.drain_waiting(cand)

    def pick_candidate(self) -> str | None:
        """§7.3：冷却 → 攒批 → 攒批窗口 → 防饿死 → 优先级。"""
        sw = self.cfg["switch"]
        now = time.time()
        cands = [q for q in self.queues.values() if q.waiting]
        if not cands:
            return None
        owner = self.owner_category
        # 0) 防饿死是硬保证（§7.3 第 5 条「任何队列等超 starvation_s 就强制选中」）：
        # 必须放在冷却之前判。否则冷却期分支一旦 return None，等得再久的低优先级
        # 队列也永远轮不到（cooldown_s 调大时会把 audio 饿死）。
        starve = float(sw.get("starvation_s") or 0)
        if starve > 0:
            urgent = [q for q in cands if q.head_wait_s >= starve]
            if urgent:
                return max(urgent, key=lambda q: q.head_wait_s).name
        # 1) 冷却期内不切，除非候选优先级更高（image↔audio 高频互踩会把机器拖死）
        cooldown = float(sw.get("cooldown_s") or 0)
        if cooldown > 0 and owner is not None and (now - self.last_switch_at) < cooldown:
            owner_prio = int(self.cfg.category(owner).get("priority") or 0)
            cands = [q for q in cands if q.priority > owner_prio]
            if not cands:
                return None
        # 2) 攒批：队列够长就切，切换代价被整批摊薄
        batch_min = int(sw.get("batch_min") or 0)
        if batch_min > 0:
            ripe = [q for q in cands if len(q.waiting) >= batch_min]
            if ripe:
                return max(ripe, key=lambda q: (len(q.waiting), q.priority)).name
        # 3) 队头等超窗口：避免长尾被无限推后
        window = float(sw.get("batch_window_s") or 0)
        if window > 0:
            waited = [q for q in cands if q.head_wait_s >= window]
            if waited:
                return max(waited, key=lambda q: q.head_wait_s).name
        # 4) 以上都不满足：选优先级最高的非空队列
        return max(cands, key=lambda q: (q.priority, len(q.waiting))).name

    def drain_waiting(self, category: str) -> None:
        """把某个类别队头最多 max_inflight 个等待者放行。"""
        q = self.queues.get(category)
        if q is None:
            return
        released = 0
        while q.waiting and q.has_capacity():
            waiter = q.waiting.popleft()
            if waiter.fut.done():
                continue             # 已超时/被取消，名额不算
            q.inflight += 1
            waiter.fut.set_result(Ticket(
                category, time.perf_counter(),
                round(time.time() - waiter.enqueued_at, 2)))
            released += 1
        if not released:
            return
        q.served_total += released
        q.last_batches.append(released)
        self.last_used[category] = time.time()
        self.bus.publish("queue_dequeue", category=category, released=released)
        self.bus.publish("batch_start", category=category, batch=released)
        log.info("%s 放行 %d 个请求（队列剩 %d）", category, released, len(q.waiting))

    def fail_waiting(self, category: str, exc: SwitchError) -> None:
        """切换失败：该类的等待者全部按 503/429 拒绝，别让它们挂到超时。"""
        q = self.queues.get(category)
        if q is None:
            return
        n = 0
        while q.waiting:
            waiter = q.waiting.popleft()
            if waiter.fut.done():
                continue
            waiter.fut.set_exception(exc)
            n += 1
        if n:
            log.warning("%s 的 %d 个等待者因切换失败被拒: %s", category, n, exc.msg)

    def clear_queue(self, category: str) -> int:
        """清空某类队列（管理端）：拒绝全部等待者，返回被拒数量。"""
        q = self._queue(category)
        n = 0
        while q.waiting:
            waiter = q.waiting.popleft()
            if waiter.fut.done():
                continue
            waiter.fut.set_exception(SwitchError(503, f"{category} 队列已被管理端清空", retry=10))
            n += 1
        return n

    # ---------- 嗅探记录 ----------
    def note_detect(self, category: str, source: str, prompt_id: str | None = None) -> None:
        """记一条类别判定结果：控制台「嗅探日志」与 Prometheus 都读它。"""
        rec = {
            "ts": time.time(),
            "time": time.strftime("%H:%M:%S"),
            "prompt_id": prompt_id,
            "category": category,
            "source": source,
        }
        self.detect_recent.append(rec)
        key = (category, source)
        self.detect_counts[key] = self.detect_counts.get(key, 0) + 1
        self.bus.publish("detect", **rec)

    # ---------- 空闲卸载 ----------
    def _idle_seconds(self, category: str) -> float:
        """类别键优先、backend 键兼容（§9.2）。"""
        table = self.cfg.get("idle_unload_s") or {}
        for key in (category, self._backend_of(category)):
            if key in table:
                return float(table.get(key) or 0)
        return 0.0

    async def _idle_loop(self) -> None:
        while True:
            await asyncio.sleep(2)
            try:
                await self._idle_once()
            except SwitchError as exc:
                log.warning("空闲卸载跳过: %s", exc.msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("空闲卸载异常: %s", exc)

    async def _idle_once(self) -> None:
        owner = self.owner_category
        if owner is None or self.lock.locked():
            return
        if not self.cfg.auto_unload_enabled("idle", owner):
            return                       # 开关关闭：不打日志（2s 一跳会刷屏）
        sec = self._idle_seconds(owner)
        if sec <= 0:
            return
        q = self.queues.get(owner)
        if q is None or q.inflight > 0:
            return
        if time.time() - self.last_used.get(owner, 0.0) < sec:
            return
        if await self._owner_busy(owner):
            return                       # 后台还在生成：别按「空闲」卸载
        async with self.lock:
            if self.owner_category != owner or self.queues[owner].inflight > 0:
                return
            await self._release_backend(self._backend_of(owner))
            self._set_owner(None)
            self.bus.publish("idle_unload", category=owner, after_s=sec)
            log.info("%s 空闲 %.0fs，已卸载", owner, sec)

    # ---------- 快照 ----------
    def _category_status(self, name: str) -> dict:
        q = self.queues[name]
        spec = self.cfg.category(name)
        data = q.snapshot()
        data.update({
            "label": spec.get("label") or name,
            "port": self.cfg.port(name),
            "owner": self.owner_category == name,
            "last_probe": self.backends[q.backend].last_probe if q.backend in self.backends else None,
        })
        return data

    def status(self) -> dict:
        det = self.cfg.get("detect") or {}
        return {
            "owner": self.owner_category,          # 兼容 v0.2（托盘读这个）
            "owner_category": self.owner_category,
            "owner_backend": self.owner_backend,
            "busy": self.lock.locked(),
            "uptime_s": round(time.time() - self.started_at, 1),
            "inflight": dict(self.inflight),
            "ws_conn": dict(self.ws_conn),
            "last_used": dict(self.last_used),
            "vram": self.vram.snapshot(),
            "metrics": dict(self.metrics),
            "stats": self.stats.snapshot(),
            "backends": [
                self.backends[n].describe(self.backend_inflight(n), self._backend_last_used(n))
                for n in self.backends
            ],
            "categories": [self._category_status(n) for n in self.queues],
            "detect": {
                "enabled": bool(det.get("enabled")),
                "default_category": det.get("default_category"),
                "recent": list(self.detect_recent)[::-1],
            },
            "history": [r.as_dict() for r in list(self.history)[-20:]][::-1],
        }

    def queues_snapshot(self) -> dict:
        return {
            "total_waiting": sum(len(q.waiting) for q in self.queues.values()),
            "categories": [self._category_status(n) for n in self.queues],
        }

    # ---------- Prometheus ----------
    def prometheus(self) -> str:
        lines: list[str] = []
        info = self.vram.latest or {}
        lines.append("# HELP arbiter_vram_free_mib 当前 GPU 空闲显存")
        lines.append("# TYPE arbiter_vram_free_mib gauge")
        lines.append(f"arbiter_vram_free_mib {info.get('free_mib', 0)}")
        lines.append("# HELP arbiter_vram_used_mib 当前 GPU 已用显存")
        lines.append("# TYPE arbiter_vram_used_mib gauge")
        lines.append(f"arbiter_vram_used_mib {info.get('used_mib', 0)}")

        lines.append("# HELP arbiter_owner 当前持有 GPU 的后端（1=持有）")
        lines.append("# TYPE arbiter_owner gauge")
        for name in self.backends:
            lines.append(
                f'arbiter_owner{{backend="{name}"}} {1 if self.owner_backend == name else 0}')

        lines.append("# HELP arbiter_owner_category 当前持有 GPU 的类别（1=持有）")
        lines.append("# TYPE arbiter_owner_category gauge")
        for name in self.queues:
            lines.append(
                f'arbiter_owner_category{{category="{name}"}} '
                f'{1 if self.owner_category == name else 0}')

        lines.append("# HELP arbiter_category_inflight 各类别在途请求数")
        lines.append("# TYPE arbiter_category_inflight gauge")
        lines.append("# HELP arbiter_category_queue_len 各类别等待队列长度")
        lines.append("# TYPE arbiter_category_queue_len gauge")
        lines.append("# HELP arbiter_category_queue_wait_seconds 各类别队头等待时长")
        lines.append("# TYPE arbiter_category_queue_wait_seconds gauge")
        for name, q in self.queues.items():
            lines.append(f'arbiter_category_inflight{{category="{name}"}} {q.inflight}')
            lines.append(f'arbiter_category_queue_len{{category="{name}"}} {len(q.waiting)}')
            lines.append(
                f'arbiter_category_queue_wait_seconds{{category="{name}"}} '
                f'{round(q.head_wait_s, 2)}')

        stats = self.stats.snapshot()
        lines.append("# HELP arbiter_category_requests_total 按类别与结果的调用次数")
        lines.append("# TYPE arbiter_category_requests_total counter")
        for name in self.queues:
            item = stats["requests"].get(name) or {}
            for outcome in ("ok", "client_error", "server_error", "rejected"):
                lines.append(
                    f'arbiter_category_requests_total{{category="{name}",outcome="{outcome}"}} '
                    f'{item.get(outcome, 0)}')

        lines.append("# HELP arbiter_detect_total 类别判定次数（source = port/sniff/sticky/default）")
        lines.append("# TYPE arbiter_detect_total counter")
        for (category, source), count in sorted(self.detect_counts.items()):
            lines.append(
                f'arbiter_detect_total{{category="{category}",source="{source}"}} {count}')

        lines.append("# HELP arbiter_batch_size 最近一次切换放行的请求数")
        lines.append("# TYPE arbiter_batch_size gauge")
        for name, q in self.queues.items():
            last = q.last_batches[-1] if q.last_batches else 0
            lines.append(f'arbiter_batch_size{{category="{name}"}} {last}')

        for key, val in self.metrics.items():
            lines.append(f"# TYPE arbiter_{key} counter")
            lines.append(f"arbiter_{key} {val}")
        lines.append("# TYPE arbiter_uptime_seconds gauge")
        lines.append(f"arbiter_uptime_seconds {round(time.time() - self.started_at, 1)}")

        sw = stats["switches"]
        lines.append("# HELP arbiter_switch_count_total 切换次数（按方向与结果）")
        lines.append("# TYPE arbiter_switch_count_total counter")
        for pair, item in sw["by_pair"].items():
            src, _, dst = pair.partition("->")
            for outcome in ("ok", "failed"):
                lines.append(
                    f'arbiter_switch_count_total{{from="{src}",to="{dst}",result="{outcome}"}} '
                    f'{item[outcome]}')
        lines.append("# HELP arbiter_switch_kind_total 切换次数（同后端 vs 跨后端）")
        lines.append("# TYPE arbiter_switch_kind_total counter")
        for kind, item in sw.get("by_kind", {}).items():
            for outcome in ("ok", "failed"):
                lines.append(
                    f'arbiter_switch_kind_total{{kind="{kind}",result="{outcome}"}} '
                    f'{item[outcome]}')
        lines.append("# HELP arbiter_switch_seconds_avg 平均切换耗时（秒）")
        lines.append("# TYPE arbiter_switch_seconds_avg gauge")
        lines.append(f"arbiter_switch_seconds_avg {sw['seconds_avg'] or 0}")
        return "\n".join(lines) + "\n"
