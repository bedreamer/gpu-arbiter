# tela 集成改动清单（新增 backend `tela` + category `tela`）

> 用途：把桌面的 tela 视频服务（`http://127.0.0.1:8765`，`GET /health` 报 `ok/status/ready/version/gpu/vram_free_mb/vram_total_mb/vram_loaded/jobs_in_progress/jobs_queued/idle_unload_seconds`）接进 gpu-arbiter 时，**逐条对照，防止漏改**。
> 本文只读扫描产出，未改任何代码。扫描基线：`arbiter/*.py`、`static/*`、`tests/*`、`scripts/*`、`config.json`、`README.md`、`docs/MULTI_CATEGORY_SCHEDULING.md`（`__version__ = 1.1.3`）。

## 0. 先说结论（三个关键判断）

1. **本仓已有先例：非默认类别/后端只写在 `config.json`，不进 `DEFAULTS`。**
   `arbiter/config.py` 的 `DEFAULTS` 只有 4 类别（llm/image/video/audio）+ 2 后端（comfy/strata）；`config.json` 额外有 `music` + `musicgen` → 运行时 5 类别 / 3 后端。
   → **方案 A（推荐，与 music 先例一致）**：只改 `config.json`，`DEFAULTS` 不动 → 现有 pytest 断言（都基于「空 config.json = DEFAULTS」）**全部保持绿色**。
   → **方案 B（同时改 DEFAULTS）**：必须同步改 `_derive_categories`（否则旧配置推导会多出启用的 tela），并改掉 6 处写死集合的测试断言（见 §1.6）。

2. **真正的硬编码只有 5 个位置**，漏掉任何一个都会「表面能跑、实际失效」：
   | # | 位置 | 漏改的后果 |
   |---|------|-----------|
   | 1 | `arbiter/api.py:106-117` `GENERATE_PATHS` | tela 生成请求回落到 comfy 规则（只认 `prompt`）→ **不计数、不排队、不触发切换，整条仲裁被绕过** |
   | 2 | `arbiter/core.py:137-156` `release()/free()` 的 `if self.name == "comfy"` | tela 走 else → `POST /unload?wait=1`（tela 没这个端点，404 被 `core.py:187` 静默当成功）→ **跨后端切换假成功，显存没让出** |
   | 3 | `arbiter/core.py:112-115` `probe()` 只读 `loaded` | tela 报的是 `vram_loaded` → `loaded` 永远 `None` → `_adopt_loaded_backend()`（core.py:392-407）与 10s 对账失效 |
   | 4 | `static/app.js:13` `CATEGORY_ORDER` | 前端唯一类别白名单：控制台**不显示 tela 卡片/队列/统计**，参数也存不进去（app.js:131/680/907 全遍历它） |
   | 5 | `static/index.html:190-235` + `static/style.css:152` | 参数表单只有 5 列 → 控制台改不了 tela 的 `need_free_mib/max_inflight/priority/idle` |

3. **tela 与 comfy 的语义差异（决定 core 怎么改）**：tela 是独立进程、自带 `idle_unload_seconds` 自动卸载、判忙字段是 `jobs_in_progress` / `jobs_queued`（不是 ComfyUI 的 `queue_running` / `queue_pending`），且**没有 `/ws`**。具体生成路径与卸载端点以 scout 的 `docs/tela-api-facts.md` 为准，本文用 `〈待 scout 确认〉` 占位。

---

## 1. 必须改

### 1.1 `config.json`（方案 A 的核心，必改）

| 文件:行号 | 当前内容 | 为什么必须改 | 建议改法 |
|---|---|---|---|
| `config.json:6-12` | `listen.categories` 只有 llm/image/video/audio/music | `Config._validate_listen`（config.py:418-421）对**每个启用类别**都要求 `listen.categories.<name>` 是 1..65535 的整数，缺了直接 `ConfigError`，进程起不来 | 加 `"tela": 18084`（18080/18081/18082/18083/18088/18099 已占；18090 是 musicgen 后端） |
| `config.json:49-56`（backends 段末） | 只有 comfy / strata / musicgen | 类别必须引用已定义 backend（config.py:354-357 校验） | 加 `"tela": {"base":"http://127.0.0.1:8765","health_path":"/health","need_free_mib":14300,"gpu":0,"label":"Tela"}`；`ws` **不要填**（tela 无 /ws）；`unload_path`/`free_path` 按 scout 事实填（无则留空并见 §1.2 core 分支） |
| `config.json:99-108`（categories 段末） | 只有 llm/image/video/audio/music | 新类别必须有完整 spec（backend/label/priority/need_free_mib/max_inflight/max_queue/enabled） | 加 `"tela": {"backend":"tela","label":"视频生成(Tela)","priority":55,"need_free_mib":14300,"max_inflight":1,"max_queue":16,"sniff":false,"enabled":true}` |
| `config.json:145-149` `idle_unload_s` | 只有 comfy / strata / music | 不填也能跑（`core._idle_seconds` 缺键返回 0），但 tela 自带 `idle_unload_seconds`，两套空闲卸载需要显式表态 | 加 `"tela": 0`（交给 tela 自己卸）；若想由 Arbiter 主导则填正数，需配 §1.2 的卸载实现 |
| `config.json:13-14` | `"comfy":18088, "strata":18080` 旧别名 | — | **不要**给 tela 加别名（`_derive_listen_ports` 只认这两个） |

