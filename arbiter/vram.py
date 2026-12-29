"""显存探测与采样。

优先 pynvml（微秒级），退回 nvidia-smi 子进程（约 60ms，1s 一次也能接受）。
任何探测失败都返回 None —— 上层据此跳过“等显存”校验，而不是误判为 0 卡死。
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import time
from collections import deque

log = logging.getLogger("arbiter.vram")

_NVML = None
try:  # 可选依赖，装了就快很多
    import pynvml

    pynvml.nvmlInit()
    _NVML = pynvml
except Exception:  # noqa: BLE001
    _NVML = None


def _query_nvml(gpu: int) -> dict | None:
    assert _NVML is not None
    handle = _NVML.nvmlDeviceGetHandleByIndex(gpu)
    mem = _NVML.nvmlDeviceGetMemoryInfo(handle)
    total = int(mem.total // (1024 * 1024))
    used = int(mem.used // (1024 * 1024))
    name = _NVML.nvmlDeviceGetName(handle)
    if isinstance(name, bytes):
        name = name.decode("utf-8", "replace")
    return {"total_mib": total, "used_mib": used, "free_mib": total - used, "name": name}


def _query_smi(gpu: int) -> dict | None:
    if not shutil.which("nvidia-smi"):
        return None
    out = subprocess.run(
        [
            "nvidia-smi", "-i", str(gpu),
            "--query-gpu=memory.total,memory.used,name",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True, text=True, timeout=8,
    )
    if out.returncode != 0 or not out.stdout.strip():
        return None
    parts = [p.strip() for p in out.stdout.strip().splitlines()[0].split(",")]
    total, used = int(parts[0]), int(parts[1])
    return {
        "total_mib": total, "used_mib": used,
        "free_mib": total - used, "name": ",".join(parts[2:]) or "GPU",
    }


def query(gpu: int = 0) -> dict | None:
    """返回 {total_mib, used_mib, free_mib, name}；不可用返回 None。"""
    for fn in (_query_nvml, _query_smi):
        if fn is _query_nvml and _NVML is None:
            continue
        try:
            info = fn(gpu)
            if info:
                return info
        except Exception as exc:  # noqa: BLE001
            log.debug("显存探测失败(%s): %s", fn.__name__, exc)
    return None


class VramMonitor:
    """后台按固定间隔采样，保留一段环形历史给控制台画曲线。"""

    def __init__(self, gpu: int = 0, interval: float = 1.0, points: int = 180):
        self.gpu = gpu
        self.interval = interval
        self.series: deque[dict] = deque(maxlen=points)
        self.latest: dict | None = None
        self.samples = 0
        self._task: asyncio.Task | None = None

    def sample_once(self) -> dict | None:
        info = query(self.gpu)
        self.samples += 1
        if info:
            self.latest = info
            self.series.append({"t": round(time.time(), 3), "free": info["free_mib"],
                                "used": info["used_mib"]})
        return info

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.sample_once)
            except Exception as exc:  # noqa: BLE001
                log.warning("采样异常: %s", exc)
            await asyncio.sleep(self.interval)

    def start(self) -> None:
        if not self._task:
            self._task = asyncio.create_task(self.run(), name="vram-monitor")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def snapshot(self) -> dict:
        return {
            "gpu": self.gpu,
            "latest": self.latest,
            "series": list(self.series),
            "interval_s": self.interval,
            "samples": self.samples,
        }
