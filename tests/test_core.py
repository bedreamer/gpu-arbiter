"""核心逻辑单测：不依赖真实 GPU、不依赖真实后端。

v0.3 把「后端」拆成「类别 + 后端」两层，本文件的断言跟着改成类别维度
（``owner_category`` / ``acquire(category)`` / ``Stats`` 按类别记账）。
调度策略、切换矩阵、嗅探与粘性分别在 ``test_scheduling`` / ``test_detect``。

跑法：pytest -q  （或 python -m pytest tests -q）
"""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import FakeBackend, make_arb, set_owner

from arbiter import vram as vram_mod
from arbiter.config import ConfigError, deep_merge, flatten
from arbiter.core import EventBus, SwitchError
from arbiter.netinfo import build_endpoints, primary_admin_url
from arbiter.security import Guard, extract_token, host_ok, ip_allowed, token_ok
from arbiter.stats import Stats


# --------------------------------------------------------------------------- 配置
def test_defaults_and_validation(cfg):
    assert cfg["listen"]["categories"]["image"] != cfg["listen"]["admin"]
    assert set(cfg.backends) == {"comfy", "strata", "tela"}
    # 空文件 = 全套默认值：5 类别全启用，顺序固定（起口顺序依赖它）
    # 注意 DEFAULTS 不含 musicgen/music（那只在仓库根 config.json 里手工加过）
    assert cfg.enabled_categories == ["llm", "image", "video", "audio", "tela"]
    assert cfg.category("llm")["backend"] == "strata"
    assert cfg.category("image")["backend"] == "comfy"
    assert cfg.port("image") == cfg["listen"]["comfy"]   # v0.2 别名仍指向同一端口


def test_patch_whitelist_and_persist(cfg):
    data = cfg.patch({"backends": {"comfy": {"need_free_mib": 6000}}})
    assert data["backends"]["comfy"]["need_free_mib"] == 6000
    on_disk = json.loads(cfg.path.read_text(encoding="utf-8"))
    assert on_disk["backends"]["comfy"]["need_free_mib"] == 6000

    with pytest.raises(ConfigError):
        cfg.patch({"listen": {"comfy": 1}})  # 监听端口不可热改


def test_validate_rejects_bad_values(cfg):
    with pytest.raises(ConfigError):
        cfg.patch({"backends": {"comfy": {"need_free_mib": 999999}}})
    with pytest.raises(ConfigError):
        cfg.patch({"switch": {"queue_timeout_s": 0}})


def test_deep_merge_and_flatten():
    merged = deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"c": 3}})
    assert merged == {"a": {"b": 1, "c": 3}}
    assert flatten({"a": {"b": 1}}) == {"a.b": 1}


# --------------------------------------------------------------------------- 显存
def test_free_mib_parses_nvidia_smi(monkeypatch):
    monkeypatch.setattr(vram_mod, "_NVML", None)

    class R:
        returncode = 0
        stdout = "16376, 15830, NVIDIA GeForce RTX 4080 SUPER\n"

    monkeypatch.setattr(vram_mod.shutil, "which", lambda _: "nvidia-smi")
    monkeypatch.setattr(vram_mod.subprocess, "run", lambda *a, **k: R())
    info = vram_mod.query(0)
    assert info["total_mib"] == 16376
    assert info["used_mib"] == 15830
    assert info["free_mib"] == 546


def test_free_mib_returns_none_without_tool(monkeypatch):
    monkeypatch.setattr(vram_mod, "_NVML", None)
    monkeypatch.setattr(vram_mod.shutil, "which", lambda _: None)
    assert vram_mod.query(0) is None


# --------------------------------------------------------------------------- 仲裁
def test_acquire_fast_path_skips_switch(cfg):
    arb, fakes = make_arb(cfg)
    set_owner(arb, "image")
    ticket = asyncio.run(arb.acquire("image"))
    assert ticket.category == "image"
    assert arb.queues["image"].inflight == 1
    # 同类且有空位：既不该卸进程，也不该 free
    assert fakes["comfy"].released == 0 and fakes["comfy"].freed == 0
    assert fakes["strata"].released == 0


