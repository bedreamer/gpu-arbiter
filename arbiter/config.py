"""配置加载 / 校验 / 热更新。

配置文件是唯一事实来源；`PUT /api/config` 改完后立即写回磁盘，
进程重启不需要人工同步。
"""

from __future__ import annotations

import copy
import ipaddress
import json
import threading
from pathlib import Path
from typing import Any

# ---------- v0.2 旧配置推导用的「老默认拓扑」 ----------
# DEFAULTS 现在是空中台（0 服务），但这套老值不能丢：旧 config.json（没有 categories 段）
# 升级上来时仍按它推导，老客户端无感。只给 _derive_categories / _derive_listen_ports 读，
# 业务代码不要再引用它们。
LEGACY_BACKENDS: dict[str, Any] = {
    "comfy": {
        "base": "http://127.0.0.1:8188",
        "ws": "ws://127.0.0.1:8188",
        "health_path": "/system_stats",
        "busy_path": "/api/queue",
        # /api/queue 的两个计数（running/pending 是旧名兼容）
        "busy_fields": ["queue_running", "queue_pending", "running", "pending"],
        "unload_path": "/api/free",
        "unload_body": {"unload_models": True, "free_memory": True},
        "free_path": "/api/free",
        "free_body": {"unload_models": True, "free_memory": True},
        "need_free_mib": 12000,
        "gpu": 0,
        "label": "ComfyUI",
    },
    "strata": {
        "base": "http://127.0.0.1:8080",
        "ws": "ws://127.0.0.1:8080",
        "health_path": "/health",
        "unload_path": "/unload?wait=1",
        "unload_body": {},
        "busy_fields": [],  # 不判忙（忙时靠 409 重试到 deadline）
        "need_free_mib": 12000,
        "gpu": 0,
        "label": "Strata",
    },
    # tela 是独立视频生成进程（sfumato tela）：常驻显存，靠 /health 的 vram_loaded
    # 判断是否已加载、POST /free 卸载；没有 ws/busy_path 这类 ComfyUI 专有端点
    "tela": {
        "base": "http://127.0.0.1:8765",
        "health_path": "/health",
        # 判忙字段就读 /health（busy_path 留空 = 复用 health_path）
        "busy_fields": ["jobs_in_progress", "jobs_queued"],
        "unload_path": "/free",
        "unload_body": {},
        "need_free_mib": 12000,
        "gpu": 0,
        "label": "Tela",
    },
}

LEGACY_CATEGORIES: dict[str, Any] = {
    "llm": {
        "backend": "strata",
        "label": "LLM",
        "priority": 100,
        "need_free_mib": 12000,
        "max_inflight": 4,
        "max_queue": 64,
        "sniff": False,
        "enabled": True,
    },
    "image": {
        "backend": "comfy",
        "label": "图像生成",
        "priority": 80,
        "need_free_mib": 12000,
        "max_inflight": 2,
        "max_queue": 64,
        # 18088 是 gateway 唯一出口，只能靠嗅探分辨 image/video/audio
        "sniff": True,
        "enabled": True,
    },
    "video": {
        "backend": "comfy",
        "label": "视频生成",
        "priority": 60,
        "need_free_mib": 12000,
        "max_inflight": 1,
        "max_queue": 16,
        "sniff": False,
        "enabled": True,
    },
    "audio": {
        "backend": "comfy",
        "label": "语音合成",
        "priority": 40,
        # IndexTTS 实测占 ≈7.5 GB，按 8000 标定能少等几秒空转（附录 B）
        "need_free_mib": 8000,
        "max_inflight": 2,
        "max_queue": 64,
        "sniff": False,
        "enabled": True,
    },
    "tela": {
        "backend": "tela",
        "label": "Tela 视频",
        # 排在 video(60) 之后、audio(40) 之前：同为视频生成，但不与 comfy 的 video 抢优先级
        "priority": 55,
        "need_free_mib": 12000,
        "max_inflight": 1,
        "max_queue": 16,
        "sniff": False,
        "enabled": True,
    },
}

LEGACY_LISTEN_PORTS: dict[str, int] = {
    "llm": 18080,
    "image": 18088,
    "video": 18081,
    "audio": 18082,
    "tela": 18084,
}


