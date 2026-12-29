# 多类别互斥调度设计（LLM / Image / Video / Audio）

> 状态：**已实现**（v0.3，2026-12）
> 目标版本：v0.3
> 前置：现有 v0.2 的双后端互斥（`comfy` / `strata`）已在生产运行
> 范围：本文是 **v0.3 的四类别设计稿**；后续增量（`music`，v1.1.2；`tela`，本次集成）见 §17。

---

## 0. 摘要

把 Arbiter 从「**两个后端二选一**」升级为「**四个类别排队互斥**」（后续又添了 `music` / `tela`，现为六类别，见 §17）：

```
客户端 ──► :18080 (LLM)   ─┐
客户端 ──► :18088 (Image)  │
客户端 ──► :18081 (Video)  ├─ GPU Arbiter（分类队列 + 独占锁 + 显存探针）
客户端 ──► :18082 (Audio)  │        ├─► Strata  :8081   （LLM）
控制台 ──► :18099          ─┘        └─► ComfyUI :8188   （Image / Video / Audio）
```

四类互斥：任意时刻只有一个类别持有 GPU。切换由请求触发，Arbiter 自动调用后端的卸载接口腾显存。

**关键约束**：`comfyui-gateway` **无需改代码**——v1.0.3 起支持按模板覆盖请求地址
（`/v1/routes` + `routes.yaml`），把 audio / video 模板指向对应端口即可。

---

## 1. 现状与问题

### 1.1 现状（v0.2）

| 维度 | 实现 |
|---|---|
| 后端数 | 2（`comfy` → 8188，`strata` → 8081） |
| 端口 | `listen.comfy=18088`、`listen.strata=18080`、`listen.admin=18099` |
| 互斥粒度 | **后端进程**（同一时刻只有一个是 owner） |
| 排队 | 无显式队列：请求抢全局 `asyncio.Lock`，抢不到等 `queue_timeout_s` 后 503 |
| 卸载 | `comfy` → 轮询 `/api/queue` 空了再 `POST /api/free`；`strata` → `POST /unload?wait=1` |
| 状态机 | `Idle → Acquiring → Draining → Releasing → WaitingVRAM → Probing → Serving` |

### 1.2 新需求带来的三个缺口

**缺口 A：Image / Video / Audio 共享同一个 ComfyUI 进程。**

`8188` 上跑 Qwen-Image（≈19 GB 权重，靠 offload）、MiniMax H3（≈13 GB）、IndexTTS-2.5（≈7.5 GB）。
16 GB 卡上**三者任意两个都不能同时驻留**。但它们是同一个进程，无法用「卸载进程」来互斥。

**缺口 B：gateway 的请求地址此前只有一个全局值。**

gateway `config.yaml` 的 `comfyui.base_url = http://127.0.0.1:18088`，
图片、视频、音频三类请求**默认全部**打到 18088。若 18088 固定为 `image` 类别，则 TTS 请求会被错误归类。

> **已解决（gateway v1.0.3）**：gateway 新增 `/v1/routes` 与 `routes.yaml`，
> 支持**按模板覆盖请求地址**。把 `index-tts` 指向 `:18082`、视频模板指向 `:18081` 即可，
> 不再依赖嗅探。未配置路由的模板仍回退 18088（兼容旧行为）。
> 详见 comfyui-gateway `docs/API_CONTRACT.md` §15。

**缺口 C：切换代价差异巨大，必须区别对待。**

| 切换类型 | 动作 | 实测代价 |
|---|---|---|
| 跨后端（LLM ↔ 任意 ComfyUI 类） | 卸载对方进程 + 等显存 + 目标自加载 | **20–90 s** |
| 同后端换类（Image ↔ Video ↔ Audio） | 只调 `POST /api/free`，目标工作流自加载 | **5–15 s** |

把两者当成同一件事处理，会让高频的 image↔audio 交替把机器拖死。

---

## 2. 目标与非目标

### 目标

1. 四个类别在逻辑上互斥，任意时刻只有一个 `owner_category`。
2. 每个类别有独立端口、独立队列、独立并发上限、独立显存需求。
3. 切换时自动调用正确的卸载动作（跨后端 vs 同后端）。
4. gateway **无需改代码**即可正确归类（v1.0.3 起支持按模板路由；未配路由时由 18088 嗅探兜底）。
5. 保留现有 API / 控制台 / 统计 / Prometheus 的语义，只做扩展不做破坏。

### 非目标

- 不做多卡 / MIG 分组（维持单卡单锁）。
- 不做请求内容改写（纯透明代理）。
- 不负责启动/重启后端进程（维持现状）。
- 不做跨机器的分布式调度。

---

## 3. 概念模型：Category 与 Backend

**这是整个设计的核心抽象**，必须先把两层分开：

| 层 | 含义 | 取值 | 决定什么 |
|---|---|---|---|
| **Category（类别）** | 业务语义 + 端口 + 队列 | `llm` / `image` / `video` / `audio` / `music` / `tela` | 排队、并发、统计、显存需求 |
| **Backend（后端）** | 一个可卸载的 HTTP 服务（实现：`arbiter/service.py` 的 `Service`） | `strata` / `comfy` / `musicgen` / `tela`（只是四份配置） | 服务协议字段：健康检查、卸载、判忙、base URL（§19） |

映射关系（`categories.<name>.backend`）：

```
llm    → strata
image  → comfy
video  → comfy
audio  → comfy
music  → musicgen
tela   → tela        # 端口 18084，后端 127.0.0.1:8765（见 §17）
```

由此得到两条互斥规则：

1. **跨后端互斥**：`owner_backend != target_backend` → 完整切换（卸载对方进程）。
2. **同后端换类**：`owner_backend == target_backend` 但 `owner_category != target_category`
   → **只释放显存**（`/api/free`），不碰进程。

> 不变式：`owner_backend == categories[owner_category].backend`，两者必须始终一致。

---

## 4. 拓扑与端口

```
┌──────────────────────────── GPU Arbiter ────────────────────────────┐
│                                                                      │
│  :18080 ─┐                                                           │
│  :18088 ─┤                                                           │
│  :18081 ─┼─► [分类队列] ─► [独占状态机] ─► [透明代理] ─┬─► :8081 Strata │
│  :18082 ─┘        │            │                      └─► :8188 ComfyUI│
│                   │            └─► [显存探针]                          │
│  :18099 ─► [控制台 / API / SSE / Prometheus]                          │
└──────────────────────────────────────────────────────────────────────┘
```

| 端口 | 类别 | 后端 | 用途 |
|---|---|---|---|
| `0.0.0.0:18080` | `llm` | strata:8081 | OpenAI SDK / Claude Code / Strata 客户端 |
| `0.0.0.0:18088` | `image`（**兼容入口，带嗅探**） | comfy:8188 | gateway 现有 base_url；ComfyUI WebUI |
| `0.0.0.0:18081` | `video` | comfy:8188 | 视频生成客户端 |
| `0.0.0.0:18082` | `audio` | comfy:8188 | TTS 客户端 |
| `0.0.0.0:18083` | `music` | musicgen:18090 | 音乐生成客户端 |
| `0.0.0.0:18084` | `tela` | tela:8765 | Tela 视频客户端（MiniMax H3 ref2va） |
| `0.0.0.0:18099` | — | — | 控制台 + 管理 API |