### 1.2 `arbiter/core.py`（按后端名分支 + 探活字段）

| 文件:行号 | 当前内容 | 为什么必须改 | 建议改法 |
|---|---|---|---|
| `core.py:137-143` | `release()`：`if self.name == "comfy": _comfy_idle + POST free_path` / `else: _strata_unload` | tela 落 else 会 `POST /unload?wait=1`，tela 无此端点；`_strata_unload` 把 404/405 当成功（core.py:187）→ 假卸载 | 加 `elif self.name == "tela": await self._tela_unload(drain_timeout)`；更优：改成配置驱动（有 `free_path`→POST 它；有 `unload_path`→POST 它；否则按 `health_path` 轮询 drain） |
| `core.py:145-156` | `free()`：同样 `if self.name == "comfy"` / else → `release()` | 同后端换类路径；tela 若将来有第二个类别会被打到 | 同上，补 tela 分支；单类别时退化为 release 可接受 |
| `core.py:112-115` | `if "loaded" in body: loaded = bool(...)`；`if isinstance(body.get("model"), str)` | tela `/health` 字段名是 `vram_loaded`，不兼容就永远 `loaded=None` → 启动认领与对账失效、首请求白等一次卸载 | 加兼容：`loaded = bool(body["loaded"]) if "loaded" in body else (bool(body["vram_loaded"]) if "vram_loaded" in body else None)`；`model` 取不到就留 `None`（已有行为） |
| `core.py:158-176` | `_comfy_idle()` 只读 `queue_running`/`queue_pending` | tela 判忙字段是 `jobs_in_progress` / `jobs_queued`（`/health`），复用会把「有任务在跑」判成「空闲」→ drain 形同虚设，打断生成 | 新增 `_tela_idle(drain_timeout)`：轮询 `health_path`，直到 `jobs_in_progress == 0 and jobs_queued == 0`；超时抛 `SwitchError(503, "... 仍在生成", retry=20)`（与 comfy 同语义） |
| `core.py:178-195` | `_strata_unload()` 用 `POST unload_path`，404/405 静默返回 | tela 若无卸载端点，这条会把「没卸」记成「卸了」 | 按 scout 事实二选一：①有卸载端点 → 走这条（并在 config 填 `unload_path`）；②无 → `_tela_unload` = 先 `_tela_idle` 再等 `idle_unload_seconds`（或直接抛 503 让上层排队等），**并在日志里明确写「tela 不支持主动卸载」**，不要假成功 |

### 1.3 `arbiter/api.py`

| 文件:行号 | 当前内容 | 为什么必须改 | 建议改法 |
|---|---|---|---|
| `api.py:106-117` | `GENERATE_PATHS = {"comfy": {"prompt"}, "strata": {...}, "musicgen": {"v1/audio/generations"}}` | 缺 `tela` 键时 `_is_generation`（api.py:128）回落到 comfy 规则 → tela 的生成请求**不被认成生成**：不 `acquire`、不占 inflight、不计数、不切 GPU | 加 `"tela": frozenset({〈scout 确认的生成路径，如 "generate" / "v1/videos/generations"〉})`；**路径要写 `_norm_path` 归一化后的形式**（`api.py:80-93`：去首尾斜杠 + 去 `api/` 前缀，所以 `/api/generate` 要写 `"generate"`） |
| `api.py:128` | `GENERATE_PATHS.get(backend, GENERATE_PATHS["comfy"])` | 兜底让「漏配后端」静默按 comfy 处理 —— 正是本次最易漏的点，漏了不报错只是静默失效 | 建议：未知后端时 `log.warning` 一次（缓存去重），让 verify 一眼能发现 |
| `api.py:99-100` | 注释只列 comfy / strata 的提交语义 | 文档性，但注释是后续维护者唯一线索 | 补一行 `* tela（tela）：POST <路径> 即一次生成` |