DEFAULTS: dict[str, Any] = {
    # admin_host 留空 = 跟 host。要让控制台只在本机可用，就把它写成 127.0.0.1
    "listen": {
        "host": "127.0.0.1",
        "admin_host": "",
        "admin": 18099,
        # 类别 → 监听端口。空 = 还没有任何服务（中台从空状态起步，靠「添加服务」创建）
        "categories": {},
        "comfy": 18088,
        "strata": 18080,
    },
    # 访问控制：空 token = 不校验令牌；allow_admin_from 空列表 = 不限来源
    "security": {
        "token": "",
        "allow_admin_from": ["127.0.0.1", "::1"],
        "trusted_hosts": [],
    },
    # 服务表：空 = 0 个服务（中台从空状态起步，靠「添加服务」或手改本文件创建）。
    # backends.<name> 就是「服务协议」的声明：只要对方能提供 GET health_path（探活）+
    # POST unload_path（卸载），就能作为一个服务接进来，代码里不再按名字分支。
    # 可选字段：busy_path + busy_fields（判忙，任一字段非空即忙；busy_path 留空 = 复用 health_path）、
    #           free_path + free_body（同后端换类的轻量释放，留空 = 退化成 unload）。
    "backends": {},
    # 类别（业务语义）与后端（物理进程）分两层：类别决定端口/队列/并发/显存需求/优先级，
    # 后端决定卸载方式。任意时刻只有一个 owner_category。空 = 0 个服务。
    "categories": {},
    # 内容嗅探：只对 18088 的 POST /prompt 生效，命中规则表即判定类别
    "detect": {
        "enabled": True,
        "default_category": "image",
        "sticky_ttl_s": 600,
        "sticky_max": 512,
        # 规则按插入顺序匹配（audio 先），任一节点名命中即判定该类
        "rules": {
            "audio": [
                "IndexTTSEngineNode",
                "UnifiedTTSTextNode",
                "CosyVoiceEngineNode",
                "Qwen3TTSEngineNode",
                "F5TTSEngineNode",
                "SaveAudio",
            ],
            "video": ["MiniMaxH3", "LTXVScheduler", "WanVideo", "SVD", "SaveVideo"],
        },
    },
    "switch": {
        "queue_timeout_s": 900,
        "drain_timeout_s": 300,
        "vram_timeout_s": 90,
        "probe_timeout_s": 120,
        "poll_s": 0.5,
        # 攒批：跨后端切换 20–90s，一次多服务几个请求才摊得薄
        "batch_min": 3,
        "batch_window_s": 5,
        # 冷却：刚切完先稳一会儿，避免 image↔audio 高频互踩
        "cooldown_s": 30,
        # 防饿死：任何队列等超这个秒数就强制调度
        "starvation_s": 120,
        # 同后端换类后该窗口内的同类新请求并入当前批次，不再触发 free
        "same_backend_grace_s": 3,
    },
    # 0 = 关闭。>0 时，持有者空闲超过该秒数就主动卸载，把显存还给系统。
    # comfy/strata 是 v0.2 兼容键；写类别名（llm/image/video/audio）时类别键优先。
    "idle_unload_s": {"comfy": 0, "strata": 0, "tela": 0},
    # 自动卸载显存：把「切换 / 空闲时要不要主动卸载」做成可关的开关（默认全开 = 旧行为）。
    #   enabled       总闸，false ⇒ 所有场景视为关闭；手动 POST /api/unload 不受它影响。
    #   switch_cross  跨后端切换时是否卸载其他后端进程（_release_backend）。
    #   switch_same   同后端换类时是否 free() 释放显存。
    #   idle          空闲自动卸载是否生效（仍要 idle_unload_s > 0 才会触发）。
    #   categories    按类别覆盖：{"<类别名>": {"switch_cross"|"switch_same"|"idle": bool}}，
    #                 只写要覆盖的场景，缺省继承全局；键必须是 categories 里已有的类别名。
    "auto_unload": {
        "enabled": True,
        "switch_cross": True,
        "switch_same": True,
        "idle": True,
        "categories": {},
    },
    "ui": {"sample_interval_s": 1.0, "history_points": 180},
}

# auto_unload 可覆盖的场景名（也是 categories.<name> 下允许出现的键）。
SCENES = ("switch_cross", "switch_same", "idle")