**关于 18088 的双重身份**：它既是「image 的显式入口」，也是「gateway 的唯一出口」。
所以它必须做**内容嗅探**（见 §8），否则 gateway 的 audio 请求会被当成 image。

---

## 5. 互斥矩阵与切换动作

| 当前 \ 目标 | llm | image | video | audio |
|---|---|---|---|---|
| **llm** | — | 卸载 strata → 等显存 → 探活 comfy | 同 image | 同 image |
| **image** | 等 comfy 队列空 → `/api/free` → 等显存 → 探活 strata | — | `/api/free` → 等显存 | `/api/free` → 等显存 |
| **video** | 同 image | `/api/free` → 等显存 | — | `/api/free` → 等显存 |
| **audio** | 同 image | `/api/free` → 等显存 | `/api/free` → 等显存 | — |

「`/api/free` → 等显存」的完整序列（同后端换类）：

```
1. 等 owner_category 的 in-flight 归零（drain_timeout_s）
2. 等 ComfyUI 队列空（/api/queue 的 running + pending 都为 0）
3. POST /api/free {"unload_models": true, "free_memory": true}
4. 轮询显存直到 free >= categories[target].need_free_mib（vram_timeout_s）
5. GET /system_stats 探活
6. owner_category = target
```

注意第 2 步不能省：ComfyUI 的 `/prompt` 立即返回、任务在后台跑，
只看 HTTP in-flight 会打断正在采样的图（现有 v0.2 已踩过这个坑）。

---

## 6. 状态机

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Acquiring: 请求到达（category=X）
    Acquiring --> Serving: owner_category == X
    Acquiring --> Draining: 需要切换
    Draining --> Releasing: 在途请求归零 + ComfyUI 队列空
    Releasing --> WaitingVRAM: /unload 或 /api/free
    WaitingVRAM --> Probing: free >= need_free_mib(X)
    Probing --> Serving: 健康检查通过
    Serving --> Serving: 同类请求（直接放行）
    Serving --> Draining: 异类请求（跨后端或同后端换类）
    Serving --> Idle: 空闲超过 idle_unload_s[X]
```

新增/变更的点：

- `Serving` 自环：同类请求不触发切换，直接放行（v0.2 已如此）。
- `Draining` 的前置条件增加「ComfyUI 队列空」。
- `Releasing` 的动作按 `owner_backend` 分流（进程卸载 vs 仅 free）。
- 状态记录从 `owner: str` 改为 `owner_category: str | None` + `owner_backend: str | None`。

---

## 7. 队列与调度策略

### 7.1 每类独立队列 + 并发上限

```python
# 每个类别一份
class CategoryQueue:
    name: str
    backend: str
    max_inflight: int          # 该类允许的并发（默认 llm=4, image=2, video=1, audio=2）
    need_free_mib: int
    priority: int              # 数值大 = 优先（默认 llm=100, image=80, video=60, audio=40）
    waiting: asyncio.Queue     # 等待被调度的请求 future
    inflight: int              # 已放行、尚未结束的请求数
```

请求路径：

```python
async def acquire(category: str) -> Ticket:
    q = self.queues[category]
    if self.owner_category == category and q.inflight < q.max_inflight:
        q.inflight += 1
        return Ticket(category)              # 快路径：同类且未超并发
    fut = asyncio.get_running_loop().create_future()
    await q.waiting.put(fut)                 # 慢路径：进队等调度
    return await asyncio.wait_for(fut, timeout=self.cfg["switch"]["queue_timeout_s"])
```

### 7.2 调度协程（单写者）

只有一个协程决定「下一个谁上 GPU」，避免并发切换：

```python
async def scheduler_loop(self):
    while True:
        await asyncio.sleep(0.2)
        if self.owner_category is not None and self.owner_has_capacity():
            continue                          # 当前类还有空位，不抢
        cand = self.pick_candidate()          # 见 7.3
        if cand is None:
            continue
        try:
            await self.switch_to(cand)        # 加锁 + 执行 §5 的序列
            self.drain_waiting(cand)          # 把该类队列头部最多 max_inflight 个放行
        except SwitchError as exc:
            self.fail_waiting(cand, exc)      # 该类等待者全部 503 + Retry-After