### 1.4 `static/app.js`

| 文件:行号 | 当前内容 | 为什么必须改 | 建议改法 |
|---|---|---|---|
| `app.js:13` | `const CATEGORY_ORDER = ['llm','image','video','audio','music'];` | 前端**唯一类别白名单**：`normalizeStatus`（131）、`loadConfig`（680）、`saveCategories`（907）都只遍历它 → tela 卡片/队列/统计**完全不渲染**，参数也存不进去 | 加 `'tela'`；更稳的写法：`CATEGORY_ORDER` 仅作排序优先级，渲染列表用 `Object.keys(cfg.categories)` 兜底合并 |
| `app.js:16-22` | `CATEGORY_META` 5 项（label / backend / color 兜底） | 缺项 → `catMeta()`（56-58）返回灰色 `#7d8da3`，卡片与显存曲线虚线无色；老后端降级时 label/backend 也补不出来 | 加 `tela: { label: '视频生成(Tela)', backend: 'tela', color: '#34d399' }`（避开现有 5 色） |
| `app.js:705-709` | `BACKEND_FIELDS = { comfy: [...], strata: [...], musicgen: [...] }` | 后端地址表单的加载（715-726）与保存（865-888）**都只遍历这张表** → 控制台改不了 tela 的 base，保存也不会提交 `backends.tela` | 加 `tela: ['label','base','health_path','unload_path']`（按 scout 事实增减），并在 `index.html` 加对应 fieldset（见 §1.5）；input name 必须是 `tela_base` 这种 `${backend}_${key去掉_path}` 形式（见 `backendInputName` 711-713） |
| `app.js:753-760` | `ENDPOINT_LABELS` 5 类 + admin | 新后端有 `categories` 结构时走 770 行用 label；**但老后端/降级分支（774-776）只遍历这张表** → tela 那行地址会消失 | 加 `tela: 'Tela'` |
| `app.js:2-5` | 头注释写死「五类别（…）/ 后端（strata / comfy / musicgen）」并列出「再加类别要动的地方」 | 正是本清单的来源，留旧数字会误导下一个接入者 | 更新为 6 类别 + 4 后端，并把这 5 处清单补上 tela 相关项 |

### 1.5 `static/index.html` + `static/style.css`

| 文件:行号 | 当前内容 | 为什么必须改 | 建议改法 |
|---|---|---|---|
| `index.html:16` | `<p>… LLM / 图像 / 视频 / 语音 / 音乐 五类别排队</p>` | 文案写死数量 | 改成六类别或去掉数量 |
| `index.html:81-85` | 控制卡片 5 个写死 `data-switch="llm|image|video|audio|music"` 按钮 | 「控制」面板缺 tela 的主动切换按钮（类别卡片里还有「切到此类别」，故非阻断，但功能缺一行） | 加 `<button class="btn btn--primary" data-switch="tela" type="button">切到 Tela</button>`；长期建议按 `/api/status` 动态渲染 |
| `index.html:190-235` | 类别参数 5 列，input name 为 `cat_<类别>_need|max_inflight|max_queue|priority|idle` | `loadConfig`（app.js:680-689）只 `setVal` 已存在的 input，`save`（907-918）也只收存在的列 → **控制台改不了 tela 的四个参数与 idle** | 加第 6 个 `<div class="cfg-col"><h3>Tela</h3>` + 5 个 `cat_tela_*` input（与现有列同结构） |
| `index.html:265-295` | 后端地址表单 3 个 fieldset（ComfyUI / Strata / MusicGen） | 缺 tela 一组 → 控制台看不到/改不了 tela 的 base 与 health 路径 | 加 fieldset：`tela_label` / `tela_base` / `tela_health` /（有卸载端点才加）`tela_unload` |
| `style.css:151-152` | 注释「现在 5 类」+ `.cfg-grid { grid-template-columns: repeat(5, minmax(0,1fr)) }` | 加到 6 列后模板仍只 5 列 → 第 6 列换行错位 | 改 `repeat(6, …)`；彻底做法 `repeat(auto-fit, minmax(160px, 1fr))`，从此与类别数解耦 |

### 1.6 `tests/*`（**只有方案 B 会红**；方案 A 全部保持绿色）

以下断言写死了「4 类别 / 2 后端」集合，一旦把 tela 加进 `DEFAULTS` 就必须同步改：

