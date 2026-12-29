"""通用「服务（Service）」协议：只要 GET health_path + POST unload_path 就能接入。

全部走 ``httpx.MockTransport``：不碰真实端口、不碰 GPU。

守的四件事：
1. 零代码接入 —— 虚构服务 ``foo`` 只写 base / health_path / unload_path 就全套跑通，
   全程不出现 comfy / strata / tela 这些名字；
2. 判忙完全配置驱动（``busy_fields`` / ``busy_path``）；
3. 卸载状态码语义（2xx 成功、409 重试到 deadline、404/405 视为已卸载、其他 ≥400 与
   请求异常只记告警不抛）；
4. 现有 4 个服务（comfy / strata / tela / musicgen）迁移后行为等价。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest

from arbiter.config import DEFAULTS, LEGACY_BACKENDS, Config
from arbiter.service import Service, SwitchError
from arbiter.services import TEMPLATES

# 仓库里只带脱敏示例 config.example.json（本地 config.json 不进版本库）
REPO_CONFIG = Path(__file__).resolve().parent.parent / "config.example.json"
REPO_CONFIG_BAK = REPO_CONFIG


class _Stub:
    """按 ``(method, path?query)`` 路由的 HTTP 替身，并记录每一次请求。

    路由值可以是：
    - ``httpx.Response``：固定回这个响应；
    - ``list[httpx.Response]``：依次回，用完后重复最后一个（模拟「先 409 再 200」）；
    - ``Exception`` 实例：直接抛出去（模拟连不上 / 读超时）。
    """

    def __init__(self, routes: dict[tuple[str, str], object]) -> None:
        self.routes = routes
        self.seen: list[tuple[str, str, bytes]] = []
        self._hits: dict[tuple[str, str], int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        key = (request.method, request.url.raw_path.decode())
        self.seen.append((key[0], key[1], request.content))
        item = self.routes.get(key)
        if item is None:
            return httpx.Response(404, json={"error": f"unexpected {key}"})
        if isinstance(item, Exception):
            raise item
        if isinstance(item, list):
            n = self._hits.get(key, 0)
            self._hits[key] = n + 1
            item = item[min(n, len(item) - 1)]
        return item

    @property
    def calls(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.seen]


def _svc(cfg, name: str, routes: dict) -> tuple[Service, _Stub]:
    stub = _Stub(routes)
    client = httpx.AsyncClient(transport=httpx.MockTransport(stub))
    return Service(name, cfg, client), stub


def _foo_cfg(tmp_path, **foo_overrides) -> Config:
    """最小接入配置：虚构服务 ``foo`` 只给 base + health_path + unload_path。

    不写任何 comfy / strata / tela 专属字段 —— 这就是「新服务零代码接入」的全部配置。
    categories 显式给出，避免触发 v0.2 旧配置推导（那会把类别砍成 llm + image）。
    """
    foo = {
        "base": "http://foo.test",
        "health_path": "/health",
        "unload_path": "/unload",
        "label": "Foo",
    }
    foo.update(foo_overrides)
    data = {
        "backends": {"foo": foo},
        "categories": {
            "foo": {
                "backend": "foo", "label": "Foo 类", "priority": 10,
                "need_free_mib": 100, "max_inflight": 1, "max_queue": 4,
                "sniff": False, "enabled": True,
            }
        },
        "listen": {"categories": {"foo": 19001}},
        # 空中台起步后 DEFAULTS 的 detect.default_category 还是旧值 image；
        # 有类别时它必须是已知类别（校验规则不变），所以这里显式指向 foo。
        "detect": {"default_category": "foo"},
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return Config(path)


def _cfg_from(tmp_path, data: dict) -> Config:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return Config(path)


# --------------------------------------------------------------------------- 探活
def test_new_service_probe_reads_loaded_and_model(tmp_path):
    """虚构服务 foo：GET /health 的 loaded / model 被读出来（零代码接入）。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {
        ("GET", "/health"): httpx.Response(200, json={"loaded": True, "model": "llama-3-8b"}),
    })

    res = asyncio.run(svc.probe())

    assert res["ok"] is True
    assert res["loaded"] is True
    assert res["model"] == "llama-3-8b"
    assert stub.calls == [("GET", "/health")]


