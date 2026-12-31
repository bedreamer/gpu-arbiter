"""显存探测与采样。

优先 pynvml（微秒级），退回 nvidia-smi 子进程（约 60ms，1s 一次也能接受）。
任何探测失败都返回 None —— 上层据此跳过“等显存”校验，而不是误判为 0 卡死。
"""

from __future__ import annotations

import asyncio
import logging
import re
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


# --------------------------------------------------------------------------- nvidia-smi 明细
# 控制台「显存」视图要的两块数据：整卡明细（query-gpu 一行 CSV）与进程清单（裸 nvidia-smi 的
# Processes 表）。跟上面的 query() 分开：query() 是调度器「等显存」的热路径（pynvml 优先、
# 1s 一次），这两个函数只服务控制台，走 nvidia-smi 子进程 —— Windows 上 pynvml 拿不到
# 进程与功耗，WDDM 下连 used_memory 也只有 N/A。所以这里不碰 pynvml，也不改 query()。
#
# 超时预算：两次调用最坏 4s + 4s = 8s（契约要求总超时 ≤ 8s）。
_SMI_TIMEOUT_S = 4.0

# 11 列，下标与 query_detail 里的取值一一对应
_DETAIL_QUERY = (
    "--query-gpu=index,name,driver_version,memory.total,memory.used,memory.free,"
    "utilization.gpu,temperature.gpu,fan.speed,power.draw,power.limit"
)

# nvidia-smi 裸输出的 Processes 表行（实测）：
# |    0   N/A  N/A            5348      C   ...pData\Local\tela\bin\tela.exe      N/A      |
# |    0   N/A  N/A            2084    C+G   ...in\git-credential-manager.exe      N/A      |
# 列：GPU / GI / CI / PID / Type(C|C+G|G) / Process name / GPU Memory Usage
_PROC_RE = re.compile(r"^\|\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(C\+G|C|G)\s+(.+?)\s+(\S+)\s*\|$")
_MIB_RE = re.compile(r"^(\d+)\s*MiB$")


def _smi(args: list[str]) -> str | None:
    """跑一次 nvidia-smi 取 stdout；没装 / 超时 / 非 0 退出一律 None（只记 debug）。"""
    if not shutil.which("nvidia-smi"):
        log.debug("nvidia-smi 不存在，跳过 %s", " ".join(args))
        return None
    try:
        out = subprocess.run(
            ["nvidia-smi", *args], capture_output=True, text=True, timeout=_SMI_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001  文件不存在 / 超时 / 权限不足都算「不可用」
        log.debug("nvidia-smi %s 失败: %s", " ".join(args), exc)
        return None
    if out.returncode != 0:
        log.debug("nvidia-smi %s 退出码 %s: %s", " ".join(args), out.returncode,
                  (out.stderr or "").strip()[:200])
        return None
    return out.stdout or ""


def _num(text: str) -> float | None:
    """nvidia-smi 的数值列 → float；`[N/A]` / `[Not Supported]` 之类一律 None。"""
    try:
        return float(text.strip())
    except (TypeError, ValueError, AttributeError):
        return None


def _int_or_none(text: str) -> int | None:
    value = _num(text)
    return None if value is None else int(value)


def query_detail(gpu: int = 0) -> dict | None:
    """整卡明细：型号 / 驱动 / 显存 / 利用率 / 温度 / 风扇 / 功耗。

    解析 `nvidia-smi --query-gpu=... --format=csv,noheader,nounits -i <gpu>` 的一行输出；
    不可用（没装 nvidia-smi / 非 0 退出 / 输出解析不了）返回 None。
    数值列可能是 `[N/A]`（无风扇的卡、受限容器），解析失败就置 None —— 不抛。
    """
    out = _smi([_DETAIL_QUERY, "--format=csv,noheader,nounits", "-i", str(gpu)])
    if out is None:
        return None
    line = next((ln for ln in out.splitlines() if ln.strip()), "")
    parts = [p.strip() for p in line.split(",")]
    # 11 列：index / name / driver / 8 个数值列。name 里若带逗号（"NVIDIA A100, 80GB"），
    # 数值列仍固定在最后 8 个，所以按「尾部 9 列」切，中间剩下的都归 name。
    if len(parts) < 11:
        log.debug("nvidia-smi 明细输出解析不了: %r", line[:200])
        return None
    tail = parts[-9:]
    index = _int_or_none(parts[0])
    total, used, free = (_int_or_none(t) for t in tail[1:4])
    util, temp, fan = (_int_or_none(t) for t in tail[4:7])
    return {
        "index": gpu if index is None else index,
        "name": ", ".join(parts[1:-9]) or "GPU",
        "driver": tail[0],
        "total_mib": total,
        "used_mib": used,
        "free_mib": free,
        "util_pct": util,
        "temp_c": temp,
        "fan_pct": fan,
        "power_w": _num(tail[7]),
        "power_limit_w": _num(tail[8]),
    }


def _short_name(name: str) -> str:
    """进程名取最后一段路径（`...pData\\Local\\tela\\bin\\tela.exe` → `tela.exe`）。"""
    short = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return short or name


def query_processes(gpu: int = 0) -> list[dict] | None:
    """Processes 表里的进程清单（nvidia-smi 裸输出那张表，不是 query 接口）。

    返回 `[{"pid", "name", "short", "type", "used_mib"}]`；不可用返回 None ——
    与「确实没有进程」的空列表 `[]` 区分开（前端两种提示不一样）。
    `used_mib` 只认 `<n>MiB`：Windows WDDM 下这一列通常是 N/A → None。
    """
    out = _smi(["-i", str(gpu)])
    if out is None:
        return None
    procs: list[dict] = []
    for line in out.splitlines():
        match = _PROC_RE.match(line.rstrip())
        if not match:
            continue
        pid, kind, name, mem = match.groups()
        used = _MIB_RE.match(mem)
        procs.append({
            "pid": int(pid),
            "name": name.strip(),
            "short": _short_name(name.strip()),
            "type": kind,
            "used_mib": int(used.group(1)) if used else None,
        })
    return procs


def _guarded(fn, gpu: int):
    """调一次查询函数；万一它自己没兜住，这里再兜一次（契约：不许抛给调用方）。"""
    try:
        return fn(gpu)
    except Exception as exc:  # noqa: BLE001
        log.debug("显存快照失败(%s, gpu=%s): %s", fn.__name__, gpu, exc)
        return None


def snapshot_all(gpu: int = 0) -> dict:
    """控制台「显存」视图的一次完整快照：整卡明细 + 进程清单 + 是否拿得到单进程显存。

    永不抛：两次 nvidia-smi 各自失败就各自 None，调用方拿到的是 200 + `ok=False`，
    而不是 500。`per_process_memory=False` 说明这个平台拿不到单进程显存（WDDM）。
    """
    detail = _guarded(query_detail, gpu)
    processes = _guarded(query_processes, gpu)
    return {
        "ok": detail is not None,
        "gpu": gpu,
        "detail": detail,
        "processes": processes,
        "per_process_memory": any(p.get("used_mib") is not None for p in (processes or [])),
        "ts": round(time.time(), 3),
    }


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
