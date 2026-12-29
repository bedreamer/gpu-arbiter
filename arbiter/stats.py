"""累计统计：切换次数、调用次数（成功 / 失败 / 被拒），带轻量落盘。

v0.3 起统计维度从「后端」改为「类别」（llm/image/video/audio）：后端只有两个，
类别才是用户能理解的调度单位；后端维度的汇总在 ``Arbiter.status()`` 里现算。

设计取舍：

* 只记计数与耗时，**不记请求内容**（不碰 prompt / 图像，隐私友好）；
* 变更打脏标记，后台每 30s flush 一次，进程退出再 flush 一次；
* 文件损坏或不可写都不影响服务，降级为纯内存统计；
* 统计文件与 `config.json` 同目录（`stats.json`），已加入 .gitignore。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from copy import deepcopy
from pathlib import Path

log = logging.getLogger("arbiter.stats")

# v1 按后端键、v2 按类别键；加载时丢弃不在当前维度里的旧键，避免控制台出现幽灵行
VERSION = 2


def _empty_requests() -> dict:
    return {
        "total": 0,
        "ok": 0,
        "client_error": 0,   # 4xx：客户端/网关参数问题
        "server_error": 0,   # 5xx 或连接失败
        "rejected": 0,       # 切换失败 / 排队超时 / 队列满，请求没打到后端
        "latency_ms_total": 0.0,
        "latency_ms_max": 0.0,
        "last_at": 0.0,
    }


def _empty_bucket() -> dict:
    return {"ok": 0, "failed": 0, "seconds_total": 0.0}


def _empty_switches() -> dict:
    return {
        "total": 0,
        "ok": 0,
        "failed": 0,
        "seconds_total": 0.0,
        "seconds_max": 0.0,
        "by_pair": {},       # "image->audio": {ok, failed, seconds_total}
        "by_kind": {         # cross = 跨后端（卸进程），same = 同后端换类（只 free）
            "cross": _empty_bucket(),
            "same": _empty_bucket(),
        },
        "last_at": 0.0,
    }


def _empty() -> dict:
    now = time.time()
    return {
        "version": VERSION,
        "since": now,
        "switches": _empty_switches(),
        "requests": {},
        "updated_at": now,
    }


class Stats:
    def __init__(self, path: Path | str | None, names: list[str]):
        self.path = Path(path) if path else None
        self.names = list(names)          # 类别名
        self.data = _empty()
        self.dirty = False
        for name in self.names:
            self.data["requests"][name] = _empty_requests()
        existed = bool(self.path and self.path.exists())
        self._load()
        if not existed:
            self.save()   # 首次启动落一个基线文件，便于查看/备份

    # 兼容旧调用名：外部仍可能传 backends=
    @property
    def backends(self) -> list[str]:
        return self.names

    # ---------------------------------------------------------------- 持久化
    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log.warning("统计文件读取失败，按空统计启动: %s", exc)
            return
        if not isinstance(raw, dict):
            return

        merged = _empty()
        merged["since"] = float(raw.get("since") or merged["since"])
        merged["updated_at"] = float(raw.get("updated_at") or merged["updated_at"])

        switches = _empty_switches()
        switches.update({k: v for k, v in (raw.get("switches") or {}).items()
                         if k in switches})
        # by_pair / by_kind 是嵌套结构，单独收口，避免把旧格式的垃圾字段带进来
        switches["by_pair"] = {
            str(k): {**_empty_bucket(), **v}
            for k, v in (raw.get("switches") or {}).get("by_pair", {}).items()
            if isinstance(v, dict)
        }
        by_kind = (raw.get("switches") or {}).get("by_kind") or {}
        switches["by_kind"] = {
            kind: {**_empty_bucket(), **(by_kind.get(kind) or {})}
            for kind in ("cross", "same")
        }
        merged["switches"] = switches

        requests = {}
        dropped = 0
        for name, item in (raw.get("requests") or {}).items():
            if name not in self.names:
                dropped += 1
                continue      # v1 的 comfy/strata 键在这里丢弃
            base = _empty_requests()
            if isinstance(item, dict):
                base.update({k: v for k, v in item.items() if k in base})
            requests[name] = base
        for name in self.names:
            requests.setdefault(name, _empty_requests())
        merged["requests"] = requests
        self.data = merged
        log.info("统计已载入 %s（切换 %s 次，调用 %s 次%s）", self.path,
                 switches["total"], sum(i["total"] for i in requests.values()),
                 f"，丢弃 {dropped} 个旧维度键" if dropped else "")

    def save(self) -> None:
        if not self.path:
            self.dirty = False
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            self.data["updated_at"] = time.time()
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            self.dirty = False
        except Exception as exc:  # noqa: BLE001
            log.warning("统计落盘失败（继续用内存统计）: %s", exc)

    async def flusher(self, interval: float = 30.0) -> None:
        while True:
            await asyncio.sleep(interval)
            if self.dirty:
                self.save()

    # ---------------------------------------------------------------- 记录
    def record_request(self, name: str, status_code: int | None,
                       latency_ms: float = 0.0, rejected: bool = False) -> None:
        item = self.data["requests"].setdefault(name, _empty_requests())
        item["total"] += 1
        if rejected:
            item["rejected"] += 1
        elif status_code is None:
            item["server_error"] += 1
        elif 200 <= status_code < 400:
            item["ok"] += 1
        elif 400 <= status_code < 500:
            item["client_error"] += 1
        else:
            item["server_error"] += 1
        latency_ms = max(0.0, float(latency_ms or 0.0))
        item["latency_ms_total"] += latency_ms
        item["latency_ms_max"] = max(item["latency_ms_max"], latency_ms)
        item["last_at"] = time.time()
        self.dirty = True

    def record_switch(self, src: str | None, dst: str, ok: bool,
                      seconds: float, cross: bool = True) -> None:
        """src/dst 是类别名；cross=False 表示同后端换类（只 free 不卸进程）。"""
        sw = self.data["switches"]
        sw["total"] += 1
        sw["ok" if ok else "failed"] += 1
        if ok:
            sw["seconds_total"] += seconds
            sw["seconds_max"] = max(sw["seconds_max"], seconds)

        pair = f"{src or 'idle'}->{dst}"
        entry = sw["by_pair"].setdefault(pair, _empty_bucket())
        entry["ok" if ok else "failed"] += 1
        if ok:
            entry["seconds_total"] += seconds

        kind = "cross" if cross else "same"
        bucket = sw["by_kind"].setdefault(kind, _empty_bucket())
        bucket["ok" if ok else "failed"] += 1
        if ok:
            bucket["seconds_total"] += seconds

        sw["last_at"] = time.time()
        self.dirty = True

    # ---------------------------------------------------------------- 读取
    def snapshot(self) -> dict:
        data = deepcopy(self.data)
        for item in data["requests"].values():
            total = item["total"] or 1
            item["latency_ms_avg"] = round(item["latency_ms_total"] / total, 1)
            item["latency_ms_max"] = round(item["latency_ms_max"], 1)
            item["success_rate"] = (round(item["ok"] / total * 100, 1)
                                    if item["total"] else None)
        sw = data["switches"]
        sw["seconds_avg"] = round(sw["seconds_total"] / sw["ok"], 2) if sw["ok"] else None
        sw["seconds_max"] = round(sw["seconds_max"], 2)
        sw["success_rate"] = round(sw["ok"] / sw["total"] * 100, 1) if sw["total"] else None
        for bucket in sw["by_kind"].values():
            bucket["seconds_avg"] = (
                round(bucket["seconds_total"] / bucket["ok"], 2) if bucket["ok"] else None)
        data["uptime_s"] = round(time.time() - data["since"], 1)
        data["requests_total"] = sum(i["total"] for i in data["requests"].values())
        return data

    def reset(self) -> dict:
        since = time.time()
        self.data = _empty()
        self.data["since"] = since
        for name in self.names:
            self.data["requests"][name] = _empty_requests()
        self.dirty = True
        self.save()
        return self.snapshot()