| 文件:行号 | 当前内容 | 为什么必须改 | 建议改法 |
|---|---|---|---|
| `tests/test_core.py:29` | `assert set(cfg.backends) == {"comfy","strata"}` | cfg 夹具是**空 config.json**（conftest.py:26-28）→ 只含 DEFAULTS；DEFAULTS 加 tela 后必红 | 改成 `{"comfy","strata","tela"}` 或 `>= {"comfy","strata"}` |
| `tests/test_core.py:31` | `assert cfg.enabled_categories == ["llm","image","video","audio"]` | 同上，顺序敏感 | 追加 `"tela"`（放在 DEFAULTS 声明顺序处） |
| `tests/test_core.py:162` | `assert names == ["llm","image","video","audio"]` | `status()["categories"]` 顺序 | 同上 |
| `tests/test_core.py:326` | `assert set(e) == {"admin","llm","image","video","audio"}` | `build_endpoints` 输出集合 | 追加 `"tela"` |
| `tests/test_core.py:360` | `assert set(e) == {"admin","llm","image"}`（禁用 video/audio 后） | 只禁了 video/audio，tela 仍启用 → 集合多一项 | 顺手把 tela 也 `enabled=False`，或断言改 `>=` |
| `tests/test_config_categories.py:32` | `assert cfg.enabled_categories == ["llm","image"]` | 旧配置推导用例：`_derive_categories` 只把 video/audio 设 False，tela 会漏成 enabled → 必红 | 在 `config.py:251-252` 处补 `derived["tela"]["enabled"] = False`（见 §2 config.py） |
| `tests/test_config_categories.py:41` | `assert set(build_endpoints(cfg)) == {"admin","llm","image"}` | 同上连带 | 随上一条修好即自动通过 |
| `tests/conftest.py:25` | docstring「4 类别全启用、端口 18080/18088/18081/18082」 | 文档性 | 更新文案（可选） |

### 1.7 `arbiter/config.py`（**仅方案 B 必改**；方案 A 无需动）

| 文件:行号 | 当前内容 | 为什么必须改 | 建议改法 |
|---|---|---|---|
| `config.py:23` | `"categories": {"llm":18080,"image":18088,"video":18081,"audio":18082}` | 方案 B 下新类别的默认端口；同时它是 `_derive_listen_ports` 的兜底来源 | 加 `"tela": 18084`（方案 A 由 config.json 提供，无需改） |
| `config.py:33-54` | `DEFAULTS["backends"]` 只有 comfy / strata | 方案 B 才需要默认后端 | 加 tela 块（字段同 §1.1） |
| `config.py:57-100` | `DEFAULTS["categories"]` 只有 4 类 | 方案 B 才需要默认类别 | 加 tela 类别（注意 `enabled`：若设 True，则 §1.6 全部断言要改） |
| `config.py:245-252` | `_derive_categories`：只把 `video`/`audio` 设 `enabled=False` | 旧配置（无 `categories` 段）会推导出**启用的 tela** → `test_config_categories.py:32/41` 直接红，且老用户升级后凭空多监听一个口 | 加 `derived["tela"]["enabled"] = False` |
| `config.py:256-262` | `_derive_listen_ports`：只从 `listen.strata`/`listen.comfy` 推导 llm/image 口 | 若 DEFAULTS 的 `listen.categories` 里没有 tela，旧配置走推导后 tela 端口缺失 → `_validate_listen` 抛 `listen.categories.tela 必须是整数` | 只要 `config.py:23` 加了 tela 端口就自动兜住（`listen.setdefault("categories", {})` 已带默认值） |
| `config.py:138` | `"idle_unload_s": {"comfy":0,"strata":0}` | 方案 B 可选：类别粒度键由 `_editable_keys`（450）动态补齐，不写也能用 | 可选加 `"tela": 0` |

---

## 2. 可能要改（视 scout 结论 / 视是否要 LAN 访问 / 纯文档）