def test_new_service_probe_reads_vram_loaded(tmp_path):
    """loaded 缺省时读 vram_loaded（tela 的真实形状）。"""
    cfg = _foo_cfg(tmp_path)
    svc, _ = _svc(cfg, "foo", {
        ("GET", "/health"): httpx.Response(200, json={"vram_loaded": True}),
    })

    res = asyncio.run(svc.probe())

    assert res["ok"] is True
    assert res["loaded"] is True
    assert res["model"] is None


def test_probe_prefers_loaded_over_vram_loaded(tmp_path):
    """两个字段都有时以 loaded 为准，避免认错。"""
    cfg = _foo_cfg(tmp_path)
    svc, _ = _svc(cfg, "foo", {
        ("GET", "/health"): httpx.Response(200, json={"loaded": False, "vram_loaded": True}),
    })

    assert asyncio.run(svc.probe())["loaded"] is False


def test_probe_non_json_body_is_still_ok(tmp_path):
    """纯探活（非 JSON 响应体）也是 ok，只是拿不到 loaded/model。"""
    cfg = _foo_cfg(tmp_path)
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, text="OK")})

    res = asyncio.run(svc.probe())

    assert res["ok"] is True
    assert res["loaded"] is None and res["model"] is None


def test_probe_http_500_is_not_ok(tmp_path):
    """HTTP >= 500 视为不健康（< 500 才是 ok）。"""
    cfg = _foo_cfg(tmp_path)
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(500, text="boom")})

    res = asyncio.run(svc.probe())

    assert res["ok"] is False
    assert "500" in res["detail"]


def test_probe_connect_error_is_not_ok(tmp_path):
    cfg = _foo_cfg(tmp_path)
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.ConnectError("connection refused")})

    res = asyncio.run(svc.probe())

    assert res["ok"] is False
    assert "refused" in res["detail"]


def test_wait_healthy_returns_when_probe_ok(tmp_path):
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, json={})})

    asyncio.run(svc.wait_healthy(0.05))

    assert stub.calls == [("GET", "/health")]


def test_wait_healthy_raises_503_when_unreachable(tmp_path):
    cfg = _foo_cfg(tmp_path)
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(500)})

    with pytest.raises(SwitchError) as exc:
        asyncio.run(svc.wait_healthy(0.05))

    assert exc.value.code == 503
    assert exc.value.retry == 20


# --------------------------------------------------------------------------- 判忙
def test_busy_fields_empty_means_no_busy_probe(tmp_path):
    """busy_fields 为空（默认）→ busy() 返回 None，drain 立即返回且一个请求都不发。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, json={})})

    assert asyncio.run(svc.busy()) is None
    asyncio.run(svc.drain(0.05))

    assert stub.calls == []


@pytest.mark.parametrize("body,expected", [
    ({"queue_running": [["1"]], "queue_pending": []}, True),
    ({"queue_running": [], "queue_pending": [["2"]]}, True),
    ({"queue_running": [], "queue_pending": []}, False),
    ({"queue_running": [], "queue_pending": [], "running": 3}, True),   # 兼容字段也算忙
    ({"queue_running": [], "queue_pending": [], "pending": 0}, False),
])
def test_busy_fields_queue_running_pending(tmp_path, body, expected):
    """busy_fields=["queue_running","queue_pending",...] → 任一非空即忙（读 busy_path）。"""
    cfg = _foo_cfg(tmp_path, busy_path="/api/queue",
                   busy_fields=["queue_running", "queue_pending", "running", "pending"])
    svc, stub = _svc(cfg, "foo", {("GET", "/api/queue"): httpx.Response(200, json=body)})

    assert asyncio.run(svc.busy()) is expected
    assert stub.calls == [("GET", "/api/queue")]


@pytest.mark.parametrize("body,expected", [
    ({"jobs_in_progress": 1, "jobs_queued": 0}, True),
    ({"jobs_in_progress": 0, "jobs_queued": 2}, True),
    ({"jobs_in_progress": 0, "jobs_queued": 0}, False),
])
def test_busy_fields_jobs_counters(tmp_path, body, expected):
    """busy_fields=["jobs_in_progress","jobs_queued"] → 计数非 0 即忙；busy_path 空 = 读 health_path。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["jobs_in_progress", "jobs_queued"])
    svc, stub = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, json=body)})

    assert asyncio.run(svc.busy()) is expected
    assert stub.calls == [("GET", "/health")]


