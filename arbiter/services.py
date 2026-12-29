"""服务模板 + 服务管理：把「添加 / 编辑 / 删除一个服务」的配置与运行期动作收在这里。

一个服务 = 一个类别（``categories.<name>``）+ 一个后端（``backends.<name>``）+ 一个监听
端口（``listen.categories.<name>``）。api.py 只做 HTTP 层的参数与错误码映射；模板、校验、
端口分配、热生效都在本模块。

契约（第三轮共享契约第 2、3 条）：
* TEMPLATES 7 个：text2image / text2video / llm / tts / music / tela / generic；
* GET /api/services 的字段：name,label,port,base,health_path,unload_path,busy_fields,
  free_path,priority,need_free_mib,max_inflight,max_queue,sniff,enabled,owner,healthy,urls。
"""

from __future__ import annotations

import contextlib
import copy
import logging
import re
from typing import Any

from .config import Config
from .netinfo import build_endpoints

log = logging.getLogger("arbiter.services")

__all__ = [
    "TEMPLATES",
    "ServiceError",
    "template_list",
    "next_free_port",
    "build_service_payload",
    "create_service",
    "delete_service",
    "patch_service",
    "list_services",
]

# 服务名同时是类别名 / 后端名 / listen.categories 的键：只收小写字母开头、2~32 位。
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
PORT_MIN = 18080
PORT_MAX = 18199


class ServiceError(ValueError):
    """服务管理错误：带 HTTP 状态码（api 层据此回 400 / 404 / 409）。

    继承 ValueError 是为了满足契约「非法抛 ValueError（带中文原因）」，
    ``status`` 让 HTTP 层不必再猜该回哪个码。
    """

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _comfy_backend() -> dict:
    """ComfyUI 协议（文生图 / 文生视频 / 语音合成共用）。"""
    return {
        "health_path": "/system_stats",
        "unload_path": "/api/free",
        "unload_body": {"unload_models": True, "free_memory": True},
        "busy_path": "/api/queue",
        "busy_fields": ["queue_running", "queue_pending", "running", "pending"],
        "free_path": "/api/free",
        "free_body": {"unload_models": True, "free_memory": True},
    }


# 预置模板：添加向导选一个 → 字段从模板带出，用户可再改。
# 字段逐字按第三轮共享契约（不得改名/改结构）。
TEMPLATES: dict[str, dict] = {
    "text2image": {
        "id": "text2image",
        "label": "文生图",
        "hint": "ComfyUI 协议：/system_stats 探活、/api/queue 判忙、/api/free 卸载",
        "backend": _comfy_backend(),
        "category": {"priority": 80, "need_free_mib": 12000, "max_inflight": 2,
                     "max_queue": 64, "sniff": True},
    },
    "text2video": {
        "id": "text2video",
        "label": "文生视频",
        "hint": "ComfyUI 协议：/system_stats 探活、/api/queue 判忙、/api/free 卸载",
        "backend": _comfy_backend(),
        "category": {"priority": 60, "need_free_mib": 12000, "max_inflight": 1,
                     "max_queue": 16, "sniff": False},
    },
    "llm": {
        "id": "llm",
        "label": "LLM",
        "hint": "OpenAI 兼容：/health 探活、/unload?wait=1 卸载",
        "backend": {"health_path": "/health", "unload_path": "/unload?wait=1",
                    "busy_fields": []},
        "category": {"priority": 100, "need_free_mib": 12000, "max_inflight": 4,
                     "max_queue": 64, "sniff": False},
    },
    "tts": {
        "id": "tts",
        "label": "语音合成",
        "hint": "ComfyUI 协议：/system_stats 探活、/api/queue 判忙、/api/free 卸载",
        "backend": _comfy_backend(),
        "category": {"priority": 40, "need_free_mib": 8000, "max_inflight": 2,
                     "max_queue": 64, "sniff": False},
    },
    "music": {
        "id": "music",
        "label": "音乐生成",
        "hint": "OpenAI 风格：/health 探活、/unload?wait=1 卸载",
        "backend": {"health_path": "/health", "unload_path": "/unload?wait=1",
                    "busy_fields": []},
        "category": {"priority": 50, "need_free_mib": 9000, "max_inflight": 1,
                     "max_queue": 16, "sniff": False},
    },
    "tela": {
        "id": "tela",
        "label": "Tela 视频",
        "hint": "Tela：/health 的 jobs_in_progress/jobs_queued 判忙、/free 卸载",
        "backend": {"health_path": "/health", "unload_path": "/free",
                    "busy_fields": ["jobs_in_progress", "jobs_queued"]},
        "category": {"priority": 55, "need_free_mib": 12000, "max_inflight": 1,
                     "max_queue": 16, "sniff": False},
    },
    "generic": {
        "id": "generic",
        "label": "通用服务",
        "hint": "/health 探活、/unload 卸载",
        "backend": {"health_path": "/health", "unload_path": "/unload", "busy_fields": []},
        "category": {"priority": 50, "need_free_mib": 8000, "max_inflight": 1,
                     "max_queue": 16, "sniff": False},
    },
}

