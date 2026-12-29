"""进程入口：一条命令拉起「一类别一个代理口」+ 一个控制口（§4）。

    python -m arbiter                      # 用同目录 config.json
    python -m arbiter --config other.json  # 指定配置
    python -m arbiter --check              # 只校验配置、打印类别与端口后退出
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys
import threading
import time
from pathlib import Path

import httpx

from .api import Deps
from .config import Config, ConfigError
from .core import Arbiter, EventBus
from .detect import STICKY_MAX_ITEMS, STICKY_TTL_S, PromptSticky
from .netinfo import build_endpoints, primary_admin_url
from .runtime import Runtime
from .stats import Stats
from .vram import VramMonitor

log = logging.getLogger("arbiter")


async def serve(config_path: Path, log_level: str = "info",
                stop_event: threading.Event | None = None,
                holder: dict | None = None) -> None:
    cfg = Config(config_path)
    host = cfg["listen"]["host"]
    bus = EventBus()
    # 空中台（0 个服务）时没有后端可问 GPU 号：退回 0 号卡（VramMonitor 照样采）
    first = next(iter(cfg.backends), None)
    vram = VramMonitor(
        gpu=int(cfg.backend(first).get("gpu") or 0) if first else 0,
        interval=float(cfg["ui"]["sample_interval_s"]),
        points=int(cfg["ui"]["history_points"]),
    )
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=None, write=None, pool=None),
        follow_redirects=False,
    )
    detect_cfg = cfg.get("detect") or {}
    # 粘性表两个 app 共用：代理口在 /prompt 时写，后续 /history 轮询与控制台读
    sticky = PromptSticky(
        ttl_s=float(detect_cfg.get("sticky_ttl_s") or STICKY_TTL_S),
        max_items=int(detect_cfg.get("sticky_max") or STICKY_MAX_ITEMS),
    )
    # 统计维度是类别（stats.VERSION=2），旧 stats.json 里后端键的旧数据会被丢弃
    stats = Stats(config_path.parent / "stats.json", list(cfg.enabled_categories))
    arb = Arbiter(cfg, bus, vram, client, stats=stats)
    await arb.startup()
    asyncio.create_task(stats.flusher(), name="stats-flusher")
    deps = Deps(cfg=cfg, arb=arb, bus=bus, vram=vram, client=client, stats=stats,
                sticky=sticky)

    admin_host = str(cfg["listen"].get("admin_host") or host)
    # 监听口交给 Runtime：控制台「添加 / 删除服务」要在运行期起停代理口，拿得到它才行
    runtime = Runtime(deps, cfg, host, admin_host, log_level)
    deps.runtime = runtime
    await runtime.start()

    endpoints = build_endpoints(cfg)
    if holder is not None:
        holder.update({"arb": arb, "cfg": cfg, "endpoints": endpoints})
    log.info("监听 host=%s admin_host=%s  代理类别 %s", host, admin_host,
             ", ".join(f"{n}:{cfg.port(n)}" for n in cfg.enabled_categories)
             or "(无 —— 空中台，去控制台「添加服务」创建)")
    for url in endpoints["admin"]:
        log.info("  控制台 %s", url)
    for name in cfg.enabled_categories:
        spec = cfg.category(name)
        log.info("  %-5s :%-5s backend=%-6s sniff=%-3s %s", name, cfg.port(name),
                 spec.get("backend"), "on" if spec.get("sniff") else "off",
                 spec.get("label") or "")
        for url in endpoints.get(name, []):
            log.info("          %s", url)
    sec = cfg.get("security") or {}
    if "0.0.0.0" in (host, admin_host) and not sec.get("token"):
        log.warning("已监听所有网卡但未设 security.token，仅靠 allow_admin_from=%s 隔离",
                    sec.get("allow_admin_from"))
    if stop_event is not None:
        async def _watch_stop() -> None:
            while not stop_event.is_set():
                await asyncio.sleep(0.5)
            log.info("收到退出信号，停止监听")
            await runtime.stop()

        asyncio.create_task(_watch_stop(), name="stop-watcher")

    try:
        await runtime.wait()
    finally:
        await runtime.stop()          # 正常退出路径也把端口收干净（幂等）
        stats.save()
        await arb.shutdown()
        await client.aclose()


def run_with_tray(config_path: Path, log_level: str = "info") -> int:
    """托盘模式：HTTP 服务跑后台线程，pystray 占主线程（它需要窗口消息循环）。"""
    from .tray import Tray, TrayUnavailable

    endpoints = build_endpoints(Config(config_path))
    stop = threading.Event()
    holder: dict = {}
    errors: list[BaseException] = []

    def _serve() -> None:
        try:
            asyncio.run(serve(config_path, log_level, stop_event=stop, holder=holder))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
            log.error("HTTP 服务退出: %s", exc)

    thread = threading.Thread(target=_serve, name="arbiter-http", daemon=True)
    thread.start()

    deadline = time.time() + 25
    while time.time() < deadline and "arb" not in holder and not errors:
        time.sleep(0.2)
    if errors:
        raise errors[0]

    def _status() -> dict:
        arb = holder.get("arb")
        return arb.status() if arb is not None else {}

    live = holder.get("endpoints") or endpoints
    tray = Tray(
        admin_url=primary_admin_url(live),
        endpoints=live,
        status_provider=_status,
        on_quit=stop.set,
    )
    try:
        tray.run()
    except TrayUnavailable as exc:
        log.warning("托盘不可用（%s）；改为前台运行，Ctrl+C 退出", exc)
        with contextlib.suppress(KeyboardInterrupt):
            while thread.is_alive():
                thread.join(timeout=1)
    finally:
        stop.set()
        thread.join(timeout=15)
        if thread.is_alive():
            log.warning("HTTP 线程未在 15s 内退出")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="arbiter", description="GPU Arbiter 控制中台")
    parser.add_argument("--config", default=str(Path.cwd() / "config.json"))
    parser.add_argument("--log-level", default="info",
                        choices=["debug", "info", "warning", "error"])
    parser.add_argument("--check", action="store_true", help="校验配置后退出")
    parser.add_argument("--tray", action="store_true",
                        help="显示系统托盘图标（单击打开控制台；需 pystray）")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    path = Path(args.config).expanduser().resolve()
    if not path.exists():
        print(f"配置文件不存在: {path}", file=sys.stderr)
        return 2
    try:
        cfg = Config(path)
    except (ConfigError, ValueError) as exc:
        print(f"配置非法: {exc}", file=sys.stderr)
        return 2
    if args.check:
        print(f"OK {path}")
        print(f"  backends: {', '.join(cfg.backends)}")
        det = cfg.get("detect") or {}
        print(f"  detect:   enabled={bool(det.get('enabled'))} "
              f"default={det.get('default_category')} "
              f"rules={list(det.get('rules') or {})} sticky_ttl_s={det.get('sticky_ttl_s')}")
        for name in cfg.enabled_categories:
            spec = cfg.category(name)
            print(f"  {name:<6} :{cfg.port(name):<6} backend={spec.get('backend'):<7} "
                  f"sniff={'on' if spec.get('sniff') else 'off':<4} "
                  f"max_inflight={spec.get('max_inflight')} "
                  f"need_free_mib={spec.get('need_free_mib')}")
        disabled = [n for n in cfg.categories if n not in cfg.enabled_categories]
        if disabled:
            print(f"  未启用:   {', '.join(disabled)}（不监听）")
        print(f"  admin:    :{cfg['listen']['admin']}")
        return 0
    if args.tray:
        return run_with_tray(path, args.log_level)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(path, args.log_level))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
