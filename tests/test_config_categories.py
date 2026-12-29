"""配置层新契约（§9 / §15 场景 9）：类别段、向后兼容推导、校验与热改。

这些用例直接读配置，不起 Arbiter —— 配置非法必须在进程启动前就炸，
而不是等到第一个请求打进来才发现端口撞了。
"""

from __future__ import annotations

import json

import pytest

from arbiter.config import Config, ConfigError
from arbiter.netinfo import build_endpoints


def _load(tmp_path, data: dict) -> Config:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return Config(path)


def test_legacy_config_derives_llm_and_image_only(tmp_path):
    """§9.2：没有 categories 段的旧配置推导 llm+image，video/audio 不监听。"""
    # v1.4 起 DEFAULTS 的 backends 是空的（空中台）：旧配置得自己写全 health_path / label，
    # 不会再从 DEFAULTS 补（deep_merge 只补 DEFAULTS 里有的键）。
    # 另：LEGACY_CATEGORIES 里还有 tela（disabled）指着 tela 后端，而 _validate_categories
    # 对 disabled 类别同样校验 backend 存在 —— 所以这里得把 tela 后端也写上（已上报 todo：
    # 真正的 v0.2 配置只有 comfy+strata，会被这条校验拦住）。
    cfg = _load(tmp_path, {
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
    assert cfg.category("video")["enabled"] is False
    assert cfg.category("audio")["enabled"] is False
    assert cfg.category("tela")["enabled"] is False   # 旧配置不能把新类别默默开起来
    # 端口沿用旧字段别名，need_free_mib 继承后端的标定值
    assert cfg.port("llm") == 19080
    assert cfg.port("image") == 19088
    assert cfg.category("llm")["need_free_mib"] == 9000
    assert cfg.category("image")["need_free_mib"] == 11000
    # 端点表只列真正会监听的口，避免控制台显示打不开的地址
    assert set(build_endpoints(cfg)) == {"admin", "llm", "image"}


def test_duplicate_ports_rejected(tmp_path):
    """admin 与某个启用类别撞端口会有一个服务起不来，必须加载期就拒。"""
    with pytest.raises(ConfigError):
        _load(tmp_path, {"listen": {
            "admin": 18088,
            "categories": {"llm": 18080, "image": 18088, "video": 18081, "audio": 18082},
        }})


def test_unknown_default_category_rejected(cfg):
    with pytest.raises(ConfigError):
        cfg.patch({"detect": {"default_category": "nope"}})


def test_category_invalid_values_rejected(cfg):
    with pytest.raises(ConfigError):
        cfg.patch({"categories": {"image": {"max_inflight": 0}}})
    with pytest.raises(ConfigError):
        cfg.patch({"categories": {"image": {"priority": 1001}}})
    with pytest.raises(ConfigError):
        cfg.patch({"categories": {"image": {"label": "  "}}})


def test_tela_defaults_wired(cfg):
    """空配置 = 全套默认值：tela 后端/类别/端口/空闲卸载必须按集成契约到位。"""
    backend = cfg.backend("tela")
    assert backend["base"] == "http://127.0.0.1:8765"
    assert backend["health_path"] == "/health"
    assert backend["unload_path"] == "/free"
    assert backend["need_free_mib"] == 12000
    assert backend["gpu"] == 0
    assert backend["label"] == "Tela"

    spec = cfg.category("tela")
    assert spec["backend"] == "tela"
    assert spec["label"] == "Tela 视频"
    assert spec["priority"] == 55
    assert spec["need_free_mib"] == 12000
    assert spec["max_inflight"] == 1
    assert spec["max_queue"] == 16
    assert spec["sniff"] is False
    assert spec["enabled"] is True
    assert cfg.port("tela") == 18084
    assert cfg["idle_unload_s"]["tela"] == 0
    # 顺序即起监听口的顺序，tela 排在默认类别最后
    assert cfg.enabled_categories[-1] == "tela"


def test_tela_fields_hot_editable(cfg):
    """tela 的参数要能在控制台调：白名单必须自动覆盖到新后端/新类别。"""
    cfg.patch({"categories": {"tela": {"max_inflight": 2}}})
    assert cfg.category("tela")["max_inflight"] == 2
    cfg.patch({"backends": {"tela": {"need_free_mib": 8000}}})
    assert cfg.backend("tela")["need_free_mib"] == 8000
    cfg.patch({"idle_unload_s": {"tela": 300}})
    assert cfg["idle_unload_s"]["tela"] == 300
    # 换端口/换后端等于换拓扑，必须重启
    with pytest.raises(ConfigError):
        cfg.patch({"categories": {"tela": {"backend": "comfy"}}})


def test_category_max_inflight_hot_editable(cfg):
    """并发上限可热改（UI 上要能调），改完立即写盘。"""
    cfg.patch({"categories": {"audio": {"max_inflight": 3}}})
    assert cfg.category("audio")["max_inflight"] == 3
    on_disk = json.loads(cfg.path.read_text(encoding="utf-8"))
    assert on_disk["categories"]["audio"]["max_inflight"] == 3
    # 换后端等于换拓扑（端口/卸载方式全变），不允许热改
    with pytest.raises(ConfigError):
        cfg.patch({"categories": {"audio": {"backend": "strata"}}})