| 文件:行号 | 当前内容 | 判断 | 建议改法 |
|---|---|---|---|
| `api.py:241-259` | 每个类别口都注册 `/ws` 代理，目标取 `backend.ws` 或 `base.replace("http","ws")` | 建议改：tela 无 `/ws`，客户端连 `18084/ws` 会连到 `ws://127.0.0.1:8765/ws` 并失败（仅 `log.warning`，不致命） | 可选：配置里没有 `ws` 时不注册该路由；至少 README 注明 tela 口不代理 ws |
| `api.py:57` `LEGACY_TARGETS` | `{"comfy":"image","strata":"llm"}` | **不用改**：`target=tela` 直接命中类别名 | — |
| `api.py:475` | 报错文案「target 只能是 … 或 none（兼容 comfy/strata）」 | 文案 | 可选加「tela」说明 |
| `api.py:212` | 注释「只有 18088（image）默认开嗅探」 | 注释，`sniff_port` 实际读 `cfg.category(name)["sniff"]`（213） | 保持 `sniff:false`；若想让 tela 口嗅探，需注意 `_is_prompt_submit`（131-135）只认 `POST /prompt`，tela 的提交路径不匹配 → **不建议开** |
| `detect.py:26,31-41` | `DEFAULT_CATEGORY="image"`；`DEFAULT_RULES` 只有 audio / video 两组 ComfyUI 节点名 | **不用改**：tela 走独立端口（端口即类别），不经过 18088 嗅探。注意：`detect.rules.video` 里的 `MiniMaxH3` 只影响 18088 的 comfy 流量，与 tela 进程无关 | 不动 |
| `config.py:144-147 / 150 / 152-182` | `BACKEND_EDITABLE` / `CATEGORY_EDITABLE` / `EDITABLE` 生成式集合 | **不用改**（见 §3）：`_editable_keys()`（439-454）会按当前 config 动态补齐 `backends.tela.*` 与 `categories.tela.*` | — |
| `config.py:167-168` | `EDITABLE` 里写死 `idle_unload_s.comfy` / `.strata` | 方案 B 可选补 `idle_unload_s.tela`；方案 A 已由 450 行动态覆盖 | 可选 |
| `config.py:229-238` `_apply_legacy_compat` | 只在「原始文件没有 categories 且有 backends/listen」时推导 | **不用改** | — |
| `__main__.py:39` | `first = next(iter(cfg.backends))`，VramMonitor 的 gpu 取自第一个后端 | 只要 tela 追加在 `config.json` backends **末尾**就仍是 comfy(gpu 0) → 无影响；**别把 tela 插到第一位**（若其 gpu 值不同会采错卡） | 保持追加顺序 |
| `scripts/start-arbiter.ps1:21-22` | `$ports = 18080, 18088, 18081, 18082, 18099`（已缺 18083） | 建议改：只影响 `-Status` 的「端口没监听」判断 | 补 18083 与 18084（或改成从 `--check` 输出读） |
| `scripts/open-firewall.ps1:7` | `[int[]]$Ports = @(18080, 18088, 18081, 18082, 18099)` | 建议改：要让局域网直连 tela 代理口就必须放行 | 加 18083、18084 |
| `scripts/free_comfy.ps1:1-27`、`scripts/arbiter.service:2` | 描述/脚本只提 ComfyUI、Strata | 纯文案（free_comfy 是 comfy 专用钩子，与 tela 无关） | 可选更新描述 |
| `arbiter/__init__.py:3-4` | docstring「四个类别…llm 走 Strata，其余走 ComfyUI」 | 文案（且已与 music 现状不符） | 可选更新 |
| `arbiter/stats.py:3`、`arbiter/netinfo.py:58-59`、`arbiter/core.py:5-7,70-71,92-98,149,410,437` | 注释/文档串里写死后端与类别名 | 纯注释，不影响行为 | 可选顺手更新 |
| `README.md:32-38`（类别表）、`104-109`（地址表）、`171`（「现在 5 张」）、`185`（后端地址三组）、`200-201`（GENERATE_PATHS 表）、`233`（switch 取值） | 文档 | docdev 负责 | 补 tela 行/列 |
| `docs/MULTI_CATEGORY_SCHEDULING.md:94`（类别表）、`132-135`（端口表）、`329`（配置样例） | 文档 | docdev 负责 | 补 tela |
| `CHANGELOG.md` 顶部 | 无 tela 条目 | docdev 负责 | 新增一条 |

---

## 3. 无需改（已配置驱动，改了反而多一处漂移）