def scene_enabled(cfg_data: dict, scene: str, category: str | None = None) -> bool:
    """某个自动卸载场景当前是否生效——判定逻辑的唯一实现。

    优先级：enabled 总闸 > 类别覆盖 > 全局场景开关 > 缺省 True。
    auto_unload 缺失或不是对象（旧配置 / 半截配置）一律当全开，保证升级前后行为一致；
    未知 scene 按「未配置即开启」处理，与缺省值语义一致。
    """
    auto = cfg_data.get("auto_unload") if isinstance(cfg_data, dict) else None
    if not isinstance(auto, dict):
        return True
    if not auto.get("enabled", True):
        return False
    categories = auto.get("categories")
    if category and isinstance(categories, dict):
        override = categories.get(category)
        # 只认显式写出的场景：没写的场景继承全局，而不是继承成 False。
        if isinstance(override, dict) and scene in override:
            return bool(override[scene])
    return bool(auto.get(scene, True))


# 允许通过 API 修改的键（避免远端改掉监听端口之类）
# 后端地址/路径类字段可以热改：Backend 每次读 cfg.backend(name)，无需重启。
BACKEND_EDITABLE = {
    "label", "base", "ws", "health_path", "busy_path", "busy_fields",
    "free_path", "free_body", "unload_path", "unload_body", "gpu", "need_free_mib",
}

# 类别可热改的字段：端口/backend/sniff 不在其中，改它们等于换拓扑，必须重启。
CATEGORY_EDITABLE = {"label", "need_free_mib", "max_inflight", "max_queue", "priority"}

EDITABLE = {
    "switch.queue_timeout_s",
    "switch.drain_timeout_s",
    "switch.vram_timeout_s",
    "switch.probe_timeout_s",
    "switch.batch_min",
    "switch.batch_window_s",
    "switch.cooldown_s",
    "switch.starvation_s",
    "switch.same_backend_grace_s",
    "detect.enabled",
    "detect.default_category",
    "detect.sticky_ttl_s",
    "detect.rules.audio",
    "detect.rules.video",
    "idle_unload_s.comfy",
    "idle_unload_s.strata",
    # 自动卸载：总闸 + 三个全局场景开关；每类别覆盖由 _editable_keys() 按实际类别补齐
    "auto_unload.enabled",
    "auto_unload.switch_cross",
    "auto_unload.switch_same",
    "auto_unload.idle",
    "security.token",
    "security.allow_admin_from",
} | {
    f"categories.{name}.{key}"
    for name in DEFAULTS["categories"]
    for key in CATEGORY_EDITABLE
} | {
    # 类别粒度的空闲卸载，优先于 comfy/strata 兼容键（§9.2）
    f"idle_unload_s.{name}" for name in DEFAULTS["categories"]
} | {
    f"backends.{name}.{key}"
    for name in DEFAULTS["backends"]
    for key in BACKEND_EDITABLE
}


def deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def flatten(data: dict, prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in data.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(flatten(value, path + "."))
        else:
            flat[path] = value
    return flat


# 值是 JSON 对象的可编辑字段（POST body）：flatten 会把它们展开成 "<键>.<子键>"，
# 白名单要按前缀认；其余可编辑键仍是整键精确匹配。
DICT_EDITABLE_FIELDS = ("unload_body", "free_body")


def _is_editable_path(path: str, allowed: set[str]) -> bool:
    """扁平化后的键是否落在可热更新白名单里（含 dict 型字段的子键）。"""
    if path in allowed:
        return True
    parts = path.split(".")
    if len(parts) >= 4 and parts[0] == "backends" and parts[2] in DICT_EDITABLE_FIELDS:
        return ".".join(parts[:3]) in allowed
    return False


def _as_float(value: Any, field: str) -> float:
    """宽松取数字：配置文件与表单里常见的 "600" 也接受，非法值直接报字段名。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{field} 必须是数字") from None


def _check_int(value: Any, field: str, low: int, high: int) -> int:
    """收紧成整数并检查范围；bool 不算整数（JSON true 不该被当成 1）。"""
    if isinstance(value, bool):
        raise ConfigError(f"{field} 必须是整数")
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{field} 必须是整数") from None
    if isinstance(value, float) and value != num:
        raise ConfigError(f"{field} 必须是整数")
    if not low <= num <= high:
        raise ConfigError(f"{field} 超出 {low}..{high}")
    return num


def _apply_legacy_compat(raw: dict[str, Any], data: dict[str, Any]) -> None:
    """旧配置（v0.2，没有 categories 段）按 §9.2 推导，老客户端升级后无感。

    只在「原始文件确实没写 categories、但写了旧结构」时推导：缺文件/空文件应当拿到
    完整默认值（4 类别），不能因为文件是空的就被降级成 2 类别。
    """
    if "categories" not in raw and ({"backends", "listen"} & set(raw)):
        _derive_categories(data)
    # 只有真有类别时才推导端口：空配置（0 服务）不能凭空多出 llm/image 两个端口。
    if "categories" not in (raw.get("listen") or {}) and data.get("categories"):
        _derive_listen_ports(data)


def _derive_categories(data: dict[str, Any]) -> None:
    """llm→strata、image→comfy 继承后端的 need_free_mib；其余类别一律不启用。

    旧配置早于 video/audio/tela，不能因为升级就把它们默默开起来。
    """
    backends = data.get("backends") or {}
    derived = copy.deepcopy(LEGACY_CATEGORIES)
    for name, backend in (("llm", "strata"), ("image", "comfy")):
        spec = derived[name]
        spec["backend"] = backend
        conf = backends.get(backend)
        if isinstance(conf, dict) and conf.get("need_free_mib") is not None:
            spec["need_free_mib"] = int(conf["need_free_mib"])
    for name, spec in derived.items():
        if name not in ("llm", "image"):
            spec["enabled"] = False
    data["categories"] = derived


def _derive_listen_ports(data: dict[str, Any]) -> None:
    """listen.comfy/strata 作为 image/llm 的端口别名（video/audio 沿用默认端口）。"""
    listen = data["listen"]
    ports = listen.setdefault("categories", {})
    defaults = LEGACY_LISTEN_PORTS
    ports["llm"] = int(listen.get("strata") or defaults["llm"])
    ports["image"] = int(listen.get("comfy") or defaults["image"])


class ConfigError(ValueError):
    """配置非法。"""


class Config:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.data: dict[str, Any] = copy.deepcopy(DEFAULTS)
        if self.path.exists():
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ConfigError("配置文件顶层必须是 JSON 对象")
            self.data = deep_merge(DEFAULTS, raw)
            # 兼容推导必须夹在中间：deep_merge 之后才有合并后的 backends/listen，
            # validate 之前才能校验推导出来的类别与端口。
            _apply_legacy_compat(raw, self.data)
        self.validate(self.data)

    # ---------- 读取 ----------
    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def backend(self, name: str) -> dict[str, Any]:
        return self.data["backends"][name]

    @property
    def backends(self) -> dict[str, dict[str, Any]]:
        return self.data["backends"]

    def category(self, name: str) -> dict[str, Any]:
        return self.data["categories"][name]

    @property
    def categories(self) -> dict[str, dict[str, Any]]:
        """全部类别（含未启用），顺序即配置里的声明顺序。"""
        return self.data["categories"]

    @property
    def enabled_categories(self) -> list[str]:
        """enabled=true 的类别名，按配置声明顺序——起监听口、算端点都用它。"""
        return [
            name for name, spec in self.data["categories"].items()
            if bool(spec.get("enabled", True))
        ]

    def port(self, category: str) -> int:
        return int(self.data["listen"]["categories"][category])

    def auto_unload_enabled(self, scene: str, category: str | None = None) -> bool:
        """当前配置下某个自动卸载场景是否生效（判定见模块级 scene_enabled）。"""
        return scene_enabled(self.data, scene, category)

    # ---------- 校验 ----------
    @staticmethod
    def validate(data: dict) -> None:
        """校验全量配置。分块实现：每块只关心自己那一段，报错信息带完整路径。"""
        Config._validate_backends(data)
        Config._validate_categories(data)
        Config._validate_auto_unload(data)
        Config._validate_detect(data)
        Config._validate_switch(data)
        Config._validate_listen(data)
        Config._validate_security(data)

    @staticmethod
    def _validate_backends(data: dict) -> None:
        # 0 个后端是合法状态：中台从空状态起步，靠「添加服务」创建
        for name, cfg in (data.get("backends") or {}).items():
            if not isinstance(cfg, dict):
                raise ConfigError(f"backends.{name} 必须是对象")
            if not str(cfg.get("base", "")).startswith(("http://", "https://")):
                raise ConfigError(f"backends.{name}.base 必须是 http(s) URL")
            _check_int(cfg.get("need_free_mib", 0), f"backends.{name}.need_free_mib", 0, 262144)
            if not cfg.get("health_path"):
                raise ConfigError(f"backends.{name}.health_path 必填")
            ws = str(cfg.get("ws") or "")
            if ws and not ws.startswith(("ws://", "wss://")):
                raise ConfigError(f"backends.{name}.ws 必须是 ws(s):// 地址")
            if not str(cfg.get("label") or "").strip():
                raise ConfigError(f"backends.{name}.label 不能为空")
            Config._validate_backend_protocol(name, cfg)

    @staticmethod
    def _validate_backend_protocol(name: str, cfg: dict) -> None:
        """服务协议字段（路径 / body / 判忙字段名）。

        这些字段决定「怎么跟这个服务说话」，写错了要到真正切换或卸载时才炸，
        所以加载期就拦住；空字符串是合法的回退写法（busy_path/free_path 空 = 用别的端点）。
        """
        for key in ("health_path", "unload_path", "busy_path", "free_path"):
            if key not in cfg:
                continue  # 未给出 → 用调用方的缺省（/health、/unload 等）
            value = cfg[key]
            if key in ("busy_path", "free_path") and value == "":
                continue  # 空 = 回退语义（busy_path 用 health_path，free_path 退化成 unload）
            if not isinstance(value, str) or not value.startswith("/"):
                raise ConfigError(f"backends.{name}.{key} 必须是以 / 开头的路径")
        for key in ("unload_body", "free_body"):
            if not isinstance(cfg.get(key, {}), dict):
                raise ConfigError(f"backends.{name}.{key} 必须是 JSON 对象")
        fields = cfg.get("busy_fields", [])
        if not isinstance(fields, list) or any(
            not isinstance(item, str) or not item.strip() for item in fields
        ):
            raise ConfigError(f"backends.{name}.busy_fields 必须是非空字符串列表")

    @staticmethod
    def _validate_categories(data: dict) -> None:
        """类别校验。0 个类别合法（空中台），有类别时逐项校验。"""
        cats = data.get("categories") or {}
        backends = data.get("backends") or {}
        for name, spec in cats.items():
            if not isinstance(spec, dict):
                raise ConfigError(f"categories.{name} 必须是对象")
            backend = str(spec.get("backend") or "")
            if backend not in backends:
                msg = f"categories.{name}.backend 未在 backends 中定义: {backend or '(空)'}"
                raise ConfigError(msg)
            if not str(spec.get("label") or "").strip():
                raise ConfigError(f"categories.{name}.label 不能为空")
            _check_int(spec.get("priority"), f"categories.{name}.priority", 0, 1000)
            _check_int(
                spec.get("need_free_mib"), f"categories.{name}.need_free_mib", 0, 262144
            )
            _check_int(spec.get("max_inflight"), f"categories.{name}.max_inflight", 1, 4096)
            _check_int(spec.get("max_queue"), f"categories.{name}.max_queue", 1, 65536)

    @staticmethod
    def _validate_auto_unload(data: dict) -> None:
        """校验 auto_unload 段。

        布尔字段只收真正的 bool：手改 json / 表单常把开关写成 "yes" 或 1，
        这类值在调度路径上会被隐式当真，静默跑出与界面显示相反的行为，宁可加载期就拒。
        """
        if "auto_unload" not in data:
            return  # 缺键 = 走 DEFAULTS 默认（全开），兼容旧配置
        auto = data["auto_unload"]
        if not isinstance(auto, dict):
            raise ConfigError("auto_unload 必须是对象")
        for key in ("enabled", "switch_cross", "switch_same", "idle"):
            if not isinstance(auto.get(key, True), bool):
                raise ConfigError(f"auto_unload.{key} 必须是布尔值")
        categories = auto.get("categories", {})
        if not isinstance(categories, dict):
            raise ConfigError("auto_unload.categories 必须是对象")
        known = data.get("categories") or {}
        for name, override in categories.items():
            if name not in known:
                raise ConfigError(f"auto_unload.categories.{name} 不是已知类别")
            if not isinstance(override, dict):
                raise ConfigError(f"auto_unload.categories.{name} 必须是对象")
            for scene, value in override.items():
                if scene not in SCENES:
                    msg = (
                        f"auto_unload.categories.{name}.{scene} 不是已知场景"
                        f"（可选: {', '.join(SCENES)}）"
                    )
                    raise ConfigError(msg)
                if not isinstance(value, bool):
                    msg = f"auto_unload.categories.{name}.{scene} 必须是布尔值"
                    raise ConfigError(msg)

    @staticmethod
    def _validate_detect(data: dict) -> None:
        det = data.get("detect") or {}
        if not isinstance(det, dict):
            raise ConfigError("detect 必须是对象")
        default = str(det.get("default_category") or "")
        known = data.get("categories") or {}
        # 0 个类别时没有可指的目标（default_category 留着旧值/空串都不算错）
        if known and default not in known:
            raise ConfigError(f"detect.default_category 不是已知类别: {default or '(空)'}")
        rules = det.get("rules") or {}
        if not isinstance(rules, dict):
            raise ConfigError("detect.rules 必须是对象")
        for name, values in rules.items():
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise ConfigError(f"detect.rules.{name} 必须是字符串列表")
        if _as_float(det.get("sticky_ttl_s", 0), "detect.sticky_ttl_s") < 0:
            raise ConfigError("detect.sticky_ttl_s 不能为负数")

    @staticmethod
    def _validate_switch(data: dict) -> None:
        sw = data.get("switch") or {}
        for key in (
            "queue_timeout_s", "drain_timeout_s", "vram_timeout_s", "probe_timeout_s", "poll_s"
        ):
            if _as_float(sw.get(key), f"switch.{key}") <= 0:
                raise ConfigError(f"switch.{key} 必须 > 0")
        # 调度参数允许 0（= 关闭该策略），只拦负数与非法类型
        for key in (
            "batch_min", "batch_window_s", "cooldown_s", "starvation_s", "same_backend_grace_s"
        ):
            if _as_float(sw.get(key), f"switch.{key}") < 0:
                raise ConfigError(f"switch.{key} 不能为负数")

    @staticmethod
    def _enabled_names(data: dict) -> list[str]:
        cats = data.get("categories") or {}
        return [
            name for name, spec in cats.items()
            if isinstance(spec, dict) and bool(spec.get("enabled", True))
        ]

    @staticmethod
    def _validate_listen(data: dict) -> None:
        listen = data["listen"]
        if not str(listen.get("host") or "").strip():
            raise ConfigError("listen.host 不能为空（0.0.0.0 = 监听所有网卡）")
        cat_ports = listen.get("categories") or {}
        ports = {"admin": _check_int(listen.get("admin"), "listen.admin", 1, 65535)}
        # 0 个类别时这个循环不执行：只校验 admin 端口
        for name in Config._enabled_names(data):
            ports[name] = _check_int(
                cat_ports.get(name), f"listen.categories.{name}", 1, 65535
            )
        if len(set(ports.values())) != len(ports):
            detail = ", ".join(f"{name}={port}" for name, port in ports.items())
            raise ConfigError(f"listen.admin 与各启用类别的端口必须互不相同: {detail}")

    @staticmethod
    def _validate_security(data: dict) -> None:
        sec = data.get("security") or {}
        token = str(sec.get("token") or "")
        if token and len(token) < 16:
            raise ConfigError("security.token 至少 16 个字符")
        for item in sec.get("allow_admin_from") or []:
            try:
                ipaddress.ip_network(str(item), strict=False)
            except ValueError as exc:
                raise ConfigError(f"security.allow_admin_from 非法网段: {item}") from exc

    # ---------- 热更新 ----------
    def _editable_keys(self) -> set[str]:
        """白名单 + 当前配置里动态出现的类别/后端字段。

        config.json 里手工加出来的类别（如 music → musicgen）不在 DEFAULTS 里，
        静态 EDITABLE 会把它挡在门外；这里按实际配置补齐，否则控制台保存参数
        会被 400「不可热更新」拦住。
        """
        extra: set[str] = set()
        for name in self.data.get("categories") or {}:
            for key in CATEGORY_EDITABLE:
                extra.add(f"categories.{name}.{key}")
            extra.add(f"idle_unload_s.{name}")
            for scene in SCENES:
                extra.add(f"auto_unload.categories.{name}.{scene}")
        for name in self.data.get("backends") or {}:
            for key in BACKEND_EDITABLE:
                extra.add(f"backends.{name}.{key}")
        return EDITABLE | extra

    def patch(self, patch: dict) -> dict:
        """深合并 + 只允许白名单键 + 写回磁盘。"""
        allowed = self._editable_keys()
        flat = flatten(patch)
        # dict 型字段（backends.<name>.unload_body / free_body）patch 进来会被 flatten
        # 展开成子键，白名单必须按前缀认，否则「可热改」的声明形同虚设。
        denied = sorted(key for key in flat if not _is_editable_path(key, allowed))
        if denied:
            raise ConfigError("以下配置不可热更新: " + ", ".join(denied))
        with self._lock:
            merged = deep_merge(self.data, patch)
            self.validate(merged)
            self.data = merged
            self.save()
            return self.data

    def save(self) -> None:
        self.path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def public(self) -> dict:
        """给前端看的配置（不含任何凭据类字段）。"""
        return copy.deepcopy(self.data)
