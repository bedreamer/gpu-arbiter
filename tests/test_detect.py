"""内容嗅探与 prompt_id 粘性（§8 / §15 场景 4、10）：纯函数，无 IO、无 GPU。

gateway 一行不改，所以 18088 必须自己认出 audio/video（§8.2）；
认出之后还要按 prompt_id 记住类别，否则轮询 `/history/{id}` 会触发无谓切换（§8.3）。
"""

from __future__ import annotations

import json

from arbiter.detect import PromptSticky, classify, prompt_id_from_json


def _workflow(*class_types: str) -> bytes:
    """API-format workflow：``{node_id: {"class_type": ..., "inputs": {}}}``。"""
    body = {str(idx): {"class_type": name, "inputs": {}}
            for idx, name in enumerate(class_types)}
    return json.dumps(body).encode()


# --------------------------------------------------------------------------- classify
def test_classify_tts_node_is_audio():
    body = _workflow("CheckpointLoaderSimple", "IndexTTSEngineNode", "SaveAudio")
    assert classify(body, default="image") == ("audio", "sniff")


def test_classify_video_node_is_video():
    body = _workflow("MiniMaxH3", "CLIPTextEncode", "SaveVideo")
    assert classify(body, default="image") == ("video", "sniff")


def test_classify_plain_image_workflow_falls_back_to_default():
    body = _workflow("CheckpointLoaderSimple", "KSampler", "SaveImage")
    assert classify(body, default="image") == ("image", "default")


def test_classify_broken_or_empty_body_never_raises():
    """嗅探失败绝不能影响请求（§10.3）：一律回退默认类别。"""
    for body in (b"not json", b"", None, b'{"a": 1}', b"[]", b"{}"):
        assert classify(body, default="image") == ("image", "default")


def test_classify_audio_rule_wins_when_both_families_present():
    """规则按 rules 迭代顺序匹配，audio 在 video 之前（§8.2）。"""
    body = _workflow("MiniMaxH3", "IndexTTSEngineNode")
    assert classify(body, default="image") == ("audio", "sniff")


def test_classify_accepts_wrapped_prompt_body():
    """ComfyUI 原生请求体是 ``{"prompt": {...}}``，嗅探要能下钻。"""
    body = json.dumps({"prompt": json.loads(_workflow("MiniMaxH3")), "client_id": "x"})
    assert classify(body.encode(), default="image") == ("video", "sniff")


def test_classify_uses_configured_rules(cfg):
    """规则表来自配置（可热改），不是写死在代码里。"""
    rules = cfg["detect"]["rules"]
    assert classify(_workflow("Qwen3TTSEngineNode"), rules, cfg["detect"]["default_category"]) \
        == ("audio", "sniff")
    assert classify(_workflow("SVD"), rules, cfg["detect"]["default_category"]) \
        == ("video", "sniff")
    assert classify(_workflow("KSampler"), rules, cfg["detect"]["default_category"]) \
        == (cfg["detect"]["default_category"], "default")


def test_prompt_id_from_json():
    assert prompt_id_from_json(b'{"prompt_id": "abc"}') == "abc"
    assert prompt_id_from_json(b'{"prompt_id": ""}') is None
    assert prompt_id_from_json(b'{"number": 1}') is None
    assert prompt_id_from_json(b"not json") is None


# --------------------------------------------------------------------------- PromptSticky
def _sticky(now: list[float], ttl_s: float = 10, max_items: int = 512) -> PromptSticky:
    """时钟注入：TTL 与 LRU 都不用真 sleep。"""
    return PromptSticky(ttl_s=ttl_s, max_items=max_items,
                        clock=lambda: now[0], wall=lambda: now[0])


def test_sticky_returns_category_until_ttl_expires():
    now = [1000.0]
    sticky = _sticky(now, ttl_s=10)
    sticky.put("pid-1", "audio")
    assert sticky.get("pid-1") == "audio"

    now[0] += 11                       # 超过 TTL
    assert sticky.get("pid-1") is None
    assert len(sticky) == 0            # 过期顺手删掉，别留在表里占位


def test_sticky_evicts_oldest_beyond_max_items():
    now = [1000.0]
    sticky = _sticky(now, max_items=2)
    sticky.put("a", "llm")
    sticky.put("b", "image")
    sticky.put("c", "audio")
    assert len(sticky) == 2
    assert sticky.get("a") is None     # 最旧的被淘汰
    assert sticky.get("b") == "image"
    assert sticky.get("c") == "audio"


def test_sticky_recent_is_newest_first():
    now = [1000.0]
    sticky = _sticky(now)
    sticky.put("a", "llm", "port")
    now[0] += 1
    sticky.put("b", "audio", "sniff")
    items = sticky.recent(limit=5)
    assert [item["prompt_id"] for item in items] == ["b", "a"]
    for key in ("ts", "time", "prompt_id", "category", "source"):
        assert key in items[0]


def test_sticky_keeps_source_field():
    """控制台要显示判定依据（port/sniff/sticky），source 不能丢。"""
    now = [1000.0]
    sticky = _sticky(now)
    sticky.put("sniffed", "audio")              # 默认 source="sniff"
    sticky.put("explicit", "video", "sticky")
    sources = {item["prompt_id"]: item["source"] for item in sticky.recent(limit=5)}
    assert sources == {"sniffed": "sniff", "explicit": "sticky"}