```

### 7.3 候选选择：优先级 + 攒批 + 防饿死

`pick_candidate()` 的判定顺序：

1. **冷却期内不切**：距上次切换 < `cooldown_s`（默认 30s）且候选不是更高优先级 → 跳过。
2. **攒批阈值**：某类队列长度 ≥ `batch_min`（默认 3）→ 直接选它（切换代价被整批摊薄）。
3. **等待超时**：某类队头等待 ≥ `batch_window_s`（默认 5s）→ 选它（避免长尾饿死）。
4. **优先级**：以上都不满足时，选 `priority` 最高的非空队列。
5. **防饿死兜底**：任何队列等待超过 `starvation_s`（默认 120s）→ 强制选中。

> 攒批的收益：跨后端切换开销 ≈ 60–90s。若一次只服务 1 个请求，摊销 100%；
> 若一次服务 10 个，摊销 10%。这就是「不怕等」场景下最该做的优化。

### 7.4 同后端换类的额外保护

`image ↔ video ↔ audio` 只花 5–15s，但仍会重载模型。加两条：

- `same_backend_grace_s`（默认 3s）：切换后 3s 内的同类新请求直接并入当前批次，不再触发 free。
- **短任务合并**：若目标类队列里所有请求都是「小任务」（由客户端声明或按类别固定），
  可配置 `merge_window_s` 把相邻请求合并成一次切换。

### 7.5 队列超时与背压

- 每类队列有 `max_queue`（默认 64）。超出 → 立即 `429 too_many_requests`，
  避免无限堆积把内存吃光。
- 队头等待超 `queue_timeout_s` → `503 + Retry-After`（沿用现有语义）。

---

## 8. 18088 兼容入口：内容嗅探

### 8.1 问题

**未配置路由时**（旧版 gateway 或漏配的模板），所有请求都打 18088，
必须由 18088 自动分辨这是 image / video / audio。

> 已配路由的模板走 18081 / 18082 显式端口，**不经过嗅探**（端口即类别）。
> 本节保留嗅探实现，作为兼容层。

### 8.2 方案：`POST /prompt` 的 `class_type` 扫描

只对 `POST /prompt` 生效（其余路径沿用端口默认类别）：

```python
DETECT_RULES = {
    "audio": ["IndexTTSEngineNode", "UnifiedTTSTextNode", "CosyVoiceEngineNode",
              "Qwen3TTSEngineNode", "F5TTSEngineNode", "SaveAudio"],
    "video": ["MiniMaxH3", "LTXVScheduler", "WanVideo", "SVD", "SaveVideo"],
}
DEFAULT_CATEGORY = "image"
```

实现要点：

1. `_proxy` 里已经 `await request.body()`（现有代码就完整读了 body），复用这份 bytes。
2. 仅当 `request.method == "POST"` 且归一化路径为 `prompt`（含 `/api/prompt`）且 `content-type` 含 `json` 时解析。
3. 遍历 `workflow.values()` 的 `class_type`，命中规则表即判定；都未命中 → `DEFAULT_CATEGORY`。
4. 解析失败 → 回退端口默认类别，**绝不因为嗅探失败而拒绝请求**。
5. 开销：一次 `json.loads`（workflow JSON 通常 < 100 KB），可忽略。

### 8.3 prompt_id 粘性（后续轮询沿用类别）

gateway 的调用链是 `/prompt` → 轮询 `/history/{id}` → `/view?filename=`。
若 `/history/{id}` 被当成 `image` 而当时 owner 是 `audio`，会触发无谓切换。

处理：`/prompt` 返回时从响应体取 `prompt_id`，写入 `prompt_category[prompt_id] = category`（TTL 600s，LRU 512 条）。
`/history/{id}` 与 `/view` 请求进来时优先查这张表。

### 8.4 显式端口优先

`18081` / `18082` 是显式入口，**不做嗅探**：端口即类别，零歧义。
只有 `18088` 走嗅探逻辑（可配置 `detect.enabled: false` 关闭）。

---

## 9. 配置 Schema

### 9.1 新增段

> 注：§20（服务管理）起 `DEFAULTS` 的 `backends` / `categories` / `listen.categories` 已置空（`config.json` 出厂 0 服务）；
> 下面这份 6 类别 schema 仅作字段参考。

```jsonc
{
  "listen": {
    "host": "0.0.0.0",
    "admin_host": "0.0.0.0",
    "admin": 18099,
    // 旧字段 comfy/strata 保留为别名，启动时若 categories 缺省则据此推导
    "categories": { "llm": 18080, "image": 18088, "video": 18081, "audio": 18082 }
  },

  "categories": {
    "llm": {
      "backend": "strata", "label": "LLM", "priority": 100,
      "need_free_mib": 12000, "max_inflight": 4, "max_queue": 64
    },
    "image": {
      "backend": "comfy", "label": "图像生成", "priority": 80,
      "need_free_mib": 12000, "max_inflight": 2, "max_queue": 64
    },
    "video": {
      "backend": "comfy", "label": "视频生成", "priority": 60,
      "need_free_mib": 12000, "max_inflight": 1, "max_queue": 16
    },
    "audio": {
      "backend": "comfy", "label": "语音合成", "priority": 40,
      "need_free_mib": 8000, "max_inflight": 2, "max_queue": 64
    }
  },

  "detect": {
    "enabled": true,
    "default_category": "image",
    "rules": {
      "audio": ["IndexTTSEngineNode", "UnifiedTTSTextNode", "SaveAudio"],
      "video": ["MiniMaxH3", "LTXVScheduler", "SaveVideo"]
    },
    "sticky_ttl_s": 600
  },

  "switch": {
    "queue_timeout_s": 900,
    "drain_timeout_s": 300,
    "vram_timeout_s": 90,
    "probe_timeout_s": 120,
    "poll_s": 0.5,
    // 新增
    "batch_min": 3,
    "batch_window_s": 5,
    "cooldown_s": 30,
    "starvation_s": 120,
    "same_backend_grace_s": 3
  }
}
```

### 9.2 向后兼容

- 配置里没有 `categories` 时，自动从旧结构推导：
  ```
  llm   = { backend: "strata", need_free_mib: backends.strata.need_free_mib }
  image = { backend: "comfy",  need_free_mib: backends.comfy.need_free_mib }
  video / audio 不启用（端口不监听）
  ```
- `listen.comfy` / `listen.strata` 作为 `listen.categories.image` / `.llm` 的别名读取。
- 旧 `idle_unload_s.{comfy,strata}` 保留，新增 `idle_unload_s.{category}` 优先。

### 9.3 `need_free_mib` 标定（每个类别单独标）

| 类别 | 标定方法 | 参考值 |
|---|---|---|
| llm | 跑 Strata 最长上下文后 `nvidia-smi` 看 used | 12000 |
| image | 跑一次 Qwen-Image 出图后看 used | 12000 |
| video | 跑一次 MiniMax H3 后看 used | 12000 |
| audio | 跑一次 IndexTTS 合成后看 used（实测 7.5 GB） | 8000 |

取「总显存 − 该类峰值 + 800~1500 MiB 余量」。语义仍是「确认对方真的让干净了」，不是给后端预留。

---

## 10. API 变更

### 10.1 扩展（不破坏）

| 接口 | 变更 |
|---|---|
| `GET /api/status` | 新增 `categories`（每类的 inflight / queue_len / owner / need_free_mib / priority）与 `detect`（最近嗅探结果） |
| `POST /api/switch?target=` | `target` 接受 `llm\|image\|video\|audio\|none`；旧值 `comfy\|strata` 映射到 `image\|llm` |
| `GET /api/queues` | **新增**：各类队列快照（长度、队头等待时长、已放行数） |
| `POST /api/queues/clear?category=` | **新增**：清空某类队列（拒绝全部等待者，返回 503） |
| `GET /api/events` | 新增事件：`queue_enqueue` / `queue_dequeue` / `batch_start` / `batch_done` / `detect` |

### 10.2 Prometheus 新增指标

```
arbiter_owner_category{category}                 # 1 = 当前 owner
arbiter_category_inflight{category}
arbiter_category_queue_len{category}
arbiter_category_queue_wait_seconds{category}    # 队头等待时长
arbiter_category_requests_total{category,outcome}
arbiter_detect_total{category,source}            # source = port | sniff | sticky
arbiter_batch_size{category}                     # 每次切换服务了多少请求
```

### 10.3 错误语义（沿用）

- 排队超时 / 切换失败 → `503 + Retry-After`
- 队列满 → `429`
- 嗅探失败 → **不影响请求**，回退默认类别

---

## 11. 控制台变更

| 区域 | 变更 |
|---|---|
| 顶部 KPI | 「当前占用者」显示 **类别 + 后端**（如 `audio (comfy)`）；新增「队列总长」 |
| 类别卡片（替代后端卡片） | 按配置渲染（v0.3 时 4 张，曾为 6 张含 `music` / `tela`；§20 起由「服务管理」动态增删，可为 0 张）：健康灯、端口、in-flight、队列深度、队头等待、need_free_mib、优先级 |
| 后端卡片（保留） | 折叠到「后端进程」区，仍显示 base / 健康 / 卸载方式 |
| 显存曲线 | 叠加 4 条 `need_free_mib` 虚线（不同颜色） |
| 切换历史 | 方向改为 `llm -> audio` 这类**类别**方向，并标注「同后端」/「跨后端」 |
| 新增：队列面板 | 每类一行：等待数、最长等待、最近 10 次批大小 |
| 新增：嗅探日志 | 最近 20 条 `prompt_id -> category` 判定及依据（port/sniff/sticky） |

---

## 12. 实现改动清单

| 文件 | 改动 |
|---|---|
| `arbiter/config.py` | 新增 `categories` / `detect` / `switch.batch_*` 的 DEFAULTS、校验（端口唯一、backend 引用存在、priority 合法）；`EDITABLE` 白名单扩展 |
| `arbiter/core.py` | `Arbiter.owner` → `owner_category` + `owner_backend`；`ensure()` 改为 `acquire(category)`；新增 `CategoryQueue`、`scheduler_loop()`、`pick_candidate()`、`switch_same_backend()`；`_switch_locked()` 按 backend 分流 |
| `arbiter/detect.py` | **新增**：`classify(body: bytes) -> str`、`PromptSticky`（TTL + LRU） |
| `arbiter/api.py` | `create_proxy_app(deps, category)`；`_proxy` 增加嗅探与粘性查询；新增 `/api/queues` 系列 |
| `arbiter/__main__.py` | 按 `listen.categories` 起 4 个代理口（不再遍历 backends） |
| `arbiter/stats.py` | 统计维度从 backend 改为 category（保留 backend 汇总） |
| `arbiter/netinfo.py` | `build_endpoints` 输出 4 个类别 URL |
| `static/app.js` / `index.html` | 类别卡片、队列面板、嗅探日志 |
| `tests/test_core.py` | 新增：类别切换矩阵、攒批选择、嗅探规则、粘性 TTL、队列超时 |
| `README.md` | 拓扑图与客户端接入表更新 |

### 12.1 实现落点（与设计稿的细微差异）

落地时按契约微调了以下几处；设计意图不变，只是接口形状与参数命名更贴近实际调用方。

**新增模块 `arbiter/detect.py`**（设计稿 §8 只给了函数名）

| 项 | 设计稿 | 实现 |
| --- | --- | --- |
| 入口 | `classify(body: bytes) -> str` | `classify(body, rules=None, default=DEFAULT_CATEGORY) -> tuple[str, str]`，返回 `(category, source)` |
| 节点提取 | 遍历 `workflow.values()` | `class_types(workflow, max_depth=4)`：兼容 API-format、顶层 list、`{"prompt": {...}}` 包装，递归深度受限 |
| 匹配方式 | 节点名列表命中 | 大小写不敏感的**前缀**匹配（`WanVideoSampler` 命中 `WanVideo`，`NotSVD` 不会命中 `SVD`） |
| 默认规则 | `DETECT_RULES` 常量 | `DEFAULT_RULES` + `STICKY_TTL_S=600` / `STICKY_MAX_ITEMS=512`；`rules=None` 用内置表，显式空 dict = 不嗅探 |
| `source` 取值 | `sniff` / `default` | 模块内只有 `sniff` / `default`；`port` / `sticky` 由 `api._resolve()` 在判定链上赋值（粘性 > 嗅探 > 端口） |
| 粘性表 | `purge()` | `clear()`；`recent(limit=20)` 返回新→旧，`clock` / `wall` 可注入（TTL 用单调钟，日志用墙钟） |

**配置**

- `categories.<c>.sniff`：逐端口嗅探开关（只有 `image` 默认 `true`）。`detect.enabled` 是全局开关，
  **两者同时为真**才嗅探；`18081` / `18082` 永远是端口即类别。
- `detect.sticky_max`（512）：§9.1 只列了 `sticky_ttl_s`，实现补了容量键（LRU 上限）。
- `listen.categories` 端口唯一性只校验 `admin` + **enabled** 类别；禁用类别的端口只占位，
  等真正启用时才会在下次加载/热改被拦下。
- `switch.same_backend_grace_s` 已进 DEFAULTS、校验与热更新白名单，但**调度器尚未消费**；
  §7.4 的 `merge_window_s`（短任务合并）**未实现**，同后端换类的合并实际由
  `batch_min` / `batch_window_s` / `cooldown_s` 控制。

**调度**

- `pick_candidate()` 的五步与 §7.3 一致，但**防饿死放在优先级之前**（冷却 → 攒批 → 等待窗口 →
  防饿死 → 优先级）：否则高优先级队列持续有请求时，`starvation_s` 永远轮不到低优先级类别。
- drain 粒度是**后端**（`backend_inflight(backend)`）而非单个类别：同后端下 `image` 与 `audio`
  共用一个进程，卸载前必须两边都空。
- `Arbiter.owner` 保留为 `owner_category` 的只读别名（托盘与旧前端读它），新增 `owner_backend`。

**API / 指标**

- `Deps` 新增 `sticky: PromptSticky`：代理口（`/prompt` 写入）与控制台（嗅探日志读取）共用
  同一份实例，由 `__main__.serve()` 构造后传给两个 app。
- `POST /api/switch?target=` 用 `LEGACY_TARGETS = {"comfy": "image", "strata": "llm"}` 做旧值映射；
  `none` 走 `unload_all()`。
- `GET /api/endpoints` 改为 `{admin, <category>...}`（只含 enabled 类别）+ `categories` 结构（label / backend /
  port / sniff / urls），`primary_admin_url` 不变。
- **新增 `GET /__arbiter/endpoints`（每个代理口）**：与上面同内容，但**不受控制台鉴权约束**，
  应用连任意代理口就能发现全部类别地址（§10 未要求，需求方提出「地址要便于应用查询」）。
  该路由必须注册在兵底代理路由之前，否则会被 `_proxy` 当普通请求转给后端。
- **`/health` 的 `loaded` 被真正消费**（§3 未提）：`Service.probe()`（原 `Backend.probe()`）解析 body 里的 `loaded` /
  `model` 写进 `last_probe`；启动与每 10s 的 `_monitor_loop` 用 `_adopt_loaded_backend()` 对账：
  `owner_category` 为空但某后端自报 `loaded: true` → 认领该类（发 `owner_adopt` 事件）。
  反向不自动释放（手动切过去尚未发请求时会把占用者误丢）。这同时修了「`last_probe`
  只在启动时算一次、控制台健康灯永远是陈旧值」的问题。
- `GET /api/queues` 返回 `{total_waiting, categories:[...]}`，每项含 `head_wait_s` / `served_total` /
  `recent_batches`（§10.1 只说要「队列快照」）。
- Prometheus 额外多一个 `arbiter_switch_kind_total{kind,result}`（`kind` = cross / same；
  启动首次装载的 boot 在统计里按 cross 计，但 `history[].kind` 会保留 `boot`），§10.2 未列；
  `arbiter_inflight{backend}` 与 `arbiter_backend_requests_total` 随统计维度改成类别而移除，
  旧维度只保留 `arbiter_owner{backend}` 与进程内累计计数器。
- `stats.json` 升到 `version: 2`（按类别键），加载时丢弃旧格式的后端键，避免控制台出现幽灵行。

---

## 13. 迁移步骤

1. **先加配置，不改行为**：写入 `categories` 段但 `detect.enabled=false`，
   4 个端口只启 `llm`/`image`，`video`/`audio` 端口暂不监听（`enabled: false`）。
2. **灰度 audio**：启用 18082，把 TTS 客户端直接指向它，验证同后端换类。
3. **启用嗅探**：打开 `detect.enabled`，观察 `arbiter_detect_total{source}`，
   确认 gateway 的 audio 请求被正确识别（应显示 `source="sniff"`）。
4. **启用 video**：打开 18081。
5. **调参**：根据 `arbiter_batch_size` 与 `queue_wait_seconds` 调 `batch_min` / `cooldown_s`。

每步都可单独回滚（改配置 + 重启，`listen.*` 本来就不可热改）。

---

## 14. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| **同后端换类过于频繁** | ComfyUI 反复加载模型，出图/合成变慢 | `cooldown_s` + `batch_min` 攒批；控制台显示切换频率 |
| **嗅探误判** | 请求被归到错误队列，可能 OOM | 规则表可配置；未命中回退默认；`detect.enabled=false` 可整体关闭 |
| **audio 队头被 image 长队列饿死** | TTS 长时间不出结果 | `starvation_s` 强制调度；`priority` 可调 |
| **显存释放不完全** | 切过去仍 OOM | `need_free_mib` 按类标定；失败时 `503 + Retry-After` 而非静默重试 |
| **gateway 并发压满 18088** | image/audio 同时涌入 | 队列 `max_queue` + `429`；建议 gateway 侧串行提交 |
| **跨后端切换 60–90s** | 用户等待长 | 攒批摊薄；客户端异步化（gateway 已支持 `async:true`） |

---

## 15. 验收标准

| # | 场景 | 期望 |
|---|---|---|
| 1 | 连续 3 个 image 请求 | 只切换 1 次（首请求），后 2 个直接放行 |
| 2 | image 请求后紧跟 audio 请求 | 触发同后端 free，耗时 5–15s，`owner_category=audio` |
| 3 | audio 请求后紧跟 llm 请求 | 触发跨后端切换，`strata` 被卸载，耗时 ≤ 90s |
| 4 | gateway 发 TTS（走 18088） | 被嗅探为 `audio`，统计 `source=sniff` |
| 5 | audio 队列积压 10 个 | 切换 1 次，`batch_size=10`，平均等待 < 切换耗时 |
| 6 | audio 队列 1 个、image 队列 20 个 | `batch_window_s` 到期后 audio 仍被调度（不饿死） |
| 7 | 队列超过 `max_queue` | 返回 `429`，不堆积 |
| 8 | 后端进程没起 | `502`，不影响其他类别排队 |
| 9 | 配置缺 `categories` | 自动推导为 llm+image，旧客户端无感 |
| 10 | 嗅探遇到非 JSON body | 回退默认类别，请求正常转发 |

---

## 16. 分期落地

| 阶段 | 内容 | 预估 |
|---|---|---|
| **P1** | 配置层（categories/detect）+ 4 端口 + owner 双字段 + 同后端 free 切换 | 1–1.5 天 |
| **P2** | 内容嗅探 + prompt_id 粘性 + `/api/queues` | 0.5–1 天 |
| **P3** | 分类队列 + 调度协程 + 攒批/优先级/防饿死 | 1.5–2 天 |
| **P4** | 控制台（类别卡片/队列面板/嗅探日志）+ Prometheus | 1 天 |
| **P5** | 压测与调参（用真实 gateway + 三类请求混合） | 0.5 天 |

**P1 完成即可上线**：即使没有分类队列，4 端口 + 同后端 free 已经解决了「TTS 和出图互踩」的核心问题。
P3 的排队策略是性能优化，可以后面补。

---

## 附录 A：与 gateway 的契约

**首选方式（gateway ≥ v1.0.3）：按模板配路由，不启用嗅探。**

| gateway 配置 | 指向 |
|---|---|
| `comfyui.base_url`（默认） | `http://127.0.0.1:18088`（image） |
| `routes.yaml` → `index-tts` | `http://127.0.0.1:18082`（audio） |
| `routes.yaml` → 视频模板 | `http://127.0.0.1:18081`（video） |

