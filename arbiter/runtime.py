"""运行期监听口管理：一个 admin 口 + 每个类别一个代理口，支持运行期热增删。

为什么单独一个模块：控制台「添加服务」要在**不重启进程**的前提下把新类别的代理口
拉起来、删除时把它收干净。uvicorn.Server 的生命周期（``serve()`` 协程 + ``should_exit``
收尾）得有人拿着，这就是 :class:`Runtime` 的全部职责。

它不管「配置怎么写」也不管「队列怎么建」：
* 配置由 api.py 的 /api/services 端点写（cfg.patch）；
* 队列/后端由 ``deps.arb.add_category`` / ``remove_category`` 维护 ——
  本类在 add/remove 时顺带调一次（都幂等，调用方重复调无害）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

import uvicorn

from .api import Deps, create_admin_app, create_proxy_app
from .config import Config

log = logging.getLogger("arbiter.runtime")

#: 等一个 uvicorn server 报告 ``started`` 的上限秒数（超时只告警，不拆台）。
START_TIMEOUT_S = 10.0

#: 等一个 server 收尾退出的上限秒数。
STOP_TIMEOUT_S = 10.0


class Runtime:
    """进程内的监听口表：``name -> (uvicorn.Server, asyncio.Task)``。

    用法（见 ``__main__.serve``）::

        rt = Runtime(deps, cfg, host, admin_host, log_level)
        await rt.start()          # 起 admin 口 + 现有启用类别的代理口（0 类别时只有 admin）
        ...
        await rt.wait()           # 阻塞到全部 server 退出（等价于原来对 servers 的 gather）
        await rt.stop()           # 收尾：全部 should_exit=True 并等它们结束
    """

    def __init__(self, deps: Deps, cfg: Config, host: str, admin_host: str,
                 log_level: str):
        self.deps = deps
        self.cfg = cfg
        self.host = host
        self.admin_host = admin_host
        self.log_level = log_level
        self._admin: uvicorn.Server | None = None
        self._admin_task: asyncio.Task | None = None
        self._proxy: dict[str, tuple[uvicorn.Server, asyncio.Task]] = {}

    # ---------- 构造 ----------
    def _proxy_server(self, name: str) -> uvicorn.Server:
        return uvicorn.Server(uvicorn.Config(
            create_proxy_app(self.deps, name), host=self.host,
            port=int(self.cfg.port(name)), log_level=self.log_level,
            timeout_keep_alive=650, access_log=False,
        ))

    def _admin_server(self) -> uvicorn.Server:
        return uvicorn.Server(uvicorn.Config(
            create_admin_app(self.deps), host=self.admin_host,
            port=int(self.cfg["listen"]["admin"]), log_level=self.log_level,
            timeout_keep_alive=650, access_log=False,
        ))

    @property
    def proxy_names(self) -> list[str]:
        """当前在跑的代理口对应的类别名（只读快照，给控制台/测试看）。"""
        return sorted(self._proxy)

    # ---------- 起停 ----------
    async def _spawn(self, server: uvicorn.Server, task_name: str) -> asyncio.Task:
        """起一个 server 并等到它真的在监听（``server.started``）。

        不等就开始对外宣称「加好了」的话，调用方紧接着去打新端口会 connection refused；
        反之端口被占时 uvicorn 会在 startup 里自己退出，这里要立刻把原因抛出去。
        """
        task = asyncio.create_task(server.serve(), name=task_name)
        deadline = time.time() + START_TIMEOUT_S
        while not server.started:
            if task.done():
                exc = True if task.cancelled() else task.exception()
                raise RuntimeError(f"{task_name} 启动失败: {exc!r}")
            if time.time() > deadline:
                log.warning("%s 未在 %.0fs 内报告 started，继续等它", task_name,
                            START_TIMEOUT_S)
                return task
            await asyncio.sleep(0.05)
        return task

    async def start(self) -> None:
        """起 admin 口 + 每个启用类别的代理口。0 个类别时只起 admin 口（空中台）。"""
        self._admin = self._admin_server()
        self._admin_task = await self._spawn(self._admin, "serve-admin")
        for name in self.cfg.enabled_categories:
            await self.add_category(name)

    async def wait(self) -> None:
        """等全部 server 结束（等价于原来 ``gather(*(s.serve() for s in servers))``）。"""
        tasks = [t for t in (self._admin_task,
                             *(t for _, t in self._proxy.values())) if t is not None]
        if tasks:
            await asyncio.gather(*tasks)

    async def stop(self, timeout: float = STOP_TIMEOUT_S) -> None:
        """让所有 server 收尾退出并等它们结束（幂等，可重复调用）。"""
        servers = [s for s, _ in self._proxy.values()]
        if self._admin is not None:
            servers.append(self._admin)
        for server in servers:
            server.should_exit = True
        tasks = [t for t in (self._admin_task,
                             *(t for _, t in self._proxy.values())) if t is not None]
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=timeout)
            for task in pending:
                log.warning("server 未在 %.0fs 内退出，强制取消: %s", timeout, task.get_name())
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    task.result()
        self._proxy.clear()
        self._admin = None
        self._admin_task = None

    # ---------- 运行期增删类别 ----------
    async def add_category(self, name: str) -> None:
        """为新增类别起代理口（端口取 ``cfg.port(name)``），并补上 arbiter 的队列/后端。

        幂等：已有同名代理口直接返回。前提是配置里已经有这个类别
        （api.py 的 POST /api/services 先写配置，再调这里）。
        """
        self.deps.arb.add_category(name)
        if name in self._proxy:
            return
        server = self._proxy_server(name)
        task = await self._spawn(server, f"serve-{name}")
        self._proxy[name] = (server, task)
        log.info("代理口已启动: %s :%s", name, self.cfg.port(name))

    async def remove_category(self, name: str, timeout: float = STOP_TIMEOUT_S) -> None:
        """停掉某个类别的代理口（``should_exit=True`` 并等它退出），并从表里删掉。

        不存在则无操作（幂等）。同时调 ``deps.arb.remove_category`` 清掉队列/后端。
        """
        entry = self._proxy.pop(name, None)
        if entry is not None:
            server, task = entry
            server.should_exit = True
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            except (asyncio.TimeoutError, TimeoutError, asyncio.CancelledError):
                log.warning("代理口 %s 未在 %.0fs 内退出，强制取消", name, timeout)
                task.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await task
            log.info("代理口已停止: %s", name)
        self.deps.arb.remove_category(name)