# 模板没写、body 也没给时的兜底（共享契约第 3 条）。
BACKEND_DEFAULTS: dict[str, Any] = {
    "health_path": "/health",
    "unload_path": "/unload",
    "unload_body": {},
    "busy_path": "",
    "busy_fields": [],
    "free_path": "",
    "free_body": {},
}
CATEGORY_DEFAULTS: dict[str, Any] = {
    "priority": 50,
    "need_free_mib": 8000,
    "max_inflight": 1,
    "max_queue": 16,
    "sniff": False,
}

# PATCH /api/services/{name} 允许改的字段（与共享契约第 3 条一致）。
PATCH_CATEGORY_FIELDS = ("label", "priority", "need_free_mib", "max_inflight", "max_queue")
PATCH_BACKEND_FIELDS = ("base", "health_path", "unload_path", "unload_body",
                        "busy_path", "busy_fields", "free_path", "free_body")


def template_list() -> list[dict]:
    """GET /api/service-templates：7 个模板（深拷贝，调用方随便改不影响常量）。"""
    return [copy.deepcopy(t) for t in TEMPLATES.values()]


def _used_ports(cfg: Config) -> set[int]:
    """已被占用的端口：listen.categories 的值 + listen.admin。"""
    listen = cfg.get("listen") or {}
    used: set[int] = set()
    for value in (listen.get("categories") or {}).values():
        with contextlib.suppress(TypeError, ValueError):
            used.add(int(value))
    with contextlib.suppress(TypeError, ValueError):
        if listen.get("admin") is not None:
            used.add(int(listen["admin"]))
    return used


def next_free_port(cfg: Config) -> int:
    """从 18080 起找第一个没被占用的端口（上限 18199）。"""
    used = _used_ports(cfg)
    for port in range(PORT_MIN, PORT_MAX + 1):
        if port not in used:
            return port
    raise ServiceError(f"没有空闲端口可用（{PORT_MIN}..{PORT_MAX} 已占满）")


def _resolve_port(cfg: Config, raw: Any) -> int:
    """body.port：留空 = 自动分配；给了就必须是没被占用的合法端口。"""
    if raw is None or raw == "":
        return next_free_port(cfg)
    if isinstance(raw, bool):
        raise ServiceError("port 必须是整数")
    try:
        port = int(raw)
    except (TypeError, ValueError):
        raise ServiceError("port 必须是整数") from None
    if not 1 <= port <= 65535:
        raise ServiceError("port 超出 1..65535")
    if port in _used_ports(cfg):
        raise ServiceError(f"端口 {port} 已被占用", 409)
    return port


def _pick(body: dict, tpl: dict, key: str, default: Any) -> Any:
    """字段优先级：body 显式给 > 模板 > 默认。"""
    if body.get(key) is not None:
        return copy.deepcopy(body[key])
    if key in tpl:
        return copy.deepcopy(tpl[key])
    return copy.deepcopy(default)


def _build_backend(base: str, label: str, body: dict, tpl: dict) -> dict:
    spec: dict[str, Any] = {"base": base, "label": label}
    for key, default in BACKEND_DEFAULTS.items():
        spec[key] = _pick(body, tpl, key, default)
    return spec


def _build_category(name: str, label: str, body: dict, tpl: dict) -> dict:
    spec: dict[str, Any] = {"backend": name, "label": label, "enabled": True}
    for key, default in CATEGORY_DEFAULTS.items():
        spec[key] = _pick(body, tpl, key, default)
    if not isinstance(spec["sniff"], bool):
        raise ServiceError("sniff 必须是布尔值")
    return spec


