"""服务管理 API + 空态 + 模板（第三轮契约）。

起点是「空中台」：config.json = {} → 0 个服务，靠 POST /api/services 创建。
全部走 ASGITransport + 临时 config.json：不碰真实端口、不碰 GPU、不起 uvicorn。
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from arbiter.api import Deps, create_admin_app
from arbiter.config import Config
from arbiter.core import Arbiter, EventBus
from arbiter.detect import PromptSticky
from arbiter.vram import VramMonitor

BASE = "http://127.0.0.1:18099"
TEMPLATE_IDS = {"text2image", "text2video", "llm", "tts", "music", "tela", "generic"}
SERVICE_FIELDS = {
    "name", "label", "port", "base", "health_path", "unload_path", "busy_fields",
    "free_path", "priority", "need_free_mib", "max_inflight", "max_queue",
    "sniff", "enabled", "owner", "healthy", "urls",
}
FOO = {"name": "foo", "label": "Foo", "template": "generic", "base": "http://foo.test"}


def _empty_cfg(tmp_path) -> Config:
    """空中台：config.json = {} → 0 服务（第三轮的起点）。"""
    path = tmp_path / "config.json"
    path.write_text("{}", encoding="utf-8")
    return Config(path)


def _app(cfg, runtime=None):
    """最小 admin app：真 Arbiter（0 类别也要能建起来），runtime 缺省 None（不起 uvicorn）。"""
    client = httpx.AsyncClient()
    arb = Arbiter(cfg, EventBus(), VramMonitor(interval=999), client)
    deps = Deps(cfg=cfg, arb=arb, bus=arb.bus, vram=arb.vram, client=client,
                stats=arb.stats, sticky=PromptSticky(ttl_s=60, max_items=4), runtime=runtime)
    return create_admin_app(deps), arb


def _call(app, method: str, path: str, body: dict | None = None) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            return await client.request(method, path, json=body)

    return asyncio.run(run())


def _disk(cfg) -> dict:
    return json.loads(cfg.path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- 空态
def test_empty_config_loads_and_lists_nothing(tmp_path):
    """空配置通过校验：0 后端 / 0 类别 / 0 端口；GET /api/services 返回空列表。"""
    cfg = _empty_cfg(tmp_path)
    assert cfg.backends == {}
    assert cfg.categories == {}
    assert cfg.enabled_categories == []

    app, _ = _app(cfg)
    resp = _call(app, "GET", "/api/services")

    assert resp.status_code == 200
    assert resp.json() == {"services": []}


def test_status_is_ok_with_zero_categories(tmp_path):
    """/api/status 在 0 类别下必须 200：categories 是空数组（控制台据此显示空状态引导）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "GET", "/api/status")

    assert resp.status_code == 200
    body = resp.json()
    assert body["categories"] == []
    assert body["owner_category"] is None
    assert body["owner_backend"] is None
    assert body["config"]["need_free_mib"] == {}


def test_empty_platform_accepts_first_service(tmp_path):
    """从 0 服务起步建第一个服务：detect.default_category 自动指向它（否则校验过不了）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "POST", "/api/services", FOO)

    assert resp.status_code == 200
    assert cfg["detect"]["default_category"] == "foo"
    assert cfg.enabled_categories == ["foo"]


# --------------------------------------------------------------------------- 模板
def test_service_templates_list_has_seven(tmp_path):
    """GET /api/service-templates → 7 条，id 覆盖 7 种预置服务。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "GET", "/api/service-templates")

    assert resp.status_code == 200
    templates = resp.json()["templates"]
    assert len(templates) == 7
    assert {t["id"] for t in templates} == TEMPLATE_IDS
    for t in templates:
        assert t["label"] and isinstance(t["hint"], str)
        assert isinstance(t["backend"], dict) and isinstance(t["category"], dict)