@pytest.mark.parametrize("value,expected", [
    (None, False), (False, False), (0, False), (0.0, False), ("", False), ([], False), ({}, False),
    (True, True), (1, True), (-1, True), ("x", True), ([1], True), ({"a": 1}, True),
])
def test_busy_value_truthiness(tmp_path, value, expected):
    """判忙口径：非空 / 非 0 / True → 忙。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["f"])
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, json={"f": value})})

    assert asyncio.run(svc.busy()) is expected


def test_busy_missing_fields_is_false_not_none(tmp_path):
    """响应是 JSON 对象但没有这些字段 → 这些字段都算空 → 不忙（False）。

    None 只留给「判断不了」：不判忙 / 非 JSON / 非对象 / 请求失败。
    """
    cfg = _foo_cfg(tmp_path, busy_fields=["queue_running", "queue_pending"])
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, json={"status": "ok"})})

    assert asyncio.run(svc.busy()) is False


@pytest.mark.parametrize("payload", [[1, 2], "busy", 3, None])
def test_busy_non_dict_body_is_none(tmp_path, payload):
    """响应不是 JSON 对象 → 判断不了 → None。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["queue_running"])
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, json=payload)})

    assert asyncio.run(svc.busy()) is None


def test_busy_non_json_body_is_none(tmp_path):
    cfg = _foo_cfg(tmp_path, busy_fields=["queue_running"])
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, text="<html>busy</html>")})

    assert asyncio.run(svc.busy()) is None


def test_busy_request_error_is_none(tmp_path):
    """探针失败一律算「判断不了」（drain 那边才按忙处理）。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["queue_running"])
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.ConnectError("refused")})

    assert asyncio.run(svc.busy()) is None


def test_has_pending_is_busy_alias(tmp_path):
    """兼容名 has_pending() 与 busy() 同结果（core 调度器与旧测试都叫它 has_pending）。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["jobs_in_progress"])
    svc, _ = _svc(cfg, "foo", {
        ("GET", "/health"): httpx.Response(200, json={"jobs_in_progress": 1}),
    })

    assert asyncio.run(svc.has_pending()) is True
    assert asyncio.run(svc.busy()) is True


# --------------------------------------------------------------------------- 卸载
def test_new_service_unload_posts_unload_path(tmp_path):
    """2xx → 成功；POST 到 unload_path，body 默认 {}。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("POST", "/unload"): httpx.Response(200, json={"ok": True})})

    asyncio.run(svc.unload(0.05))

    assert stub.calls == [("POST", "/unload")]
    assert json.loads(stub.seen[0][2]) == {}


def test_unload_body_comes_from_config(tmp_path):
    cfg = _foo_cfg(tmp_path, unload_body={"release": True, "level": 2})
    svc, stub = _svc(cfg, "foo", {("POST", "/unload"): httpx.Response(200)})

    asyncio.run(svc.unload(0.05))

    assert json.loads(stub.seen[0][2]) == {"release": True, "level": 2}


def test_free_without_free_path_degrades_to_unload(tmp_path):
    """free_path 空 → 退化为 unload（这个服务没有「只卸模型、进程常驻」这层语义）。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("POST", "/unload"): httpx.Response(200)})

    asyncio.run(svc.free(0.05))

    assert stub.calls == [("POST", "/unload")]