def test_switch_to_releases_other_backend(cfg):
    arb, fakes = make_arb(cfg)
    set_owner(arb, "llm")
    asyncio.run(arb.switch_to("image"))
    assert arb.owner_category == "image"
    assert arb.owner_backend == "comfy"
    assert fakes["strata"].released == 1        # 跨后端：卸掉对方进程
    assert fakes["comfy"].released == 0
    assert arb.metrics["switches_total"] == 1
    assert arb.history[-1].ok is True


def test_switch_fails_when_target_unhealthy(cfg):
    arb, fakes = make_arb(cfg, healthy=False)
    set_owner(arb, "image")
    with pytest.raises(SwitchError) as exc:
        asyncio.run(arb.switch_to("llm"))
    assert exc.value.code == 503
    # 原后端已被卸载，因此诚实标记为空闲；目标没被碰过
    assert arb.owner_category is None
    assert arb.owner_backend is None
    assert fakes["comfy"].released == 1
    assert fakes["strata"].released == 0
    assert arb.metrics["switch_failures_total"] == 1


def test_release_refuses_while_inflight(cfg):
    arb, _ = make_arb(cfg)
    arb.queues["image"].inflight = 1
    cfg["switch"]["drain_timeout_s"] = 0.3
    with pytest.raises(SwitchError):
        asyncio.run(arb._release("comfy"))  # noqa: SLF001


def test_inflight_counters_never_negative(cfg):
    arb, _ = make_arb(cfg)
    arb.exit("image")
    assert arb.inflight["image"] == 0
    arb.enter("image")
    assert arb.inflight["image"] == 1


def test_failed_release_keeps_owner(cfg):
    arb, _ = make_arb(cfg)
    set_owner(arb, "image")

    class Boom(FakeBackend):
        async def release(self, drain_timeout: float) -> None:
            raise SwitchError(503, "还在跑", retry=10)

    arb.backends["comfy"] = Boom("comfy")  # type: ignore[index]
    with pytest.raises(SwitchError):
        asyncio.run(arb.switch_to("llm"))
    assert arb.owner_category == "image"   # 没卸载成功，就不能丢掉占用者


def test_status_and_metrics_shape(cfg):
    arb, _ = make_arb(cfg)
    set_owner(arb, "image")
    status = arb.status()
    for key in ("owner", "owner_category", "owner_backend", "busy", "uptime_s", "inflight",
                "vram", "metrics", "backends", "categories", "detect", "history"):
        assert key in status
    assert status["owner_category"] == "image"
    assert status["owner_backend"] == "comfy"
    assert status["owner"] == "image"          # v0.2 兼容字段（托盘读它）

    names = [item["name"] for item in status["categories"]]
    assert names == ["llm", "image", "video", "audio", "tela"]
    image = next(item for item in status["categories"] if item["name"] == "image")
    for key in ("label", "port", "inflight", "queue_len", "head_wait_s", "max_inflight",
                "max_queue", "need_free_mib", "priority", "served_total", "owner"):
        assert key in image
    assert image["owner"] is True and image["port"] == cfg.port("image")

    text = arb.prometheus()
    assert 'arbiter_owner_category{category="image"} 1' in text
    assert 'arbiter_owner{backend="comfy"} 1' in text
    assert "arbiter_vram_free_mib" in text


# --------------------------------------------------------------------------- 事件
def test_event_bus_fanout_and_overflow(cfg):
    bus = EventBus(maxsize=1)
    q1, q2 = bus.subscribe(), bus.subscribe()
    bus.publish("switch_done", dst="image")
    assert q1.get_nowait()["dst"] == "image"
    assert q2.get_nowait()["kind"] == "switch_done"
    bus.publish("a")
    bus.publish("b")  # 队列满，丢弃而不是抛异常
    bus.unsubscribe(q1)
    bus.publish("c")
    assert q2.qsize() == 1


# --------------------------------------------------------------------------- 访问控制
def test_ip_allowed_exact_and_cidr():
    assert ip_allowed("192.0.2.10", ["192.0.2.0/24"]) is True
    assert ip_allowed("198.51.100.5", ["192.0.2.0/24"]) is False
    assert ip_allowed("127.0.0.1", []) is True          # 空 = 不限
    assert ip_allowed(None, ["192.0.2.0/24"]) is False
    assert ip_allowed("::1", ["::1"]) is True