配置方式：`PUT /v1/routes/{template_id}` 或 gateway UI 的「工作流与路由」页。
路由在执行时解析，改完**无需重启 gateway**。

**兼容方式（旧版 gateway / 未配置路由的模板）：** 请求全打 18088，依赖 Arbiter 的内容嗅探。

| gateway 行为 | Arbiter 依赖点 |
|---|---|
| `comfyui.base_url = http://127.0.0.1:18088` | 18088 是兼容入口且带嗅探 |
| 提交 `POST /prompt`，body 是 API-format workflow | 嗅探读 `class_type` |
| 轮询 `GET /history/{prompt_id}` | 粘性表按 prompt_id 命中 |
| 取文件 `GET /view?filename=&subfolder=&type=` | 粘性表命中（可选） |
| 音频模板用 `IndexTTSEngineNode` + `SaveAudio` | 嗅探规则必须包含这两个节点名 |

> 两条路可共存：已配路由的模板走显式端口（`source=port`），未配的仍由 18088 嗅探兜底。
> 全部模板都配好路由后，`detect.enabled` 可关闭，嗅探逻辑退化为可选兼容层。

## 附录 B：与 TTS 集成的显存实测数据

| 项目 | 实测值 |
|---|---|
| IndexTTS-2.5 加载后显存占用 | ≈ 7.5 GB（16376 总 − 8836 空闲） |
| 首次合成（含模型加载） | 8.5 s |
| 热态合成（5–6s 音频） | 5.7 s |
| RTF | 0.80–1.02 |
| ComfyUI `/api/free` 后显存回收 | 8836 → 14969 MiB（≈ 6.1 GB） |