def test_text2image_template_brings_protocol_defaults(tmp_path):
    """用 text2image 创建：backend 的判忙/卸载字段全部来自模板（不用手写协议）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "POST", "/api/services",
                 {"name": "img", "base": "http://comfy.test", "template": "text2image"})

    assert resp.status_code == 200
    b = cfg.backend("img")
    assert b["health_path"] == "/system_stats"
    assert b["unload_path"] == "/api/free"
    assert b["unload_body"] == {"unload_models": True, "free_memory": True}
    assert b["busy_path"] == "/api/queue"
    assert b["busy_fields"] == ["queue_running", "queue_pending", "running", "pending"]
    assert b["free_path"] == "/api/free"
    assert b["free_body"] == {"unload_models": True, "free_memory": True}

    c = cfg.category("img")
    assert c["label"] == "文生图"            # 没给 label → 用模板的
    assert c["priority"] == 80
    assert c["need_free_mib"] == 12000
    assert c["max_inflight"] == 2
    assert c["max_queue"] == 64
    assert c["sniff"] is True
    assert c["enabled"] is True


def test_generic_template_defaults(tmp_path):
    """generic 模板：/health + /unload，不判忙，不设 free_path（free 退化为 unload）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    _call(app, "POST", "/api/services", FOO)

    b = cfg.backend("foo")
    assert b["health_path"] == "/health"
    assert b["unload_path"] == "/unload"
    assert b["busy_fields"] == []
    assert b["free_path"] == ""
    assert cfg.category("foo")["priority"] == 50


# --------------------------------------------------------------------------- 创建
def test_create_service_writes_three_places_and_first_port(tmp_path):
    """POST /api/services：三处配置都写入并落盘，端口从 18080 起，运行期也热加上。"""
    cfg = _empty_cfg(tmp_path)
    app, arb = _app(cfg)

    resp = _call(app, "POST", "/api/services", FOO)

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    svc = body["service"]
    assert SERVICE_FIELDS.issubset(svc)
    assert svc["name"] == "foo"
    assert svc["label"] == "Foo"
    assert svc["port"] == 18080
    assert svc["base"] == "http://foo.test"
    assert svc["owner"] is False
    assert any(":18080" in url for url in svc["urls"])

    # 配置三处
    assert "foo" in cfg.backends
    assert cfg.categories["foo"]["backend"] == "foo"
    assert cfg["listen"]["categories"]["foo"] == 18080
    assert cfg.port("foo") == 18080

    # 落盘
    on_disk = _disk(cfg)
    assert on_disk["backends"]["foo"]["base"] == "http://foo.test"
    assert on_disk["categories"]["foo"]["backend"] == "foo"
    assert on_disk["listen"]["categories"]["foo"] == 18080

    # 运行期：队列 + 后端都加上了
    assert "foo" in arb.queues
    assert "foo" in arb.names
    assert "foo" in arb.backends


def test_second_service_gets_next_free_port(tmp_path):
    """端口自动分配：第一个 18080，第二个 18081（跳过已占用的）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    first = _call(app, "POST", "/api/services", FOO).json()["service"]
    second = _call(app, "POST", "/api/services",
                   {"name": "bar", "base": "http://bar.test", "template": "llm"}).json()["service"]

    assert (first["port"], second["port"]) == (18080, 18081)
    assert cfg["listen"]["categories"] == {"foo": 18080, "bar": 18081}


def test_created_service_shows_up_in_list_and_status(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    _call(app, "POST", "/api/services", FOO)

    listed = _call(app, "GET", "/api/services").json()["services"]
    assert [s["name"] for s in listed] == ["foo"]
    assert listed[0]["port"] == 18080

    status = _call(app, "GET", "/api/status").json()
    assert [c["name"] for c in status["categories"]] == ["foo"]


def test_duplicate_service_name_rejected_409(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    assert _call(app, "POST", "/api/services", FOO).status_code == 200

    dup = _call(app, "POST", "/api/services", FOO)

    assert dup.status_code == 409
    assert "已存在" in dup.json()["error"]
    assert list(cfg.categories) == ["foo"]           # 失败不动配置
    assert len(_call(app, "GET", "/api/services").json()["services"]) == 1


@pytest.mark.parametrize("name", ["Foo", "服务", "a", "1abc", "x" * 33, "foo bar", "none"])
def test_invalid_service_name_rejected_400(tmp_path, name):
    """name 只收 ^[a-z][a-z0-9_-]{1,31}$；大写/中文/超长/保留字 none 一律 400。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "POST", "/api/services", {"name": name, "base": "http://foo.test"})

    assert resp.status_code == 400
    assert resp.json()["error"]
    assert cfg.categories == {}