def build_service_payload(cfg: Config, body: dict) -> dict:
    """把 POST /api/services 的 body 合并成可写入配置的 payload。

    返回 ``{"name","label","port","backend":{...},"category":{...}}``；
    非法输入抛 ServiceError（ValueError 子类，带中文原因与 HTTP 状态码）。
    """
    if not isinstance(body, dict):
        raise ServiceError("请求体必须是 JSON 对象")
    name = str(body.get("name") or "").strip()
    if name == "none":
        raise ServiceError("name 不能是 none（保留字）")
    if not NAME_RE.match(name):
        raise ServiceError("name 非法：须匹配 ^[a-z][a-z0-9_-]{1,31}$（小写字母开头，2~32 位）")
    if name in cfg.categories or name in cfg.backends:
        raise ServiceError(f"服务已存在: {name}", 409)

    template = str(body.get("template") or "").strip()
    if template and template not in TEMPLATES:
        raise ServiceError(f"未知模板: {template}")
    tpl = TEMPLATES.get(template) or {}

    base = str(body.get("base") or "").strip()
    if not base.startswith(("http://", "https://")):
        raise ServiceError("base 必填，且必须是 http:// 或 https:// 开头的地址")

    label = str(body.get("label") or tpl.get("label") or name).strip()
    return {
        "name": name,
        "label": label,
        "port": _resolve_port(cfg, body.get("port")),
        "backend": _build_backend(base, label, body, tpl.get("backend") or {}),
        "category": _build_category(name, label, body, tpl.get("category") or {}),
    }


def _fix_detect_default(data: dict, prefer: str | None = None) -> None:
    """detect.default_category 必须是已知类别；空中台时它可能还留着旧值（如 image）。

    加/删服务后若它不再指向任何类别，就改指本次新增的（或第一个）类别，
    否则 Config.validate 会拒掉这次改动。
    """
    cats = data.get("categories") or {}
    det = data.setdefault("detect", {})
    if not cats:
        return
    if str(det.get("default_category") or "") in cats:
        return
    det["default_category"] = prefer if prefer in cats else next(iter(cats))


def _apply_create(data: dict, payload: dict) -> None:
    name = payload["name"]
    data.setdefault("backends", {})[name] = payload["backend"]
    data.setdefault("categories", {})[name] = payload["category"]
    data.setdefault("listen", {}).setdefault("categories", {})[name] = payload["port"]
    _fix_detect_default(data, name)


def _apply_delete(data: dict, name: str) -> None:
    cats = data.get("categories") or {}
    backend_name = (cats.get(name) or {}).get("backend")
    cats.pop(name, None)
    ((data.get("listen") or {}).get("categories") or {}).pop(name, None)
    if backend_name and backend_name in (data.get("backends") or {}):
        still_used = any(spec.get("backend") == backend_name for spec in cats.values())
        if not still_used:
            data["backends"].pop(backend_name, None)
    # auto_unload.categories 的键必须是已知类别：服务没了，它的覆盖也得跟着删。
    auto = data.get("auto_unload")
    if isinstance(auto, dict) and isinstance(auto.get("categories"), dict):
        auto["categories"].pop(name, None)
    _fix_detect_default(data)


def _commit(cfg: Config, mutate) -> None:
    """在 cfg 的锁内「深拷贝 → 改 → 校验 → 落盘」；校验失败不动 cfg.data。

    为什么不用 cfg.patch()：热更新白名单只认「当前已存在的类别/后端」
    （_editable_keys 按现有 categories 展开），新类别名天生不在白名单里。
    所以新建/删除走这里，校验与落盘口径与 patch 一致（Config.validate + save）。
    """
    with cfg._lock:                      # noqa: SLF001  与 Config.patch 共用同一把锁
        data = copy.deepcopy(cfg.data)
        mutate(data)
        Config.validate(data)
        cfg.data = data
        cfg.save()


def _service_view(cfg: Config, arb: Any, name: str,
                  urls: list[str] | None = None) -> dict:
    """一个服务的展示视图（GET /api/services 的条目，也是 POST/PATCH 的返回）。"""
    spec = cfg.category(name)
    backend_name = str(spec.get("backend") or "")
    backend = cfg.backends.get(backend_name) or {}
    healthy = None
    if arb is not None:
        svc = getattr(arb, "backends", {}).get(backend_name)
        probe = getattr(svc, "last_probe", None) if svc is not None else None
        if isinstance(probe, dict):
            healthy = bool(probe.get("ok"))
    if urls is None:
        urls = build_endpoints(cfg).get(name, [])
    return {
        "name": name,
        "label": spec.get("label") or name,
        "port": cfg.port(name),
        "base": backend.get("base", ""),
        "health_path": backend.get("health_path", ""),
        "unload_path": backend.get("unload_path", ""),
        "busy_fields": list(backend.get("busy_fields") or []),
        "free_path": backend.get("free_path", ""),
        "priority": spec.get("priority"),
        "need_free_mib": spec.get("need_free_mib"),
        "max_inflight": spec.get("max_inflight"),
        "max_queue": spec.get("max_queue"),
        "sniff": bool(spec.get("sniff")),
        "enabled": bool(spec.get("enabled", True)),
        "owner": bool(arb is not None and getattr(arb, "owner_category", None) == name),
        "healthy": healthy,
        "urls": urls,
    }