def test_token_ok():
    assert token_ok("", None) is True                   # 未设令牌 = 不校验
    assert token_ok("0123456789abcdef", "0123456789abcdef") is True
    assert token_ok("0123456789abcdef", "wrong") is False
    assert token_ok("0123456789abcdef", None) is False


def test_host_ok_exact_and_wildcard():
    assert host_ok("192.0.2.10:18099", ["192.0.2.10"]) is True
    assert host_ok("evil.example.com:18099", ["192.0.2.10"]) is False
    assert host_ok("a.example.com", ["*.example.com"]) is True
    assert host_ok("[::1]:18099", ["::1"]) is True
    assert host_ok("anything", []) is True               # 空 = 不校验


def test_guard_admin_vs_proxy(cfg):
    guard = Guard(cfg)
    cfg.data["security"] = {
        "token": "0123456789abcdef",
        "allow_admin_from": ["192.0.2.0/24"],
        "trusted_hosts": [],
    }
    assert guard.check("192.0.2.50", None, "h")[0] is False            # 缺令牌
    assert guard.check("192.0.2.50", "0123456789abcdef", "h")[0] is True
    assert guard.check("10.0.0.1", "0123456789abcdef", "h")[0] is False  # 不在白名单
    assert guard.check(None, None, "h", admin=False)[0] is True          # 代理口不查 IP/令牌


def test_config_rejects_bad_security(cfg):
    with pytest.raises(ConfigError):
        cfg.patch({"security": {"token": "short"}})
    with pytest.raises(ConfigError):
        cfg.patch({"security": {"allow_admin_from": ["not-a-cidr"]}})
    # 合法令牌可以热更新
    patched = cfg.patch({"security": {"token": "0123456789abcdef"}})
    assert patched["security"]["token"] == "0123456789abcdef"


def test_extract_token_sources():
    assert extract_token({"authorization": "Bearer abc"}, {}) == "abc"
    assert extract_token({}, {"token": "xyz"}) == "xyz"
    assert extract_token({"x-arbiter-token": "t"}, {}) == "t"
    assert extract_token({}, {}) is None


# --------------------------------------------------------------------------- 统计
def test_stats_counts_requests(tmp_path):
    st = Stats(tmp_path / "stats.json", ["llm", "image"])
    st.record_request("image", 200, 120.0)
    st.record_request("image", 404, 5.0)
    st.record_request("image", 500, 30.0)
    st.record_request("llm", None, 0.0, rejected=True)
    snap = st.snapshot()
    assert snap["requests"]["image"]["total"] == 3
    assert snap["requests"]["image"]["ok"] == 1
    assert snap["requests"]["image"]["client_error"] == 1
    assert snap["requests"]["image"]["server_error"] == 1
    assert snap["requests"]["llm"]["rejected"] == 1
    assert snap["requests"]["image"]["latency_ms_max"] == 120.0
    assert snap["requests_total"] == 4


def test_stats_switch_and_persist(tmp_path):
    path = tmp_path / "stats.json"
    st = Stats(path, ["llm", "image", "audio"])
    st.record_switch("llm", "image", True, 12.5)          # 跨后端
    st.record_switch("image", "audio", False, 3.0, cross=False)   # 同后端换类
    st.save()
    assert path.exists()

    again = Stats(path, ["llm", "image", "audio"])   # 模拟重启
    snap = again.snapshot()
    assert snap["version"] == 2                      # 维度已切到类别
    assert snap["switches"]["total"] == 2
    assert snap["switches"]["ok"] == 1
    assert snap["switches"]["failed"] == 1
    assert snap["switches"]["by_pair"]["llm->image"]["ok"] == 1
    assert snap["switches"]["by_kind"]["cross"]["ok"] == 1
    assert snap["switches"]["by_kind"]["same"]["failed"] == 1
    assert snap["switches"]["seconds_avg"] == 12.5


def test_stats_reset(tmp_path):
    st = Stats(None, ["image"])
    st.record_request("image", 200)
    assert st.snapshot()["requests_total"] == 1
    st.reset()
    assert st.snapshot()["requests_total"] == 0


def test_stats_tolerates_broken_file(tmp_path):
    path = tmp_path / "stats.json"
    path.write_text("{not json", encoding="utf-8")
    st = Stats(path, ["image"])
    assert st.snapshot()["requests_total"] == 0   # 降级为空统计，不抛异常


