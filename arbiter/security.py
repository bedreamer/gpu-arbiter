"""访问控制：来源 IP 白名单（CIDR）、Bearer token、Host 头校验。

设计取舍（刻意保守）：

* 管理口默认只允许环回；要局域网访问必须显式把网段写进 `allow_admin_from`，
  不会因为改一次 `listen.host` 就把控制面暴露给所有人。
* `token` 为空时只靠网段隔离（家庭内网够用）；设了 token 则浏览器/脚本必须带，
  否则 401 —— 前端会弹框让你输入一次。
* `trusted_hosts` 防 DNS rebinding：填了之后只接受 Host 头在列表内的请求。
* 代理口不做 IP 白名单（那是给 ComfyUI / Strata 客户端用的），只做 Host 校验。
"""

from __future__ import annotations

import ipaddress
import logging
import secrets
from dataclasses import dataclass

log = logging.getLogger("arbiter.security")


def _networks(items) -> list[ipaddress._BaseNetwork]:  # noqa: SLF001
    nets: list[ipaddress._BaseNetwork] = []  # noqa: SLF001
    for item in items or []:
        text = str(item).strip()
        if not text:
            continue
        try:
            nets.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            log.warning("忽略非法网段: %s", text)
    return nets


def ip_allowed(ip: str | None, allow) -> bool:
    """空列表 = 不限；否则按精确 IP 或 CIDR 匹配。"""
    nets = _networks(allow)
    if not nets:
        return True
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in nets)


def token_ok(expected: str | None, provided: str | None) -> bool:
    if not expected:
        return True
    if not provided:
        return False
    return secrets.compare_digest(str(expected), str(provided))


def _host_name(host_header: str) -> str:
    text = host_header.strip().lower()
    if text.startswith("["):  # [::1]:18099
        end = text.find("]")
        return text[1:end] if end > 0 else text
    return text.split(":")[0]


def host_ok(host_header: str | None, trusted) -> bool:
    """trusted 为空 = 不校验；支持精确值、IP 与 *.suffix 通配。"""
    rules = [str(x).strip().lower() for x in (trusted or []) if str(x).strip()]
    if not rules:
        return True
    if not host_header:
        return False
    name = _host_name(host_header)
    for rule in rules:
        if rule == name:
            return True
        if rule.startswith("*.") and name.endswith(rule[1:]):
            return True
    return False


@dataclass
class Guard:
    """绑定到 Config 对象，配置热更新后立即生效。"""

    cfg: object

    def _sec(self) -> dict:
        return (self.cfg.get("security") or {})  # type: ignore[attr-defined]

    def check(self, ip: str | None, token: str | None,
              host_header: str | None, *, admin: bool = True) -> tuple[bool, str]:
        sec = self._sec()
        if not host_ok(host_header, sec.get("trusted_hosts")):
            return False, f"Host 不被信任: {host_header}"
        if not admin:
            return True, ""
        if not ip_allowed(ip, sec.get("allow_admin_from")):
            return False, f"来源 {ip or '未知'} 不在管理白名单（security.allow_admin_from）"
        if not token_ok(sec.get("token"), token):
            return False, "缺少或错误的访问令牌"
        return True, ""


def extract_token(headers, query_params) -> str | None:
    """优先 Authorization: Bearer，其次 ?token=（SSE / EventSource 用后者）。"""
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    token = query_params.get("token")
    if token:
        return token
    return headers.get("x-arbiter-token")