| 文件:行号 | 当前内容 | 为什么不用改 |
|---|---|---|
| `config.py:171-182` | `EDITABLE = {...} \| {f"categories.{n}.{k}" for n in DEFAULTS["categories"]} \| {f"idle_unload_s.{n}"} \| {f"backends.{n}.{k}" for n in DEFAULTS["backends"]}` | 生成式，新类别/后端进 DEFAULTS 自动进白名单（方案 A 则由 `_editable_keys` 动态补） |
| `config.py:439-454` `_editable_keys()` | 遍历 `self.data["categories"]` / `["backends"]` 动态补 `categories.<n>.*`、`idle_unload_s.<n>`、`backends.<n>.*` | 正是为「config.json 里手工加的类别（如 music）」写的 → tela 同样自动可热改 |
| `config.py:412-424` `_validate_listen` | 端口集合由 `_enabled_names(data)` 动态算，并校验 admin+各类别互不重复 | 新类别自动纳入唯一性校验（记得 18084 别撞） |
| `config.py:345-369` `_validate_categories` | 逐条校验 backend 存在、label 非空、priority/need_free_mib/max_inflight/max_queue 范围 | 自动覆盖 tela |
| `config.py:329-342` `_validate_backends` | 校验 base 是 http(s)、health_path 必填、ws 可选（空跳过）、label 非空 | tela 不填 `ws` 合法 |
| `core.py:320-330` | `self.names = list(cfg.enabled_categories)`；queues / inflight / backends 全由 cfg 推导 | 加类别/后端零改动 |
| `core.py:371-376` | `backend_inflight()` / `_backend_last_used()` 按 `q.backend` 聚合 | 按后端聚合，天然支持第 4 个后端 |
| `core.py:554-565` | `cross = src_backend != target_backend`；跨后端卸载「非目标后端」 | 逻辑按名字比较，无硬编码集合 |
| `core.py:791-797` | `_idle_seconds()` 类别键优先、backend 键兼容 | `idle_unload_s.tela` 直接生效 |
| `core.py:832-875` | `status()` / `queues_snapshot()` 遍历 `self.backends` / `self.queues` | 动态 |
| `core.py:878-961` | `prometheus()` 全部按 `self.backends` / `self.queues` 遍历 | 动态出 `arbiter_owner{backend="tela"}` 等指标 |
| `api.py:209-213` | `create_proxy_app(deps, category)` 全参数化；`sniff_port` 读 `cfg.category(category)["sniff"]` | 新类别自动获得一个代理口 |
| `api.py:293-320` | 转发目标按「类别 → 后端 → base」两级解析 | 动态 |
| `api.py:406-408 / 415-426 / 469-489 / 495-498` | `/api/endpoints`、`/api/status`（带 `cfg.categories`）、`/api/switch`（校验 `arb.queues`）、`/api/probe`（遍历 `cfg.backends`） | 全部动态，tela 自动出现 |
| `__main__.py:56, 102-118` | `Stats(path, list(cfg.enabled_categories))`；`_build_servers` 按 `enabled_categories` 起口 | 动态（tela 会自动多起一个 uvicorn 口） |
| `__main__.py:195-212` | `--check` 打印 backends / detect / 每个启用类别 / 未启用 / admin | 动态，`--check` 是验收 tela 接入的第一道关 |
| `netinfo.py:36-45, 55-99` | `build_endpoints` / `endpoints_payload` 按 `enabled_categories` 生成扁平键 + `categories` 结构 | 动态 |
| `stats.py:75-81, 124-136` | `Stats` 按 `names` 建桶，加载时丢弃不在 `names` 的旧键 | 动态（tela 桶自动创建） |
| `detect.py` 的 `classify()` | 规则由 config 传入，无硬编码类别名 | 不用改 |
| `arbiter/tray.py` | 全文无类别名/后端名（只有 PIL 的 `Image`） | 不用改 |
| `arbiter/vram.py`、`arbiter/security.py` | 无类别/后端枚举（vram 按 `gpu` 索引，security 按 IP/Host） | 不用改 |
| `static/app.js:765-777` | `endpointGroups()`：新后端有 `categories` 结构时按它动态渲染 | 降级分支才用 `ENDPOINT_LABELS`（§1.4 已覆盖） |
| `static/app.js:320-326` | `unloadMode()` 优先读 `config.backends.<name>.free_path / unload_path`，只有都缺才按名字兜底 | 只要 `config.json` 给 tela 填了路径就走对；不填只影响「后端进程」卡片那一列的文案 |
| `static/app.js:686-688` | `idle_unload_s` 类别键优先、backend 键兼容 | 与 `core._idle_seconds` 同规则，动态 |
| `tests/test_proxy_counting.py`、`tests/test_scheduling.py`、`tests/test_detect.py` | 只用具体类别名做断言（`image`/`audio`/`llm`/`video`），**没有集合相等/数量断言** | 不受新增类别影响（前提是既有端口不变） |
| `tests/test_endpoints_health.py:90` | `assert set(payload) >= {"admin","llm","image","video","audio"}` | 用的是超集断言 → 安全 |
| `tests/test_endpoints_health.py:148` | `assert "music" in asset.text` | 只要 app.js 仍含 music 就通过 → 安全 |
| `tests/test_endpoints_health.py:25` | `Backend("strata", cfg, client)` 造探活用例 | 加 tela 分支后 strata 路径必须保持原语义（coredev 注意回归） |
| `tests/conftest.py:76-82` | `make_arb` 按 `cfg.backends` / `cfg.categories` 遍历造替身 | 动态（新增类别自动置 `need_free_mib=0`） |
| `pyproject.toml` / `start.bat` / `LICENSE` | 无类别/端口枚举 | 不用改 |