def test_arbiter_records_request_on_exit(cfg):
    arb, _ = make_arb(cfg)
    started = arb.enter("image")
    arb.exit("image", started, 200)
    item = arb.stats.snapshot()["requests"]["image"]
    assert item["ok"] == 1
    assert item["latency_ms_avg"] >= 0


def test_arbiter_records_rejected(cfg):
    arb, _ = make_arb(cfg)
    arb.reject("image", 503)
    assert arb.stats.snapshot()["requests"]["image"]["rejected"] == 1


def test_switch_updates_stats(cfg):
    arb, _ = make_arb(cfg)
    set_owner(arb, "llm")
    asyncio.run(arb.switch_to("image"))
    sw = arb.stats.snapshot()["switches"]
    assert sw["ok"] == 1 and sw["total"] == 1
    assert sw["by_pair"]["llm->image"]["ok"] == 1
    assert sw["by_kind"]["cross"]["ok"] == 1


# --------------------------------------------------------------------------- 端点
def test_build_endpoints_loopback_only(cfg):
    cfg.data["listen"]["host"] = "127.0.0.1"
    cfg.data["listen"]["admin_host"] = ""
    e = build_endpoints(cfg)
    assert e["admin"] == ["http://127.0.0.1:18099"]
    assert set(e) == {"admin", "llm", "image", "video", "audio", "tela"}   # 键是类别名，不是后端名
    assert all("127.0.0.1" in u for u in e["image"])
    assert primary_admin_url(e) == "http://127.0.0.1:18099"


def test_build_endpoints_lan(monkeypatch, cfg):
    cfg.data["listen"]["host"] = "0.0.0.0"
    cfg.data["listen"]["admin_host"] = "0.0.0.0"
    monkeypatch.setattr("arbiter.netinfo.local_ips", lambda: ["192.0.2.10"])
    e = build_endpoints(cfg)
    assert e["admin"][0] == "http://127.0.0.1:18099"
    assert "http://192.0.2.10:18099" in e["admin"]
    assert "http://192.0.2.10:18088" in e["image"]
    assert "http://192.0.2.10:18080" in e["llm"]
    assert "http://192.0.2.10:18081" in e["video"]
    assert "http://192.0.2.10:18082" in e["audio"]
    assert primary_admin_url(e) == "http://192.0.2.10:18099"   # 优先给局域网地址


def test_build_endpoints_admin_bound_loopback(monkeypatch, cfg):
    # 代理对外、控制台只本机：admin 不应出现局域网地址
    cfg.data["listen"]["host"] = "0.0.0.0"
    cfg.data["listen"]["admin_host"] = "127.0.0.1"
    monkeypatch.setattr("arbiter.netinfo.local_ips", lambda: ["192.0.2.10"])
    e = build_endpoints(cfg)
    assert e["admin"] == ["http://127.0.0.1:18099"]
    assert "http://192.0.2.10:18088" in e["image"]


def test_build_endpoints_skips_disabled_category(cfg):
    """禁用类别不该出现在端点表里：控制台会照着它显示「打不开的地址」。"""
    cfg.data["categories"]["video"]["enabled"] = False
    cfg.data["categories"]["audio"]["enabled"] = False
    e = build_endpoints(cfg)
    # 只禁了 video/audio：tela 默认 enabled，应当照旧出现在端点表里
    assert set(e) == {"admin", "llm", "image", "tela"}


def test_tray_image():
    from arbiter.tray import make_image
    img = make_image(64)
    assert img.size == (64, 64)
    assert img.mode == "RGBA"


def test_backend_address_hot_update(cfg):
    cfg.patch({"backends": {"comfy": {
        "base": "http://127.0.0.1:9999",
        "label": "ComfyUI-B",
        "ws": "ws://127.0.0.1:9999",
    }}})
    assert cfg.backend("comfy")["base"] == "http://127.0.0.1:9999"
    assert cfg.backend("comfy")["label"] == "ComfyUI-B"
    with pytest.raises(ConfigError):
        cfg.patch({"backends": {"comfy": {"ws": "http://nope"}}})
    with pytest.raises(ConfigError):
        cfg.patch({"backends": {"comfy": {"label": "  "}}})