def test_free_uses_free_path_and_free_body_when_configured(tmp_path):
    cfg = _foo_cfg(tmp_path, free_path="/free", free_body={"light": True})
    svc, stub = _svc(cfg, "foo", {("POST", "/free"): httpx.Response(200)})

    asyncio.run(svc.free(0.05))

    assert stub.calls == [("POST", "/free")]
    assert json.loads(stub.seen[0][2]) == {"light": True}


def test_release_drains_then_unloads(tmp_path):
    """release = drain + unload；不判忙的服务 drain 立即返回 → 只发一次 POST。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("POST", "/unload"): httpx.Response(200)})

    asyncio.run(svc.release(0.05))

    assert stub.calls == [("POST", "/unload")]


def test_release_waits_for_busy_service_before_unload(tmp_path):
    """判忙的服务：先 drain 到空闲，再 POST 卸载（顺序不能反）。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["jobs_in_progress"])
    svc, stub = _svc(cfg, "foo", {
        ("GET", "/health"): httpx.Response(200, json={"jobs_in_progress": 0}),
        ("POST", "/unload"): httpx.Response(200),
    })

    asyncio.run(svc.release(1.0))

    assert stub.calls == [("GET", "/health"), ("POST", "/unload")]


@pytest.mark.parametrize("code", [404, 405])
def test_unload_404_405_treated_as_already_unloaded(tmp_path, code):
    """404/405 = 这个版本没有该端点 → 视为已卸载，不重试也不抛。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("POST", "/unload"): httpx.Response(code)})

    asyncio.run(svc.unload(0.05))

    assert stub.calls == [("POST", "/unload")]


def test_unload_server_error_warns_without_raising(tmp_path):
    """其他 >=400 只记告警不抛 —— 卸载不致命，不能卡死切换。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("POST", "/unload"): httpx.Response(500, text="boom")})

    asyncio.run(svc.unload(0.05))

    assert stub.calls == [("POST", "/unload")]


def test_unload_request_error_does_not_raise(tmp_path):
    """请求异常（连不上）只记告警不抛：后端没起就等于已经让出显存。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("POST", "/unload"): httpx.ConnectError("refused")})

    asyncio.run(svc.unload(0.05))

    assert stub.calls == [("POST", "/unload")]


def test_unload_409_retries_until_deadline_then_raises_503(tmp_path):
    """409 = 还在生成 → 重试到 deadline，仍 409 抛 SwitchError(503)。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {("POST", "/unload"): httpx.Response(409)})

    with pytest.raises(SwitchError) as exc:
        asyncio.run(svc.unload(0.05))

    assert exc.value.code == 503
    assert len(stub.calls) >= 2          # 至少重试了一次，不是一次就放弃
    assert all(call == ("POST", "/unload") for call in stub.calls)


def test_unload_409_then_200_succeeds(tmp_path):
    """409 后重试拿到 2xx → 正常返回，不再抛。"""
    cfg = _foo_cfg(tmp_path)
    svc, stub = _svc(cfg, "foo", {
        ("POST", "/unload"): [httpx.Response(409), httpx.Response(200)],
    })

    asyncio.run(svc.unload(2.0))

    assert stub.calls == [("POST", "/unload"), ("POST", "/unload")]