def list_services(cfg: Config, arb: Any) -> list[dict]:
    """GET /api/services：配置 + 运行期状态（owner / healthy / urls）。"""
    urls = build_endpoints(cfg)
    return [_service_view(cfg, arb, name, urls.get(name, [])) for name in cfg.categories]


async def create_service(cfg: Config, body: dict, runtime: Any = None,
                         arb: Any = None) -> dict:
    """新建一个服务：写配置三处 → 加 arbiter 队列/后端 → 起代理口（热生效）。"""
    payload = build_service_payload(cfg, body)
    name = payload["name"]
    _commit(cfg, lambda data: _apply_create(data, payload))
    try:
        add = getattr(arb, "add_category", None)
        if callable(add):
            add(name)
        if runtime is not None:
            await runtime.add_category(name)
    except Exception as exc:
        # 运行期没起来就别把配置留在半截：回滚三处配置 + arbiter 里的类别。
        with contextlib.suppress(Exception):
            _commit(cfg, lambda data: _apply_delete(data, name))
        with contextlib.suppress(Exception):
            remover = getattr(arb, "remove_category", None)
            if callable(remover):
                remover(name)
        # 端口被外部占用 / 代理口起不来 → 409 + {"error"}（不要裸 RuntimeError 变 500）。
        raise ServiceError(f"启动代理口失败（端口可能被占用）: {exc}", 409) from exc
    log.info("新增服务 %s（端口 %s，base=%s）", name, payload["port"],
             payload["backend"].get("base"))
    return _service_view(cfg, arb, name)


async def delete_service(cfg: Config, name: str, runtime: Any = None,
                         arb: Any = None) -> None:
    """删除一个服务：owner 先卸载 → 停代理口 → 删配置三处 → 删 arbiter 类别。"""
    if name not in cfg.categories:
        raise ServiceError(f"服务不存在: {name}", 404)
    if arb is not None and getattr(arb, "owner_category", None) == name:
        # 它是当前占用者：先把显存让出来（unload_all 结尾会 _set_owner(None)），
        # 否则服务删了、owner 还指着它，下一个请求会撞上不存在的类别。
        await arb.unload_all()
    if runtime is not None:
        await runtime.remove_category(name)
    _commit(cfg, lambda data: _apply_delete(data, name))
    remover = getattr(arb, "remove_category", None)
    if callable(remover):
        remover(name)
    log.info("已删除服务 %s", name)


def patch_service(cfg: Config, name: str, body: dict, arb: Any = None) -> dict:
    """改一个服务的可热改字段（走 cfg.patch：白名单 + 校验 + 写盘一条龙）。"""
    if name not in cfg.categories:
        raise ServiceError(f"服务不存在: {name}", 404)
    if not isinstance(body, dict):
        raise ServiceError("请求体必须是 JSON 对象")
    allowed = set(PATCH_CATEGORY_FIELDS) | set(PATCH_BACKEND_FIELDS)
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise ServiceError("不支持修改的字段: " + ", ".join(unknown))
    if not body:
        raise ServiceError("没有要修改的字段")

    cat = {key: body[key] for key in PATCH_CATEGORY_FIELDS if key in body}
    if "label" in cat:
        cat["label"] = str(cat["label"]).strip()
        if not cat["label"]:
            raise ServiceError("label 不能为空")
    be = {key: body[key] for key in PATCH_BACKEND_FIELDS if key in body}
    if "label" in cat:
        be["label"] = cat["label"]           # backends.<name>.label 同样不能为空

    patch: dict[str, Any] = {}
    if cat:
        patch["categories"] = {name: cat}
    if be:
        backend_name = str(cfg.category(name).get("backend") or name)
        patch["backends"] = {backend_name: be}
    cfg.patch(patch)
    return _service_view(cfg, arb, name)
