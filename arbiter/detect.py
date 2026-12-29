"""18088 兼容入口的内容嗅探 + prompt_id 粘性表（设计文档 §8）。

**为什么需要嗅探**：gateway 的 `comfyui.base_url` 只有一个（18088），image /
video / audio 三类请求全从这一个口进。若 18088 固定按 `image` 归类，TTS 请求
就会被排进图像队列，白白多付一次同后端切换（5–15s）。所以只在 `POST /prompt`
上按 workflow 的 `class_type` 反推类别，其余路径沿用端口默认类别。

**为什么需要粘性**：gateway 的调用链是 `/prompt` -> 轮询 `/history/{id}` ->
`/view?filename=`。后两步的 body 里没有 workflow，重新嗅探只能拿到端口默认
类别；若此时 owner 是 `audio`，就会触发一次无谓的 audio↔image 切换。所以
`/prompt` 拿到 `prompt_id` 后记住它属于哪一类，后续轮询按 id 命中。

本模块只有纯函数加一个 TTL/LRU 容器：不做 IO、不依赖 fastapi/config，
既方便单测，也方便将来挪到别的代理实现里复用。
"""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Any

# 端口默认类别（§8.2）：18088 的显式语义是 image，嗅探不出来就按它算。
DEFAULT_CATEGORY = "image"

# §8.2 的规则表：值是 ComfyUI 节点类名前缀。**顺序即优先级**，audio 在 video 之前
# —— TTS 工作流里偶尔混入通用保存节点，错判成 video 会让队列多等一个 12000 MiB
# 的显存门槛，错判成 audio 只需 8000 MiB 且切换更快，代价不对称。
DEFAULT_RULES: dict[str, tuple[str, ...]] = {
    "audio": (
        "IndexTTSEngineNode",
        "UnifiedTTSTextNode",
        "CosyVoiceEngineNode",
        "Qwen3TTSEngineNode",
        "F5TTSEngineNode",
        "SaveAudio",
    ),
    "video": ("MiniMaxH3", "LTXVScheduler", "WanVideo", "SVD", "SaveVideo"),
}

# §8.3 给的取值：600s 覆盖得住慢速视频任务的轮询窗口，512 条装得下排队批次。
STICKY_TTL_S = 600.0
STICKY_MAX_ITEMS = 512


def _loads(body: bytes | str | None) -> Any:
    """把请求/响应体解析成 JSON；任何失败都返回 None。

    嗅探失败绝不能影响请求本身（§8.2 第 4 条 / §10.3）：宁可回退端口默认类别，
    也不要因为一个畸形 body 让客户端的请求 400。
    """
    if not body:
        return None
    try:
        return json.loads(body)
    except (TypeError, ValueError):  # ValueError 含 JSONDecodeError / UnicodeDecodeError
        return None


def _walk(node: Any, found: dict[str, None], depth: int) -> None:
    """递归收集 class_type；`found` 当有序去重集合用（dict 保插入序）。"""
    if depth < 0:
        return
    if isinstance(node, dict):
        class_type = node.get("class_type")
        if isinstance(class_type, str) and class_type:
            found.setdefault(class_type, None)
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return
    for child in children:
        if isinstance(child, (dict, list)):
            _walk(child, found, depth - 1)


def class_types(workflow: Any, max_depth: int = 4) -> list[str]:
    """提取 workflow 里全部 class_type（去重，保持首次出现顺序）。

    兼容三种实际形态：API-format 的 `{node_id: {...}}`、顶层是 list，
    以及 ComfyUI 原生请求体 `{"prompt": {workflow}, "client_id": ...}` 的包装。
    顶层 value 不是 dict/list 的一律跳过 —— ComfyUI 的 workflow 里混着标量
    配置（`"client_id"`、`"extra_data"`）是常态，不能假设结构规整。
    `max_depth` 防病态深嵌套把递归拖死；workflow 实际只有 2–3 层。
    """
    found: dict[str, None] = {}
    _walk(workflow, found, max_depth)
    return list(found)


def _match(name: str, pattern: str) -> bool:
    """节点名是否命中规则：大小写不敏感的前缀匹配。

    用前缀而不是全等：规则表里写的是模型族名（`MiniMaxH3`、`WanVideo`），
    而实际节点名常带后缀（`WanVideoSampler`、`MiniMaxH3ImageToVideo`），
    全等会漏判。也不用子串包含，避免把 `NotSVD` 这类无关名字算进来。
    """
    if not pattern:
        return False
    name_l = name.lower()
    pattern_l = pattern.lower()
    return name_l == pattern_l or name_l.startswith(pattern_l)