# --------------------------------------------------------------------------- drain
def test_drain_connect_error_returns_immediately(tmp_path):
    """服务没起（连不上）→ 立即返回，不白等 drain_timeout。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["jobs_in_progress"])
    svc, stub = _svc(cfg, "foo", {("GET", "/health"): httpx.ConnectError("refused")})

    t0 = time.time()
    asyncio.run(svc.drain(5.0))

    assert time.time() - t0 < 1.0
    assert stub.calls == [("GET", "/health")]


def test_drain_returns_when_service_idle(tmp_path):
    cfg = _foo_cfg(tmp_path, busy_fields=["jobs_in_progress"])
    svc, stub = _svc(cfg, "foo", {
        ("GET", "/health"): httpx.Response(200, json={"jobs_in_progress": 0}),
    })

    asyncio.run(svc.drain(5.0))

    assert stub.calls == [("GET", "/health")]


def test_drain_busy_until_deadline_raises_503(tmp_path):
    """一直忙到 deadline → 抛 SwitchError(503)，绝不「等不到就放行」。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["jobs_in_progress"])
    svc, stub = _svc(cfg, "foo", {
        ("GET", "/health"): httpx.Response(200, json={"jobs_in_progress": 1}),
    })

    with pytest.raises(SwitchError) as exc:
        asyncio.run(svc.drain(0.05))

    assert exc.value.code == 503
    assert "拒绝卸载" in exc.value.msg
    assert len(stub.calls) >= 2