由此 `categories.audio.need_free_mib` 建议取 **8000**（而不是 image 的 12000），
否则每次切到 audio 都要多等几秒空转。

---

## 17. 增量：`tela` 后端与 `tela` 类别（本次集成）

v0.3 之后又添了两个类别（`music`，v1.1.2；`tela`，本次），拓扑从四口变成六口。
本节只记 `tela`：桌面上的独立视频生成服务 **sfumato tela v0.5.26**。

### 17.1 为什么单列后端

tela 跑 MiniMax H3 ref2va（常驻约 8.7 GiB、峰值约 13.96 GiB），与 ComfyUI 里的 `video` 类别是
**两个进程**：不能靠 `/api/free` 互斥，只能按「卸载进程」互斥 —— 所以它既是独立 backend，也是独立 category。

### 17.2 配置（已落地）

| 项 | 值 |
|---|---|
| `backends.tela.base` | `http://127.0.0.1:8765` |
| `backends.tela.health_path` | `/health` |
| `backends.tela.unload_path` | `/free` |
| `backends.tela.need_free_mib` | `12000` |
| `backends.tela.gpu` / `label` | `0` / `Tela` |
| `categories.tela` | `backend=tela`、`label="Tela 视频"`、`priority=55`、`need_free_mib=12000`、`max_inflight=1`、`max_queue=16`、`sniff=false`、`enabled=true` |
| `listen.categories.tela` | `18084` |
| `idle_unload_s.tela` | `0`（关闭） |