def test_missing_or_invalid_base_rejected_400(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    missing = _call(app, "POST", "/api/services", {"name": "foo", "template": "generic"})
    assert missing.status_code == 400
    assert "base" in missing.json()["error"]

    bad = _call(app, "POST", "/api/services", {"name": "foo", "base": "ftp://foo.test"})
    assert bad.status_code == 400

    assert cfg.categories == {}                      # 两次都被拒，配置没被改


def test_unknown_template_rejected_400(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "POST", "/api/services",
                 {"name": "foo", "base": "http://foo.test", "template": "nope"})

    assert resp.status_code == 400
    assert "模板" in resp.json()["error"]


def test_explicit_port_conflict_rejected(tmp_path):
    """显式 port 与已有类别冲突 → 409（README「显式给的 port 冲突 → 409」）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    _call(app, "POST", "/api/services", FOO)         # 占了 18080

    resp = _call(app, "POST", "/api/services",
                 {"name": "bar", "base": "http://bar.test", "port": 18080})

    assert resp.status_code == 409
    assert "18080" in resp.json()["error"]
    assert "bar" not in cfg.categories

    # admin 口同样不能占
    admin_conflict = _call(app, "POST", "/api/services",
                           {"name": "baz", "base": "http://baz.test", "port": 18099})
    assert admin_conflict.status_code == 409


def test_explicit_free_port_accepted(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "POST", "/api/services",
                 {"name": "foo", "base": "http://foo.test", "port": 19100})

    assert resp.status_code == 200
    assert resp.json()["service"]["port"] == 19100
    assert cfg["listen"]["categories"]["foo"] == 19100


def test_create_can_override_template_fields(tmp_path):
    """body 显式给的字段优先于模板（添加向导里用户改过的值不能被模板盖掉）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "POST", "/api/services", {
        "name": "img", "base": "http://comfy.test", "template": "text2image",
        "label": "我的出图", "priority": 33, "unload_path": "/custom/free",
    })

    assert resp.status_code == 200
    assert cfg.category("img")["label"] == "我的出图"
    assert cfg.category("img")["priority"] == 33
    assert cfg.backend("img")["unload_path"] == "/custom/free"
    assert cfg.backend("img")["busy_fields"] == [
        "queue_running", "queue_pending", "running", "pending"]   # 没覆盖的仍来自模板


# --------------------------------------------------------------------------- 删除
def test_delete_service_removes_three_places(tmp_path):
    """DELETE：三处配置 + 落盘 + 运行期队列/后端一起消失。"""
    cfg = _empty_cfg(tmp_path)
    app, arb = _app(cfg)
    _call(app, "POST", "/api/services", FOO)

    resp = _call(app, "DELETE", "/api/services/foo")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "name": "foo"}
    assert "foo" not in cfg.backends
    assert "foo" not in cfg.categories
    assert "foo" not in cfg["listen"]["categories"]
    on_disk = _disk(cfg)
    assert "foo" not in on_disk["backends"]
    assert "foo" not in on_disk["categories"]
    assert "foo" not in on_disk["listen"]["categories"]
    assert "foo" not in arb.queues
    assert "foo" not in arb.backends
    assert _call(app, "GET", "/api/services").json() == {"services": []}


def test_delete_missing_service_404(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "DELETE", "/api/services/nope")

    assert resp.status_code == 404
    assert "不存在" in resp.json()["error"]