---

## 4. 数值与端口建议（需 verify 实测校准）

| 项 | 建议值 | 依据 / 风险 |
|---|---|---|
| tela 代理口 | `18084` | 已占：18080/18081/18082/18083/18088/18099（代理口+admin）、18090（musicgen 后端）、8765（tela 自身）、8188/8081（comfy/strata） |
| `categories.tela.need_free_mib` | **先给 12000–13000，别直接 14300** | tela 峰值 13.96 GiB ≈ 14295 MiB；若卡总显存 16384 MiB，`_wait_vram`（core.py:630-646）要求「空闲 ≥ need」→ 几乎永远满足不了，会稳定 503 `等待显存超时`。建议按 verify 实测的空闲基线定档 |
| `backends.tela.need_free_mib` | 同类别值（或留 0） | 只有 `_derive_categories` 的老配置路径会继承它，运行时以类别值为准 |
| `categories.tela.priority` | 55（介于 video 60 与 audio 40） | 也可与 video 持平 60；数值大=优先 |
| `categories.tela.max_inflight` | 1 | 单卡、峰值 13.96 GiB，串行才安全 |
| `categories.tela.max_queue` | 16（同 video） | 视频任务耗时长，队列不宜过大 |
| `categories.tela.sniff` | `false` | 端口即类别；且 `_is_prompt_submit` 只认 `POST /prompt`，开了也不会生效 |
| `idle_unload_s.tela` | `0` | tela 自带 `idle_unload_seconds`，交给它自己；填正数需先有可用的卸载实现（§1.2） |

---

## 5. 收尾自检（改完跑这几条，能抓出全部漏改）

```powershell
# 1) 配置层：tela 是否被认出、端口是否撞、旧配置推导是否被污染
python -m arbiter --check
# 期望：backends 含 tela；categories 含 tela :18084 backend=tela sniff=off；不报端口冲突

# 2) 硬编码残留扫描（应只剩注释/文档命中）
python - <<'PY'
import re, pathlib
pat = re.compile(r'comfy|strata|musicgen|1808\d|18099')
for p in ["arbiter","static","tests"]:
    for f in pathlib.Path(p).rglob("*"):
        if f.suffix in (".py",".js",".html",".css"):
            for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                if pat.search(line):
                    print(f"{f}:{i}: {line.strip()[:100]}")
PY

# 3) 既有测试必须全绿（方案 A 无需改任何断言）
python -m pytest tests -q

# 4) 关键契约：GENERATE_PATHS 有 tela 键、probe 认 vram_loaded、release 有 tela 分支
python -c "from arbiter.api import GENERATE_PATHS; assert 'tela' in GENERATE_PATHS, 'GENERATE_PATHS 缺 tela'; print(GENERATE_PATHS['tela'])"
```

---

## 6. 与同组成员任务的对应（避免重复/漏接）

| 成员 | 本清单对应条目 |
|---|---|
| scout | 填掉本文所有 `〈待 scout 确认〉`：tela 的生成路径（写进 `GENERATE_PATHS["tela"]`，注意 `_norm_path` 归一化）、是否有显式卸载端点（决定 `unload_path` 与 `_tela_unload` 形态）、`/health` 字段类型（`vram_loaded` 是否 bool） |
| cfgdev | §1.1（config.json）+ §1.7（config.py，仅方案 B）+ §1.6（若走方案 B 需同步测试断言） |
| coredev | §1.2（core.py 五处：probe 的 `vram_loaded`、release/free 的 tela 分支、`_tela_idle`、卸载真伪） |
| apidev | §1.3（`GENERATE_PATHS["tela"]` + 未知后端 warning）；§2 的 `/ws` 可选 |
| uidev | §1.4（app.js 五处）+ §1.5（index.html 四处 + style.css 列数） |
| docdev | §2 末尾：README / MULTI_CATEGORY_SCHEDULING / CHANGELOG；以及 §1.4 的 app.js 头注释、`__init__.py`、`stats.py` 注释 |
| testdev | §1.6 的断言（方案 B）；建议新增用例：`probe` 读 `vram_loaded`、`GENERATE_PATHS` 含 tela、`build_endpoints` 含 tela、`--check` 通过 |
| verify | §4 的 `need_free_mib` 实测校准 + §5 的四条自检 |

---

## 7. 实现进展快照（本文落盘时的仓内实测状态，供 verify 接手）