端口表追加一行：`0.0.0.0:18084` → 类别 `tela` → 后端 `tela:8765`。

### 17.3 三条判定（与既有后端的差异）

1. **drain 判据**：`GET /health` 的 `jobs_in_progress == 0` **且** `jobs_queued == 0` 才算空；
   轮询间隔沿用 `switch.poll_s`（0.5 s），上限 `switch.drain_timeout_s`。
   这是 tela 版的「ComfyUI 队列空」——`POST /v1/videos` 立即返回、任务在后台跑，
   只看 HTTP 在途数会打断正在渲染的任务。
2. **loaded 判据**：tela 的 `/health` 用 `vram_loaded` 表示是否常驻显存；`Service.probe()` 优先读
   `loaded`，body 缺 `loaded` 时回退读 `vram_loaded`（其它后端行为不变）。
   对账/认领（`owner_adopt`）逻辑与其它后端一致。
3. **卸载动作**：`POST /free`（body `{}`）—— 既不是 `/api/free`，也不是 `/unload?wait=1`。

> 实测补充（`docs/tela-api-facts.md`）：`/free` 会把权重真卸载（`vram_loaded` `true→false`，
> 空闲显存 2033 → 15055 MiB），下次渲染要等 ~28 s 冷启动。所以 `probe_timeout_s` 默认 120 s
> 对 tela 够用；`ready` 不能当 `loaded` 用（卸载后它仍为 `true`）。

### 17.4 生成请求白名单

`arbiter/api.py` 的 `GENERATE_PATHS` 增加 `tela` 一行：`POST /v1/videos`、`POST /v1/images/generations`
（路径已归一化）。`GET /v1/videos`、`GET /health` 这类读请求仍不排队、不占 in-flight、不计数。

### 17.5 客户端接入

| 客户端 | 原来 | 改成 | 类别 |
|---|---|---|---|
| Tela 视频客户端 | `http://127.0.0.1:8765` | `http://127.0.0.1:18084` | `tela`（端口即类别，不嗅探） |

tela 是独立进程，与 `llm` / `image` / `video` / `audio` / `music` 中任何一类切换都是**跨后端**（`kind=cross`）：
先 drain 到 `jobs_in_progress == 0` 且 `jobs_queued == 0`，再 `POST /free`，再等显存回收（`need_free_mib=12000`）。
反向（从 tela 切走）同理。

## 18. 增量：`auto_unload` 自动卸载显存配置化

把「切换时自动卸载」「空闲自动卸载」这些写死在 `arbiter/core.py` 里的行为收成一个顶级配置节
`auto_unload`，并把卸载动作从 `core.py` 搬到新模块 `arbiter/unload.py`。

### 18.1 配置 schema（`config.json` 顶级键）

```json
"auto_unload": {
  "enabled": true,
  "switch_cross": true,
  "switch_same": true,
  "idle": true,
  "categories": {}
}
```

| 键 | 类型 | 含义 |
|---|---|---|
| `enabled` | bool | 总闸；`false` ⇒ 所有自动卸载场景视为关闭 |
| `switch_cross` | bool | 跨后端切换时是否自动卸载其他后端进程（`_release_backend`） |
| `switch_same` | bool | 同后端换类时是否自动 `free()` 释放显存 |
| `idle` | bool | 空闲自动卸载（配合 `idle_unload_s`）是否生效；`idle_unload_s=0` 仍关闭 |
| `categories` | dict | 每类别覆盖 `{"<类别名>": {"switch_cross": bool, "switch_same": bool, "idle": bool}}`；只写要覆盖的场景，缺省继承全局；键必须是 `data["categories"]` 里已有的类别名 |

### 18.2 判定：`scene_enabled`（唯一实现，`arbiter/config.py`）

```python
SCENES = ("switch_cross", "switch_same", "idle")

def scene_enabled(cfg_data: dict, scene: str, category: str | None = None) -> bool:
    # auto_unload 缺失或不是 dict → True（向后兼容旧配置）
    # auto_unload.enabled 为 False → False
    # category 非空且 auto_unload.categories[category] 显式写了 scene → 用它
    # 否则 auto_unload.get(scene, True)
```

优先级：**`enabled` 总闸 > 类别覆盖 > 全局场景开关**（`enabled` 是否决项，类别覆盖翻不了总闸）。
门面方法：`Config.auto_unload_enabled(self, scene: str, category: str | None = None) -> bool`，
返回 `scene_enabled(self.data, scene, category)`。

### 18.3 接线（`arbiter/core.py`）

- `_switch_locked` 跨后端分支：`cfg.auto_unload_enabled("switch_cross", target)` 为假 → 跳过「卸载其他后端」
  循环（`log.info`），但仍然 `_set_owner(None)` + `await self._wait_vram(target)`（显存不够等超时 503，这是预期）。
- 同后端分支：`cfg.auto_unload_enabled("switch_same", target)` 为假 → 跳过 `free()`（`log.info`），
  仍然 `await self._wait_vram(target)`。
- `_idle_once`：owner 判空之后 `if not self.cfg.auto_unload_enabled("idle", owner): return`。
- 跳过卸载时不得把 `released` 置 True（`released` 影响失败时 `keep_src` 判定）。
- **`unload_all()`（手动 `POST /api/unload`）不受 `auto_unload` 影响，永远执行。**

### 18.4 模块化：`arbiter/unload.py`（第二轮已并入 `arbiter/service.py`，见 §19）

> 第二轮把「后端」抽象成通用服务协议：`arbiter/unload.py` 已删除，行为并入 `arbiter/service.py` 的 `Service`
> （`core.Backend` 保留为 `Service` 的兼容别名）。本节保留第一轮的记录，现状见 §19。

卸载动作从 `arbiter/core.py` 的 `Backend` 搬到模块级 async 函数（第一个参数是 backend 对象，
鸭子类型用 `.name` / `.label` / `.base` / `.conf` / `.client`）：

```python
async def release(backend, drain_timeout: float) -> None      # 进程级卸载
async def free(backend, drain_timeout: float) -> None         # 只释放显存
async def comfy_idle(backend, drain_timeout: float) -> None
async def strata_unload(backend, drain_timeout: float) -> None
async def tela_drain(backend, drain_timeout: float) -> None
async def tela_unload(backend, drain_timeout: float) -> None
```

- `unload.py` 不 import `arbiter.core`，也不 import `config`（判定由调用方做）；
- `Backend.release` / `Backend.free` 保留为薄委托（外部调用点与现有测试不变）；
- 行为与搬移前逐行等价。

### 18.5 校验与热更新