def test_delete_keeps_other_services(tmp_path):
    """删一个不影响另一个：端口表里只剩另一个。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    _call(app, "POST", "/api/services", FOO)
    _call(app, "POST", "/api/services", {"name": "bar", "base": "http://bar.test"})

    _call(app, "DELETE", "/api/services/foo")

    assert list(cfg.categories) == ["bar"]
    assert cfg["listen"]["categories"] == {"bar": 18081}
    assert "bar" in cfg.backends


# --------------------------------------------------------------------------- 编辑
def test_patch_service_updates_label_and_priority(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    _call(app, "POST", "/api/services", FOO)

    resp = _call(app, "PATCH", "/api/services/foo", {"label": "新标签", "priority": 77})

    assert resp.status_code == 200
    svc = resp.json()["service"]
    assert svc["label"] == "新标签"
    assert svc["priority"] == 77
    assert cfg.category("foo")["label"] == "新标签"
    assert cfg.category("foo")["priority"] == 77
    assert cfg.backend("foo")["label"] == "新标签"       # 后端 label 跟着改
    on_disk = _disk(cfg)
    assert on_disk["categories"]["foo"]["priority"] == 77
    assert on_disk["categories"]["foo"]["label"] == "新标签"


def test_patch_service_backend_fields(tmp_path):
    """PATCH 也能改协议字段（走 cfg.patch 热生效，不用重建服务）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    _call(app, "POST", "/api/services", FOO)

    resp = _call(app, "PATCH", "/api/services/foo",
                 {"base": "http://foo2.test", "unload_path": "/bye", "busy_fields": ["q"]})

    assert resp.status_code == 200
    assert cfg.backend("foo")["base"] == "http://foo2.test"
    assert cfg.backend("foo")["unload_path"] == "/bye"
    assert cfg.backend("foo")["busy_fields"] == ["q"]


def test_patch_missing_service_404(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)

    resp = _call(app, "PATCH", "/api/services/nope", {"label": "x"})

    assert resp.status_code == 404


def test_patch_unknown_field_rejected_400(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    _call(app, "POST", "/api/services", FOO)

    resp = _call(app, "PATCH", "/api/services/foo", {"nope": 1})

    assert resp.status_code == 400
    assert "不支持" in resp.json()["error"]


def test_patch_empty_body_rejected_400(tmp_path):
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    _call(app, "POST", "/api/services", FOO)

    resp = _call(app, "PATCH", "/api/services/foo", {})

    assert resp.status_code == 400


# --------------------------------------------------------------------------- 复核回归
def _deps(cfg):
    client = httpx.AsyncClient()
    arb = Arbiter(cfg, EventBus(), VramMonitor(interval=999), client)
    return Deps(cfg=cfg, arb=arb, bus=arb.bus, vram=arb.vram, client=client,
                stats=arb.stats, sticky=PromptSticky(ttl_s=60, max_items=4), runtime=None)


def _prompt_request():
    from starlette.requests import Request
    scope = {
        "type": "http", "method": "POST", "path": "/prompt", "root_path": "",
        "query_string": b"", "scheme": "http", "server": ("test", 80),
        "client": ("test", 1), "http_version": "1.1",
        "headers": [(b"content-type", b"application/json")],
    }
    return Request(scope)


def test_resolve_sniff_unknown_category_falls_back_to_port(tmp_path):
    """空台只建了一个 sniff 服务：/prompt 里出现 SaveVideo → classify 判出 video，
    但 video 类别不存在 → 必须落回端口类别，不能 KeyError → 500。"""
    from arbiter.api import _resolve
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg)
    assert _call(app, "POST", "/api/services",
                 {"name": "img", "label": "文生图", "template": "text2image",
                  "base": "http://img.test"}).status_code == 200
    body = json.dumps({"3": {"class_type": "SaveVideo"}}).encode()

    cat, source = _resolve(_deps(cfg), _prompt_request(), "/prompt", body, "img", True)

    assert (cat, source) == ("img", "port")


class _BoomRuntime:
    """add_category 必炸：模拟端口被外部占用（Runtime._spawn 抛 RuntimeError）。"""

    async def add_category(self, name):
        raise RuntimeError("端口 18080 被占用")


def test_create_service_port_busy_returns_409_with_error(tmp_path):
    """代理口起不来时：409 + {"error"}，并且配置回滚（不留半截服务）。"""
    cfg = _empty_cfg(tmp_path)
    app, _ = _app(cfg, runtime=_BoomRuntime())

    resp = _call(app, "POST", "/api/services", FOO)

    assert resp.status_code == 409
    assert "启动代理口失败" in resp.json()["error"]
    assert "foo" not in cfg.categories
    assert "foo" not in cfg.backends
