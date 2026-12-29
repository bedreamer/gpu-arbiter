"""auto_unload 配置层契约（brief「共享契约」）。

覆盖四块：DEFAULTS 默认值 / scene_enabled 判定优先级 / Config 校验 / 热更新落盘。
只碰配置对象：不起 Arbiter、不连后端、不依赖 GPU。
"""

from __future__ import annotations

import json

import pytest

from arbiter.config import DEFAULTS, SCENES, Config, ConfigError, scene_enabled

DEFAULT_SECTION = {
    "enabled": True,
    "switch_cross": True,
    "switch_same": True,
    "idle": True,
    "categories": {},
}


def _load(tmp_path, data: dict) -> Config:
    """把整份配置写盘再加载：校验必须在启动期就炸，而不是等第一个请求。"""
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return Config(path)


def _section(**overrides) -> dict:
    """构造 auto_unload 段：默认全开，按 overrides 覆盖。"""
    section = {
        "enabled": True,
        "switch_cross": True,
        "switch_same": True,
        "idle": True,
        "categories": {},
    }
    section.update(overrides)
    return section


# ---------- 1. DEFAULTS ----------


def test_defaults_auto_unload_section():
    """DEFAULTS 必须有 auto_unload：4 个 bool 开关默认 True + 空 categories。"""
    assert DEFAULTS["auto_unload"] == DEFAULT_SECTION
    assert SCENES == ("switch_cross", "switch_same", "idle")
    for key in ("enabled", *SCENES):
        assert isinstance(DEFAULTS["auto_unload"][key], bool)


def test_empty_config_file_gets_auto_unload_defaults(cfg):
    """空配置文件 = 全套默认值：auto_unload 全开，五个场景判定为 True。"""
    assert cfg["auto_unload"] == DEFAULT_SECTION
    for scene in SCENES:
        assert cfg.auto_unload_enabled(scene) is True
        assert cfg.auto_unload_enabled(scene, "llm") is True


# ---------- 2. scene_enabled 纯函数 ----------


def test_scene_enabled_missing_section_is_true():
    """旧配置没有 auto_unload 键 → 向后兼容，三个场景全开。"""
    legacy = {"categories": {"llm": {"enabled": True}}}
    for scene in SCENES:
        assert scene_enabled(legacy, scene) is True
        assert scene_enabled(legacy, scene, "llm") is True


@pytest.mark.parametrize("bad", [None, True, "yes", [], 1])
def test_scene_enabled_non_dict_section_is_true(bad):
    """auto_unload 不是对象时按「未配置」处理 → True。

    理由：旧/手写坏配置不能因为段类型不对就静默关掉自动卸载（那会让显存悄悄涨）。
    """
    assert scene_enabled({"auto_unload": bad}, "idle") is True


def test_scene_enabled_master_switch_off_disables_all_scenes():
    """enabled=False 是总闸：三个场景全 False，即使类别显式覆盖为 True。"""
    data = {
        "auto_unload": _section(
            enabled=False,
            categories={"llm": {"switch_cross": True, "switch_same": True, "idle": True}},
        )
    }
    for scene in SCENES:
        assert scene_enabled(data, scene) is False
        assert scene_enabled(data, scene, "llm") is False


def test_scene_enabled_category_override_wins_over_global():
    """类别覆盖优先于全局：全局 False + 类别 True → True；全局 True + 类别 False → False。"""
    off_globally = {
        "auto_unload": _section(
            switch_cross=False,
            switch_same=False,
            idle=False,
            categories={"llm": {"switch_cross": True, "switch_same": True, "idle": True}},
        )
    }
    for scene in SCENES:
        assert scene_enabled(off_globally, scene) is False
        assert scene_enabled(off_globally, scene, "llm") is True

    on_globally = {"auto_unload": _section(categories={"image": {"idle": False}})}
    assert scene_enabled(on_globally, "idle", "image") is False
    assert scene_enabled(on_globally, "idle") is True
    assert scene_enabled(on_globally, "idle", "video") is True


def test_scene_enabled_partial_override_inherits_global():
    """只写一个场景时，该类别其余场景继承全局值。"""
    data = {
        "auto_unload": _section(
            switch_cross=False,
            categories={"llm": {"idle": False}},
        )
    }
    assert scene_enabled(data, "idle", "llm") is False
    assert scene_enabled(data, "switch_cross", "llm") is False  # 未覆盖 → 继承全局 False
    assert scene_enabled(data, "switch_same", "llm") is True  # 未覆盖 → 继承全局 True


def test_scene_enabled_unknown_category_inherits_global():
    """categories 里没有该类别（或 category 为 None）→ 继承全局。"""
    data = {"auto_unload": _section(idle=False, categories={"llm": {"idle": True}})}
    assert scene_enabled(data, "idle", "nope") is False
    assert scene_enabled(data, "idle", None) is False


def test_scene_enabled_unknown_scene_falls_back_to_default_true():
    """scene 传非法名 → True（不抛异常）。

    理由：契约写法是「否则 auto_unload.get(scene, True)」，非法名等价于「该场景未配置」，
    走缺省 True —— 与「缺 auto_unload 键 → True」的向后兼容口径一致，不会静默关掉卸载；
    调用点只传常量 SCENES，非法名只能是调用方笔误，让纯判定函数抛异常只会把笔误
    变成请求期 500。总闸 enabled=False 仍然优先。
    """
    data = {"auto_unload": _section()}
    assert scene_enabled(data, "bogus") is True
    assert scene_enabled(data, "bogus", "llm") is True
    assert scene_enabled({"auto_unload": _section(enabled=False)}, "bogus") is False