- `auto_unload` 必须是 dict；`enabled` / `switch_cross` / `switch_same` / `idle` 必须严格是 `bool`
  （`isinstance(v, bool)`，0/1 与字符串都拒）；`categories` 必须是 dict，键必须是 `data["categories"]`
  里已有的类别名，值必须是 dict、键必须在 `SCENES` 内、值必须是 bool。
- 热更新白名单：`auto_unload.enabled` / `auto_unload.switch_cross` / `auto_unload.switch_same` / `auto_unload.idle`，
  以及 `auto_unload.categories.<类别>.<scene>`（按 `data["categories"]` 补齐）。
- `/api/status` 的 `config` 摘要带 `auto_unload`；控制台「参数」区有 4 个全局开关 + 每类别覆盖。

### 18.6 不在范围

`before_load`（加载前腾显存）是 Strata 侧的原生钩子（`strata-<model>.json` 的 `before_load` 命令，
调 `scripts/free_comfy.ps1`），由 Strata 自己调用；arbiter 代码里没有对应实现，**未纳入 `auto_unload`**。

## 19. 增量：服务协议（`Service`）—— 把「后端」抽象成通用服务

需求原话：「做成一项一项的，不是固定的 strata，comfyui 这种，抽象一个服务，只要这个服务能提供
/health, /unload 接口即可接入。」

第二轮把 `arbiter/unload.py` 与 `core.Backend` 的行为实现合并成 `arbiter/service.py` 的 `Service`：
**代码里不再有任何按后端名字（comfy / strata / tela / musicgen）的行为分支**，
`comfy` / `strata` / `tela` / `musicgen` 只是 `config.json` 里 `backends` 的四份配置。

### 19.1 服务协议（一个服务 = 一个 HTTP 端点）

- `GET {base}{health_path}` → 探活。HTTP < 500 视为 ok；JSON body 里 `loaded`（优先）/ `vram_loaded`
  表示是否占显存，`model` 是模型名（可选）。
- `POST {base}{unload_path}` → 卸载显存（body = `unload_body`）。2xx 成功；**409 = 忙**（重试到 deadline）；
  **404/405 = 没有该端点**（视为已卸载）；其他 ≥400 只记告警不抛；请求异常只记告警不抛
  （卸载必须幂等且不致命）。
- 可选 `GET {base}{busy_path}` → 判忙。响应 JSON 里 `busy_fields` 列出的字段任一「非空 / 非 0 / True」即忙。

### 19.2 配置字段（`backends.<name>`）

| 字段 | 默认 | 含义 |
|---|---|---|
| `base` | 必填 | http(s) 地址 |
| `health_path` | `/health` | 探活路径 |
| `unload_path` | `/unload` | 卸载路径 |
| `unload_body` | `{}` | 卸载 POST 的 JSON body |
| `busy_path` | `""` = 用 `health_path` | 判忙路径 |
| `busy_fields` | `[]` | 判忙字段名列表；空 = 该服务不判忙 |
| `free_path` | `""` | 轻量释放路径（同后端换类）；空 = 退化为 `unload` |
| `free_body` | `{}` | 轻量释放 POST body |
| `label` / `ws` / `gpu` / `need_free_mib` | 已有 | 不变 |

四个现有后端的迁移值：

| 后端 | `health_path` | `unload_path` | `unload_body` | `busy_path` | `busy_fields` | `free_path` | `free_body` |
|---|---|---|---|---|---|---|---|
| `comfy` | `/system_stats` | `/api/free` | `{"unload_models": true, "free_memory": true}` | `/api/queue` | `["queue_running","queue_pending","running","pending"]` | `/api/free` | `{"unload_models": true, "free_memory": true}` |
| `strata` | `/health` | `/unload?wait=1` | `{}` | `""` | `[]` | `""` | `{}` |
| `tela` | `/health` | `/free` | `{}` | `""`（= `health_path`） | `["jobs_in_progress","jobs_queued"]` | `""` | `{}` |
| `musicgen` | `/health` | `/unload?wait=1` | `{}` | `""` | `[]` | `""` | `{}` |

### 19.3 `arbiter/service.py`

```python
class SwitchError(Exception):        # code / msg / retry（从 unload.py 搬来，语义不变）
class Service:
    def __init__(self, name: str, cfg, client)      # cfg 是 Config；client 是 httpx.AsyncClient
    @property conf -> dict; label -> str; base -> str
    async def probe(self, timeout: float = 5.0) -> dict
    async def busy(self, timeout: float = 5.0) -> bool | None
    async def has_pending(self) -> bool | None       # 兼容名 = busy()
    async def wait_healthy(self, timeout: float) -> None
    async def drain(self, drain_timeout: float) -> None
    async def unload(self, drain_timeout: float) -> None
    async def release(self, drain_timeout: float) -> None   # = drain + unload
    async def free(self, drain_timeout: float) -> None      # = drain + (free_path ? POST free_path(free_body) : unload)
    async def _comfy_idle(self, drain_timeout: float) -> None   # 兼容旧测试：薄委托 drain
    def describe(self, inflight: int, last_used: float) -> dict
```

行为细则（与迁移前等价）：

- `busy`：`busy_fields` 为空 → `None`；否则 GET `busy_path`（空则 `health_path`），解析 JSON dict，
  任一 `busy_field` 值「非空列表 / 非 0 数字 / True」→ `True`，否则 `False`；
  非 dict / 解析失败 / 请求异常 → `None`。
- `drain`：`busy_fields` 为空 → 立即 return。否则轮询 `busy()`：`ConnectError` / `ConnectTimeout` → return
  （后端没起，视为已让出）；其他异常 → `log.warning` + sleep 1 + continue（按忙，安全）；
  `busy()` 为 `True` → sleep 1 继续；为 `False` 或 `None` → return；
  到 deadline 仍忙 → `SwitchError(503, f"{label} 仍有任务，拒绝卸载以免打断生成", retry=20)`。
- `unload`：POST `unload_path`，json=`unload_body`，timeout 60；`<400` → 返回；
  `409` → deadline 内 sleep 1 重试，超时 `SwitchError(503, f"{label} 仍在生成，无法卸载", retry=15)`；
  `404/405` → log.info + 返回；其他 ≥400 → log.warning + 返回；请求异常 → log.warning + 返回。
- `release` = `drain` + `unload`；`free` = `drain` +（`free_path` 非空 → 同 unload 语义 POST 它；否则 `unload`）。

### 19.4 core.py 与兼容

- 删除 `class Backend`（行为已并入 `Service`）；`from .service import Service, SwitchError`；
  **保留 `Backend = Service` 兼容别名**（`tests/test_background_busy.py` 有 `from arbiter.core import Backend`）。
- `self.backends = {n: Service(n, cfg, client) for n in cfg.backends}`。
- `arbiter/unload.py` 已删除（职责并入 `service.py`）。
- `_switch_locked` / `_idle_once` / `unload_all` 的 `auto_unload` 判定逻辑不变；`_owner_busy` 仍调 `has_pending()`。
- `GENERATE_PATHS`（`arbiter/api.py`）仍按后端名登记「哪些路径算生成请求」——业务白名单，不是行为分支；
  未登记的后端按 `comfy` 规则回退。

