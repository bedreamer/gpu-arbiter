"""Windows 系统托盘图标：单击打开控制台。

pystray 是**可选依赖**（缺了就降级为纯后台运行，不影响网关本体）。
图标用 Pillow 现场绘制，不依赖任何外部图片资源。

线程模型：
    pystray 的 `Icon.run()` 会阻塞并占用主线程（它自己起窗口消息循环）；
    HTTP 服务在后台线程里跑 asyncio 事件循环。
    点「退出」时通过 on_quit 回调通知服务线程收尾，再等它 join。
"""

from __future__ import annotations

import logging
import subprocess
import threading
import webbrowser
from typing import Callable

log = logging.getLogger("arbiter.tray")

BRAND = (45, 212, 191, 255)   # teal
BG = (15, 21, 29, 255)        # panel


class TrayUnavailable(RuntimeError):
    """pystray / Pillow 不可用。"""


def make_image(size: int = 64):
    """深色圆角底 + 三根青色显存条，16/32/64px 下都还看得清。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    radius = max(6, size // 5)
    draw.rounded_rectangle(
        [1, 1, size - 2, size - 2], radius=radius, fill=BG,
        outline=BRAND, width=max(2, size // 18),
    )
    pad = size // 4
    bar_w = max(2, (size - 2 * pad) // 5)
    gap = max(2, bar_w // 2)
    for i in range(3):
        x0 = pad + i * (bar_w + gap)
        height = int((size - 2 * pad) * (0.45 + 0.22 * i))
        y0 = size - pad - height
        draw.rounded_rectangle([x0, y0, x0 + bar_w, size - pad], radius=2, fill=BRAND)
    return img


class Tray:
    def __init__(
        self,
        admin_url: str,
        endpoints: dict[str, list[str]],
        status_provider: Callable[[], dict] | None = None,
        on_quit: Callable[[], None] | None = None,
    ):
        self.admin_url = admin_url
        self.endpoints = endpoints
        self.status_provider = status_provider
        self.on_quit = on_quit
        self._icon = None

    # ------------------------------------------------------------ 菜单动作
    def open_console(self, *_args) -> None:
        log.info("托盘：打开 %s", self.admin_url)
        webbrowser.open(self.admin_url)

    def copy_url(self, *_args) -> None:
        """URL 都是 ASCII，直接喂 clip.exe（不依赖 tkinter / 主线程）。"""
        try:
            subprocess.run(["clip"], input=self.admin_url.encode("ascii"),
                           check=False, timeout=5)
            self._notify("控制台地址已复制")
        except Exception as exc:  # noqa: BLE001
            log.warning("复制地址失败: %s", exc)

    def status_text(self) -> str:
        if not self.status_provider:
            return "状态不可用"
        try:
            data = self.status_provider()
        except Exception as exc:  # noqa: BLE001
            log.debug("读取状态失败: %s", exc)
            return "状态读取失败"
        owner = data.get("owner") or "空闲"
        latest = (data.get("vram") or {}).get("latest") or {}
        free = latest.get("free_mib")
        switches = (data.get("stats") or {}).get("switches") or {}
        parts = [f"占用 {owner}"]
        if free is not None:
            parts.append(f"空闲 {free} MiB")
        parts.append(f"切换 {switches.get('ok', 0)} 成功 / {switches.get('failed', 0)} 失败")
        return " · ".join(parts)

    def _notify(self, message: str) -> None:
        try:
            if self._icon is not None:
                self._icon.notify(message, "GPU Arbiter")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 主循环
    def run(self) -> None:
        try:
            import pystray
        except ImportError as exc:
            raise TrayUnavailable("未安装 pystray（pip install pystray）") from exc
        try:
            image = make_image()
        except Exception as exc:  # noqa: BLE001
            raise TrayUnavailable(f"Pillow 不可用: {exc}") from exc

        def _quit(icon, _item) -> None:
            log.info("托盘：退出")
            icon.stop()
            if self.on_quit:
                self.on_quit()

        menu = pystray.Menu(
            pystray.MenuItem("打开控制台", self.open_console, default=True),
            pystray.MenuItem(lambda _item: f"复制地址：{self.admin_url}", self.copy_url),
            pystray.MenuItem(lambda _item: self.status_text(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", _quit),
        )
        self._icon = pystray.Icon("gpu-arbiter", image, "GPU Arbiter", menu)
        self._icon.run(setup=self._setup)

    def _setup(self, icon) -> None:
        icon.visible = True
        try:
            icon.title = f"GPU Arbiter · {self.status_text()}"
        except Exception:  # noqa: BLE001
            pass

        def _refresh() -> None:
            while getattr(icon, "visible", False):
                try:
                    icon.title = f"GPU Arbiter · {self.status_text()}"
                    icon.update_menu()
                except Exception:  # noqa: BLE001
                    return
                threading.Event().wait(5)

        threading.Thread(target=_refresh, name="tray-refresh", daemon=True).start()
        log.info("托盘图标已就绪：%s", self.admin_url)