> 本文 §1-§3 的**行号是集成前的基线**（`__version__ = 1.1.3`，扫描起点状态）。组内成员是并行改的，改完后行号已整体后移 —— 请按「文件 + 函数/常量名」定位，不要只按行号跳。

### 7.1 已落地（我在扫描末尾 grep 到的事实，非推断）

| 位置 | 现状 |
|---|---|
| `arbiter/config.py:23` | `listen.categories` 已含 `"tela": 18084`（方案 B，进 DEFAULTS） |
| `arbiter/config.py:54-62` | DEFAULTS 已加 `backends.tela`（label `Tela`） |
| `arbiter/config.py:110-112` | DEFAULTS 已加 `categories.tela`（`backend=tela`、`label="Tela 视频"`） |
| `arbiter/config.py:159` | `idle_unload_s` 已含 `tela: 0` |
| `arbiter/config.py:265` | `_derive_categories` 已把 tela 纳入「旧配置不能默默开起来」 |
| `config.json:12 / 58-64 / 118-120 / 168` | 已同步 tela 端口 / 后端 / 类别 / 空闲卸载 |
| `arbiter/core.py:117-119` | `probe()` 已兼容 `vram_loaded` |
| `arbiter/core.py:148-150, 165-167` | `release()` / `free()` 已加 `elif self.name == "tela"` 分支 |
| `arbiter/core.py:210 / 240 / 251` | 已新增 `_tela_drain` / `_tela_jobs` / `_tela_unload`（`POST unload_path`，tela 侧即 `/free`） |
| `arbiter/api.py:146` | `GENERATE_PATHS["tela"] = {"v1/videos", "v1/images/generations"}` |
| `arbiter/api.py:71-72, 501` | 后端名→类别的兼容映射改为按配置推导（含 tela） |
| `static/app.js:26` | `CATEGORY_META` 已加 `tela`（`#22d3ee`） |
| `static/app.js:157, 748` | 类别集合改为 `status.categories → config.categories → CATEGORY_ORDER` 兜底（不再只认写死清单） |
| `static/app.js:734, 793-804, 996, 1036` | 类别参数列 / 后端地址表单 / 保存逻辑改为配置驱动（新增后端自动多一组） |
| `docs/MULTI_CATEGORY_SCHEDULING.md` §17（627-676 行）、`docs/tela-api-facts.md` | 文档与 API 事实已补 |
| `tests/test_config_categories.py:35, 68-103`、`tests/test_tela_integration.py` | 已加 tela 默认值 / 可热改 / 端到端用例 |

### 7.2 仍待处理（我实测确认的缺口，共 4 项）

| # | 位置 | 现状 | 影响 | 建议 |
|---|---|---|---|---|
| 1 | `tests/test_core.py:29`、`:31`、`:162`、`:326`、`:360` | 仍写死「4 类别 / 2 后端」集合断言 | **我实测 `pytest tests` = 4 failed / 132 passed**，失败的正是 `test_defaults_and_validation`、`test_status_and_metrics_shape`、`test_build_endpoints_loopback_only`、`test_build_endpoints_skips_disabled_category` 这 4 个（= 本清单 §1.6 的预测逐条命中） | 按 §1.6 更新断言（加 tela；`:360` 顺手把 tela 也 `enabled=False`） |
| 2 | `static/style.css:152` `.cfg-grid { repeat(5, …) }`、`:215` `.cats { repeat(5, …) }` | 仍是 5 列 | 类别有 6 个：`.cats` 里 6 张类别卡片会「5+1」换行错位；`.cfg-grid` 6 列参数同样错位 | 改 `repeat(6, …)` 或 `repeat(auto-fit, minmax(160px, 1fr))`（与类别数彻底解耦） |
| 3 | `static/app.js:14` `CATEGORY_ORDER` | 仍只有 5 项（缺 `tela`） | 现在只作**兜底排序**（`748` 行 `names.length ? names : CATEGORY_ORDER`），后端正常时不影响；后端降级/首屏未拉到 config 时会少一行 tela | 补 `'tela'` |
| 4 | `scripts/start-arbiter.ps1:21-22`、`scripts/open-firewall.ps1:7` | 端口列表仍是 `18080, 18088, 18081, 18082, 18099`（连 18083 都缺） | `-Status` 会误报「端口没监听」；要局域网直连 18084 时会被防火墙拦 | 补 18083、18084 |

> 除上述 4 项外，§1 的其余「必须改」我已逐条 grep 确认落地（见 §7.1）。§4 的 `need_free_mib` 取值（当前落地为 12000）请 verify 用实测空闲显存校准。