## 20. 增量：服务管理（空态起步 + 添加服务向导 + 服务管理 API）

用户原话：「怎么还是这样的界面，我要一个可以管理的中台，刚开始什么节点都没有，可以通过添加服务来创建，
比如文生图、文生视频、llm、获取其他新的服务。」用户已选定：**清空成 0 个服务，从空中台开始**
（`config.json` 备份到 `config.json.bak`；添加向导用预置模板可一键重建）。

### 20.1 配置支持 0 服务

- `DEFAULTS` 的 `backends` / `categories` / `listen.categories` 改 `{}`；v0.2 旧配置推导改用独立常量
  `LEGACY_BACKENDS` / `LEGACY_CATEGORIES` / `LEGACY_LISTEN_PORTS`（保留原 6 个的值）。
- `_validate_categories` 允许 0 个类别；`_validate_listen` 0 类别时只校验 admin；`_validate_detect` 在
  `categories` 为空时 `default_category` 不报错。
- `config.json` 清空为 0 服务（`backends` / `categories` / `listen.categories` 均为 `{}`，其余段保留）；
  旧的 6 服务配置备份在 `config.json.bak`。
- 0 服务时：admin 口照常（18099），代理口 0 个，`/api/status` 的 `categories` 为空数组，调度 / 空闲 / 监控循环空转不报错；
  `__main__.py` 0 后端时 `gpu=0`（不再 `StopIteration`）。

### 20.2 服务模板（`GET /api/service-templates`，7 个）

| 模板 id | label | backend | category（priority / need_free_mib / max_inflight / max_queue / sniff） |
|---|---|---|---|
| `text2image` | 文生图 | `health_path=/system_stats`、`unload_path=/api/free`、`unload_body={"unload_models":true,"free_memory":true}`、`busy_path=/api/queue`、`busy_fields=["queue_running","queue_pending","running","pending"]`、`free_path=/api/free`、`free_body={"unload_models":true,"free_memory":true}` | 80 / 12000 / 2 / 64 / true |
| `text2video` | 文生视频 | 同 text2image | 60 / 12000 / 1 / 16 / false |
| `llm` | LLM | `health_path=/health`、`unload_path=/unload?wait=1`、`busy_fields=[]` | 100 / 12000 / 4 / 64 / false |
| `tts` | 语音合成 | 同 text2image | 40 / 8000 / 2 / 64 / false |
| `music` | 音乐生成 | `health_path=/health`、`unload_path=/unload?wait=1`、`busy_fields=[]` | 50 / 9000 / 1 / 16 / false |
| `tela` | Tela 视频 | `health_path=/health`、`unload_path=/free`、`busy_fields=["jobs_in_progress","jobs_queued"]` | 55 / 12000 / 1 / 16 / false |
| `generic` | 通用服务 | `health_path=/health`、`unload_path=/unload`、`busy_fields=[]` | 50 / 8000 / 1 / 16 / false |

`GET /api/service-templates` 返回 `{"templates":[...]}`，每个模板 `{id, label, hint, backend, category}`。

### 20.3 服务管理 API（`arbiter/services.py` + `arbiter/api.py`）

- `GET /api/services` → `{"services":[{name,label,port,base,health_path,unload_path,busy_fields,free_path,priority,need_free_mib,max_inflight,max_queue,sniff,enabled,owner,healthy,urls}]}`
- `POST /api/services` body `{name,label,template?,base,port?,priority?,need_free_mib?,max_inflight?,max_queue?,sniff?,health_path?,unload_path?,unload_body?,busy_path?,busy_fields?,free_path?,free_body?}`
  - `name` 必填 `^[a-z][a-z0-9_-]{1,31}$`、不与现有重名（409）、不是 `none`（400）；`base` 必填 `http(s)://`
  - 未给字段取 `template`，模板没有的用默认（`health_path=/health`、`unload_path=/unload`、`busy_fields=[]`、`unload_body={}`、`free_body={}`、`free_path=""`、`busy_path=""`）
  - `port` 未给 → `next_free_port(cfg)`：从 18080 起第一个不在 `listen.categories` 值里、也不等于 `listen.admin` 的端口（上限 18199）
  - 一次写入 `backends[name]` / `categories[name]` / `listen.categories[name]=port`，并热生效（起代理口 + 加 arbiter 队列/后端）
  - 200 → `{"ok":true,"service":{...}}`
- `PATCH /api/services/{name}` → 改 `label` / `priority` / `need_free_mib` / `max_inflight` / `max_queue` / `base` / 路径与协议字段（走 `cfg.patch` 热生效）；200 → `{"ok":true,"service":{...}}`；不存在 404
- `DELETE /api/services/{name}` → 若它是 owner 先 `unload_all()`（卸载 + `set_owner(None)`）；停代理口；从 cfg 与 arbiter 删除（并清掉 `auto_unload.categories.<name>` 覆盖、必要时改 `detect.default_category`）；200 `{"ok":true,"name":...}`；不存在 404
- 端点带现有 Guard 中间件；错误回 400 / 404 / 409 + `{"error": ...}`（显式 `port` 冲突 = 409；`label` 缺省 = 模板的 label，没给模板则用 `name`）
- SSE：`service_added` / `service_updated` / `service_removed`

### 20.4 运行期热增删

```python
class Runtime:                                  # arbiter/runtime.py
    def __init__(self, deps, cfg, host, admin_host, log_level)
    async def start(self); async def wait(self); async def stop(self)
    async def add_category(self, name); async def remove_category(self, name)

# arbiter/core.py Arbiter 新增
def add_category(self, name)      # 建 queue/backend/inflight/ws_conn/last_used
def remove_category(self, name)   # 删 queue/inflight/ws_conn/last_used；backend 无其他引用时一并删
```

- `Deps` 加字段 `runtime: Any = None`；`__main__.py` 的 serve() 改用 `Runtime`。
- `Runtime` 维护 name → (uvicorn.Server, asyncio.Task)：`add_category` 为新增类别起 proxy server（端口取 `cfg.port(name)`）；
  `remove_category` 设 `should_exit=True` 并 await 退出，然后从 `_proxy` 删掉。

### 20.5 前端（`static/services.js` 等）

- 空状态：`categories` 为空时类别区显示引导卡（「还没有服务」+ 大按钮「＋ 添加服务」）。
- 「＋ 添加服务」按钮常驻；向导：选模板 → 填 name / label / base（port 留空 = 自动）→ 高级项可折叠
  （priority / need_free_mib / max_inflight / max_queue / sniff / health_path / unload_path / busy_path / busy_fields / free_path）→ POST → 刷新。
- 类别卡片加「编辑」「删除」（PATCH / DELETE，删除二次确认）。
- 新代码拆到 `static/services.js`（app.js 已近 1200 行红线）。