def test_config_facade_delegates_to_scene_enabled(cfg):
    """Config.auto_unload_enabled 是 scene_enabled 的门面，二者结果必须一致。"""
    cfg.patch({"auto_unload": {"idle": False, "categories": {"llm": {"idle": True}}}})
    for scene in SCENES:
        for category in (None, "llm", "image"):
            assert cfg.auto_unload_enabled(scene, category) is scene_enabled(
                cfg.data, scene, category
            )
    assert cfg.auto_unload_enabled("idle", "llm") is True
    assert cfg.auto_unload_enabled("idle") is False


# ---------- 3. Config 校验 ----------


@pytest.mark.parametrize("bad", ["yes", 1, 0, None, [], [True]])
def test_auto_unload_must_be_object(tmp_path, bad):
    """auto_unload 非对象 → ConfigError。"""
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": bad})


@pytest.mark.parametrize("field", ["enabled", "switch_cross", "switch_same", "idle"])
@pytest.mark.parametrize("bad", ["yes", "true", 1, 0, None, []])
def test_auto_unload_switches_must_be_strict_bool(tmp_path, field, bad):
    """布尔字段写成 "yes" / 1 必须拒：1 会被 truthy 误判，字符串 "false" 更危险。"""
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": {field: bad}})


def test_auto_unload_categories_must_be_object(tmp_path):
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": {"categories": "yes"}})
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": {"categories": []}})


def test_auto_unload_categories_unknown_category_rejected(tmp_path):
    """categories 的键必须是 data["categories"] 里已有的类别名。"""
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": {"categories": {"bogus": {"idle": False}}}})


def test_auto_unload_override_must_be_object(tmp_path):
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": {"categories": {"llm": "yes"}}})


def test_auto_unload_override_key_not_scene_rejected(tmp_path):
    """覆盖键必须是 SCENES 之一，拼错（如 switch_cros）不能静默失效。"""
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": {"categories": {"llm": {"bogus": True}}}})
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": {"categories": {"llm": {"switch_cros": False}}}})


@pytest.mark.parametrize("bad", ["yes", 1, 0, None, []])
def test_auto_unload_override_value_must_be_strict_bool(tmp_path, bad):
    with pytest.raises(ConfigError):
        _load(tmp_path, {"auto_unload": {"categories": {"llm": {"idle": bad}}}})


# ---------- 4. 热更新 ----------


def test_patch_auto_unload_idle_false_persists(cfg):
    """patch 单个全局开关：内存生效 + 落盘 + 重读后仍生效。"""
    cfg.patch({"auto_unload": {"idle": False}})
    assert cfg["auto_unload"]["idle"] is False
    # 其余开关不被覆盖掉
    assert cfg["auto_unload"]["enabled"] is True
    assert cfg["auto_unload"]["switch_cross"] is True

    on_disk = json.loads(cfg.path.read_text(encoding="utf-8"))
    assert on_disk["auto_unload"]["idle"] is False
    assert set(on_disk["auto_unload"]) == set(DEFAULT_SECTION)

    reloaded = Config(cfg.path)
    assert reloaded.auto_unload_enabled("idle") is False
    assert reloaded.auto_unload_enabled("switch_cross") is True


def test_patch_auto_unload_category_override_persists(cfg):
    """patch 类别覆盖：只影响该类别该场景，其他类别仍继承全局。"""
    cfg.patch({"auto_unload": {"categories": {"llm": {"switch_cross": False}}}})
    assert cfg.auto_unload_enabled("switch_cross", "llm") is False
    assert cfg.auto_unload_enabled("switch_cross", "image") is True
    assert cfg.auto_unload_enabled("switch_same", "llm") is True

    on_disk = json.loads(cfg.path.read_text(encoding="utf-8"))
    assert on_disk["auto_unload"]["categories"]["llm"]["switch_cross"] is False

    reloaded = Config(cfg.path)
    assert reloaded.auto_unload_enabled("switch_cross", "llm") is False


def test_patch_auto_unload_enabled_false_persists(cfg):
    """总闸可热关：关掉后所有场景（含类别覆盖）都判 False。"""
    cfg.patch({"auto_unload": {"enabled": False}})
    assert cfg.auto_unload_enabled("idle") is False
    assert cfg.auto_unload_enabled("switch_cross", "llm") is False
    on_disk = json.loads(cfg.path.read_text(encoding="utf-8"))
    assert on_disk["auto_unload"]["enabled"] is False


def test_patch_auto_unload_unknown_key_rejected(cfg):
    """未知键被白名单拒，且失败后内存配置不被污染。"""
    before = json.dumps(cfg.data, sort_keys=True)
    with pytest.raises(ConfigError):
        cfg.patch({"auto_unload": {"bogus": True}})
    assert json.dumps(cfg.data, sort_keys=True) == before


def test_patch_auto_unload_invalid_value_rejected_without_side_effect(cfg):
    """非法值（"yes"）走 validate 被拒，内存与磁盘都保持原值。"""
    with pytest.raises(ConfigError):
        cfg.patch({"auto_unload": {"idle": "yes"}})
    assert cfg["auto_unload"]["idle"] is True
    assert "auto_unload" not in json.loads(cfg.path.read_text(encoding="utf-8"))