def classify(
    body: bytes | str | None,
    rules: Mapping[str, Sequence[str]] | None = None,
    default: str = DEFAULT_CATEGORY,
) -> tuple[str, str]:
    """按 workflow 的 class_type 判定请求类别，返回 `(category, source)`。

    `source` 取值只有两种：`"sniff"`（规则命中）与 `"default"`（body 为空 /
    非 JSON / 没有 workflow / 一条规则都没命中）。**任何情况下都不抛异常**
    —— 调用方（透明代理）拿到的一定是可直接排队用的类别。

    `rules` 为 None 时用 `DEFAULT_RULES`；显式传空 dict 表示「不嗅探」，
    此时一律返回 `(default, "default")`（配置里把规则清空即整体降级）。
    """
    names = class_types(_loads(body))
    if not names:
        return default, "default"
    table = DEFAULT_RULES if rules is None else rules
    for category, patterns in table.items():
        if any(_match(name, pattern) for name in names for pattern in patterns):
            return category, "sniff"
    return default, "default"


def prompt_id_from_json(body: bytes | str | None) -> str | None:
    """从 `/prompt` 的响应体里取 `prompt_id`；取不到返回 None（不抛异常）。"""
    data = _loads(body)
    if not isinstance(data, dict):
        return None
    prompt_id = data.get("prompt_id")
    if isinstance(prompt_id, str) and prompt_id.strip():
        return prompt_id
    return None


class PromptSticky:
    """`prompt_id -> 类别` 的 TTL + LRU 表（§8.3）。

    `/prompt` 返回后写入，`/history/{id}` 与 `/view` 进来时优先查它，命中就
    不再按端口默认类别排队。

    容量与 TTL 都取保守值：淘汰/过期只会退化成「重新按端口默认类别判定」，
    最坏情况是多一次切换，不会报错，所以不需要在这里做复杂的持久化。

    只在事件循环线程里用（写入与读取之间没有 await），因此不加锁；
    要跨线程用请由调用方自己保证。
    """

    def __init__(
        self,
        ttl_s: float = STICKY_TTL_S,
        max_items: int = STICKY_MAX_ITEMS,
        clock: Callable[[], float] | None = None,
        wall: Callable[[], float] | None = None,
    ) -> None:
        # 两个时钟分开：clock 是单调时钟，只算 TTL（系统改时间不影响过期判断）；
        # wall 是墙钟，只用来给控制台的嗅探日志显示 HH:MM:SS。
        # 都做成可注入，单测就能推进时间而不 sleep。
        self.ttl_s = float(ttl_s)
        self.max_items = max(1, int(max_items))
        self._clock = clock or time.monotonic
        self._wall = wall or time.time
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._items)

    def put(self, prompt_id: str, category: str, source: str = "sniff") -> None:
        """记一条映射；超过 `max_items` 淘汰最旧的一条。空 id 直接忽略。"""
        if not prompt_id:
            return
        self._items[prompt_id] = {
            "category": category,
            "source": source,
            "mono": self._clock(),
            "at": self._wall(),
        }
        self._items.move_to_end(prompt_id)  # 重复 put 视为最新
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)

    def get(self, prompt_id: str) -> str | None:
        """命中返回类别；不存在或已过期返回 None（过期顺手删除）。"""
        entry = self._items.get(prompt_id)
        if entry is None:
            return None
        if self._is_expired(entry):
            self._items.pop(prompt_id, None)
            return None
        self._items.move_to_end(prompt_id)  # 命中即刷新 LRU 位置
        return str(entry["category"])

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """最近 `limit` 条（新 -> 旧），给控制台的「嗅探日志」面板用（§11）。"""
        if limit <= 0:
            return []
        out: list[dict[str, Any]] = []
        expired: list[str] = []
        for prompt_id, entry in reversed(self._items.items()):
            if self._is_expired(entry):
                expired.append(prompt_id)
                continue
            out.append({
                "ts": round(float(entry["at"]), 3),
                "time": time.strftime("%H:%M:%S", time.localtime(float(entry["at"]))),
                "prompt_id": prompt_id,
                "category": entry["category"],
                "source": entry["source"],
            })
            if len(out) >= limit:
                break
        for prompt_id in expired:  # 先收集后删除，避免边遍历边改容器
            self._items.pop(prompt_id, None)
        return out

    def clear(self) -> None:
        self._items.clear()

    def _is_expired(self, entry: dict[str, Any]) -> bool:
        # ttl_s <= 0 视为不过期：压测或排障时想关掉 TTL 就配 0。
        if self.ttl_s <= 0:
            return False
        return (self._clock() - float(entry["mono"])) > self.ttl_s