def test_drain_probe_read_timeout_counts_as_busy(tmp_path):
    """探针读超时按忙处理（实测踩过：一次读超时放行 → 紧接着卸载 → 视频停在 85%）。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["jobs_in_progress"])
    svc, stub = _svc(cfg, "foo", {("GET", "/health"): httpx.ReadTimeout("read timeout")})

    with pytest.raises(SwitchError) as exc:
        asyncio.run(svc.drain(0.05))

    assert exc.value.code == 503
    assert len(stub.calls) >= 2


def test_drain_non_json_busy_response_counts_as_busy(tmp_path):
    """独立判忙端点回 200 但读不出 JSON（反代错误页）→ 按忙，不能放行去卸载。"""
    cfg = _foo_cfg(tmp_path, busy_path="/api/queue", busy_fields=["queue_running"])
    svc, stub = _svc(cfg, "foo", {
        ("GET", "/api/queue"): httpx.Response(200, text="<html>bad gateway</html>"),
    })

    with pytest.raises(SwitchError) as exc:
        asyncio.run(svc.drain(0.05))

    assert exc.value.code == 503
    assert len(stub.calls) >= 2


def test_drain_non_dict_busy_response_counts_as_busy(tmp_path):
    """独立判忙端点回 200 JSON 数组（不是对象）→ 同样按忙。"""
    cfg = _foo_cfg(tmp_path, busy_path="/api/queue", busy_fields=["queue_running"])
    svc, _ = _svc(cfg, "foo", {("GET", "/api/queue"): httpx.Response(200, json=[1, 2])})

    with pytest.raises(SwitchError) as exc:
        asyncio.run(svc.drain(0.05))

    assert exc.value.code == 503


def test_drain_health_non_json_without_busy_path_is_idle(tmp_path):
    """没配 busy_path（判忙复用 health_path）时，非 JSON 的 /health 仍按空闲放行（tela 旧行为）。"""
    cfg = _foo_cfg(tmp_path, busy_fields=["jobs_in_progress"])
    svc, _ = _svc(cfg, "foo", {("GET", "/health"): httpx.Response(200, text="ok")})

    asyncio.run(svc.drain(0.05))   # 不抛：显式判忙端点才按忙兜底


# --------------------------------------------------------------------------- 描述
def test_describe_uses_service_conf(tmp_path):
    cfg = _foo_cfg(tmp_path)
    svc, _ = _svc(cfg, "foo", {})

    d = svc.describe(inflight=2, last_used=12.5)

    assert d["name"] == "foo"
    assert d["label"] == "Foo"
    assert d["base"] == "http://foo.test"
    assert d["inflight"] == 2
    assert d["last_used"] == 12.5


# --------------------------------------------------------------------------- 现有 4 个服务等价
def test_comfy_protocol_comes_from_templates():
    """v1.4 起 DEFAULTS 是空中台：comfy 协议（判忙/卸载/轻量释放）改由服务模板带出。"""
    for tid in ("text2image", "text2video", "tts"):
        comfy = TEMPLATES[tid]["backend"]
        assert comfy["health_path"] == "/system_stats"
        assert comfy["busy_path"] == "/api/queue"
        assert comfy["busy_fields"] == ["queue_running", "queue_pending", "running", "pending"]
        assert comfy["unload_path"] == "/api/free"
        assert comfy["unload_body"] == {"unload_models": True, "free_memory": True}
        assert comfy["free_path"] == "/api/free"
        assert comfy["free_body"] == {"unload_models": True, "free_memory": True}


def test_llm_and_tela_templates_declare_service_protocol():
    llm = TEMPLATES["llm"]["backend"]
    assert llm["health_path"] == "/health"
    assert llm["unload_path"] == "/unload?wait=1"
    assert llm["busy_fields"] == []                 # 不判忙：忙时靠 409 重试

    tela = TEMPLATES["tela"]["backend"]
    assert tela["health_path"] == "/health"
    assert tela["unload_path"] == "/free"
    assert tela["busy_fields"] == ["jobs_in_progress", "jobs_queued"]
    assert tela.get("busy_path", "") == ""             # 留空 = 判忙复用 health_path


def test_defaults_is_empty_platform_and_legacy_topology_kept():
    """v1.4：DEFAULTS 是空中台（0 服务）；旧默认拓扑改由 LEGACY_* 承载（只给 v0.2 推导用）。"""
    assert DEFAULTS["backends"] == {}
    assert DEFAULTS["categories"] == {}
    assert DEFAULTS["listen"]["categories"] == {}
    assert set(LEGACY_BACKENDS) == {"comfy", "strata", "tela"}
    assert LEGACY_BACKENDS["comfy"]["busy_fields"] == [
        "queue_running", "queue_pending", "running", "pending"]
    assert LEGACY_BACKENDS["tela"]["busy_fields"] == ["jobs_in_progress", "jobs_queued"]
    assert LEGACY_BACKENDS["strata"]["busy_fields"] == []


def test_legacy_config_still_derives_llm_and_image(tmp_path):
    """v0.2 旧配置（无 categories 段）仍按 LEGACY_* 推导：llm+image 启用、端口取旧别名。"""
    # LEGACY_CATEGORIES 里的 tela（disabled）也指着 tela 后端，校验要求它存在
    # （v0.2 只有 comfy+strata 的配置会被拦，已上报 todo）。
    cfg = _cfg_from(tmp_path, {
        "listen": {"comfy": 19088, "strata": 19080},
        "backends": {
            "comfy": {"base": "http://127.0.0.1:8188", "health_path": "/system_stats",
                      "label": "ComfyUI", "need_free_mib": 11000},
            "strata": {"base": "http://127.0.0.1:8080", "health_path": "/health",
                       "label": "Strata", "need_free_mib": 9000},
            "tela": {"base": "http://127.0.0.1:8765", "health_path": "/health",
                     "label": "Tela"},
        },
    })

    assert cfg.enabled_categories == ["llm", "image"]
    assert cfg.port("llm") == 19080
    assert cfg.port("image") == 19088
    assert cfg.category("llm")["need_free_mib"] == 9000       # 继承后端标定
    assert cfg.category("image")["need_free_mib"] == 11000
    assert cfg.backend("comfy")["health_path"] == "/system_stats"


def test_tela_busy_reads_health_jobs_fields(cfg):
    """tela：busy_path 留空 → 判忙读 health_path（/health）的 jobs 计数。"""
    svc, stub = _svc(cfg, "tela", {
        ("GET", "/health"): httpx.Response(200, json={
            "vram_loaded": True, "jobs_in_progress": 1, "jobs_queued": 0,
        }),
    })

    assert asyncio.run(svc.busy()) is True
    assert stub.calls == [("GET", "/health")]


def test_strata_does_not_probe_busy(cfg):
    """strata：busy_fields 为空 → 不判忙，drain 立即返回（一个请求都不发）。"""
    svc, stub = _svc(cfg, "strata", {})

    assert asyncio.run(svc.busy()) is None
    asyncio.run(svc.drain(0.05))

    assert stub.calls == []


def test_comfy_unload_posts_api_free_with_body(cfg):
    svc, stub = _svc(cfg, "comfy", {("POST", "/api/free"): httpx.Response(200)})

    asyncio.run(svc.unload(0.05))

    assert stub.calls == [("POST", "/api/free")]
    assert json.loads(stub.seen[0][2]) == {"unload_models": True, "free_memory": True}


def test_comfy_free_drains_queue_then_posts_free(cfg):
    """comfy 同后端换类：先判忙（/api/queue），空了再 POST /api/free。"""
    svc, stub = _svc(cfg, "comfy", {
        ("GET", "/api/queue"): httpx.Response(200, json={"queue_running": [], "queue_pending": []}),
        ("POST", "/api/free"): httpx.Response(200),
    })

    asyncio.run(svc.free(1.0))

    assert stub.calls == [("GET", "/api/queue"), ("POST", "/api/free")]
    assert json.loads(stub.seen[1][2]) == {"unload_models": True, "free_memory": True}


def test_repo_config_ships_six_services():
    """v1.4.1 起出厂 config.json 恢复为原有的 6 个服务（4 个后端）；
    空中台（0 服务）仍是合法配置（见 tests/test_services_api.py 的空态用例）。"""
    cfg = Config(REPO_CONFIG)

    assert set(cfg.categories) == {"llm", "image", "video", "audio", "tela", "music"}
    assert set(cfg.backends) == {"comfy", "strata", "tela", "musicgen"}
    # image / video / audio 共享 comfy 后端：同后端换类只 free，不卸载进程
    assert {cfg.category(n)["backend"] for n in ("image", "video", "audio")} == {"comfy"}
    assert cfg.enabled_categories == ["llm", "image", "video", "audio", "tela", "music"]


def test_repo_config_backup_declares_four_services():
    """config.json.bak（v1.3 出厂拓扑）：4 个服务用同一套服务协议字段声明。"""
    cfg = Config(REPO_CONFIG_BAK)

    assert {"comfy", "strata", "tela", "musicgen"} <= set(cfg.backends)
    assert cfg.backend("comfy")["busy_fields"] == [
        "queue_running", "queue_pending", "running", "pending"]
    assert cfg.backend("comfy")["unload_path"] == "/api/free"
    assert cfg.backend("comfy")["free_path"] == "/api/free"
    # config.json.bak 里的 strata 没写 busy_fields（v1.3 靠 DEFAULTS 补，现在 DEFAULTS 是空的）
    assert cfg.backend("strata").get("busy_fields", []) == []
    assert cfg.backend("tela")["busy_fields"] == ["jobs_in_progress", "jobs_queued"]
    assert cfg.backend("musicgen")["health_path"] == "/health"
    assert cfg.backend("musicgen")["unload_path"] == "/unload?wait=1"
    assert cfg.backend("musicgen").get("busy_fields", []) == []


def test_repo_config_musicgen_behaves_as_generic_service():
    """第 4 个服务 musicgen：不判忙 + 卸载走 /unload?wait=1（与 strata 同形，无专有分支）。"""
    cfg = Config(REPO_CONFIG_BAK)
    svc, stub = _svc(cfg, "musicgen", {("POST", "/unload?wait=1"): httpx.Response(200)})

    assert asyncio.run(svc.busy()) is None
    asyncio.run(svc.release(0.05))

    assert stub.calls == [("POST", "/unload?wait=1")]
