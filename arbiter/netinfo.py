"""本机可访问地址的推导：给启动日志、控制台和托盘共用。

只有一处逻辑：拿到非环回 IPv4 + 各端口，拼出「其它 PC 应该访问什么」。
监听在 127.0.0.1 时不编造局域网地址，避免界面显示打不通的 URL。
"""

from __future__ import annotations

import socket


def local_ips() -> list[str]:
    """本机非环回 IPv4。优先用内核选出的默认出口地址，再补 hostname 解析结果。"""
    ips: set[str] = set()
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))  # 不发包，只让内核选出口地址
            ips.add(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1", "")


def _enabled_categories(cfg) -> list[str]:
    """类别名列表：Config 直接给属性；cfg 是普通 dict（启动早期/替身）时按 enabled 过滤。"""
    names = getattr(cfg, "enabled_categories", None)
    if names is not None:
        return list(names)
    cats = cfg.get("categories") or {}
    return [
        name for name, spec in cats.items()
        if isinstance(spec, dict) and bool(spec.get("enabled", True))
    ]


def _category_port(cfg, name: str) -> int:
    getter = getattr(cfg, "port", None)
    if callable(getter):
        return int(getter(name))
    return int(cfg["listen"]["categories"][name])


def build_endpoints(cfg) -> dict[str, list[str]]:
    """按类别给出可访问 URL 列表。

    返回 {"admin": [...], "llm": [...], "image": [...], ...}，**只含 enabled 类别**：
    旧配置（只有 llm/image）不应该在控制台上显示两个永远打不开的视频/语音地址。
    第一个元素总是本机环回地址，其后是局域网地址。
    """
    listen = cfg["listen"]
    host = str(listen.get("host") or "127.0.0.1")
    admin_host = str(listen.get("admin_host") or host)

    lan = [] if _is_loopback(host) else local_ips()
    admin_lan = [] if _is_loopback(admin_host) else local_ips()

    def urls(port: int, lan_ips: list[str]) -> list[str]:
        out = [f"http://127.0.0.1:{port}"]
        out += [f"http://{ip}:{port}" for ip in lan_ips]
        return out

    endpoints = {"admin": urls(int(listen["admin"]), admin_lan)}
    for name in _enabled_categories(cfg):
        endpoints[name] = urls(_category_port(cfg, name), lan)
    return endpoints


def endpoints_payload(cfg) -> dict:
    """给「应用侧发现」用的完整地址清单。

    扁平部分（``admin`` / ``llm`` / ``image`` ...）与旧版 ``build_endpoints`` 完全一致，
    老前端与老客户端直接读不受影响；额外的 ``categories`` 给出 label/backend/port/sniff，
    应用不需要再自己拼端口或猜哪个口对应哪个类别。
    """
    flat = build_endpoints(cfg)
    payload: dict = dict(flat)
    payload["categories"] = {
        name: {
            "label": (cfg.category(name).get("label") or name),
            "backend": cfg.category(name).get("backend"),
            "port": _category_port(cfg, name),
            "sniff": bool(cfg.category(name).get("sniff")),
            "urls": flat.get(name, []),
        }
        for name in _enabled_categories(cfg)
    }
    return payload


def primary_admin_url(endpoints: dict[str, list[str]]) -> str:
    """优先给局域网地址（其他 PC 用得上），没有就退回环回。"""
    admin = endpoints.get("admin") or ["http://127.0.0.1:18099"]
    for url in admin:
        if "127.0.0.1" not in url and "localhost" not in url:
            return url
    return admin[0]
