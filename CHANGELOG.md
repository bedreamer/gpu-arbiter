# Changelog

## Unreleased — 2026-12-31（显存视图：nvidia-smi 进程占用）

把 `nvidia-smi` 的显存占用做成控制台的新视图「显存」（`#/vram`），并新增 `GET /api/vram`。

### 新增

- **`GET /api/vram`**（`arbiter/api.py`）：返回 `{ok, gpu, detail, processes, per_process_memory, ts}`；
  走 `asyncio.to_thread`（`nvidia-smi` 是阻塞子进程），不卡事件循环。
  `detail` 来自 `nvidia-smi --query-gpu`（型号 / 驱动 / 已用 / 空闲 / 总量 / 利用率 / 温度 / 风扇 / 功耗），
  `processes` 解析 `nvidia-smi -i <gpu>` 的 Processes 表（PID / 类型 `C` / `C+G` / `G` / 进程 / 显存）。
- **`arbiter/vram.py`**：新增 `query_detail(gpu)` / `query_processes(gpu)` / `snapshot_all(gpu)`；
  没有 nvidia-smi / 非 0 退出 / 解析失败返回 `None`（不抛异常），总超时 ≤ 8s。
- **控制台新视图「显存」**（`#/vram`，侧边栏在「统计」之后，9 个导航项）：GPU 概览（型号 / 驱动 / 已用 / 空闲 / 总量 /
  利用率 / 温度 / 风扇 / 功耗）+ 进程表（PID / 类型 / 进程 / 显存，来自 `nvidia-smi`）。

### 注意

- **Windows WDDM**：`nvidia-smi` 的每进程显存列是 `N/A`，此时 `per_process_memory=false`、`used_mib` 为 `null`，
  进程表的「显存」列显示 N/A（总量 / 已用 / 空闲仍来自 `--query-gpu`，正常显示）。
- 文档：README / README.en 的视图表与 HTTP API 表补「显存」行与 `/api/vram`。

## 1.7.0 — 2026-12-29（英文 README + 用途说明 + 控制面板整改）

- **英文 README**：新增 `README.en.md`（与中文版结构逐项对齐：标题 47 / 代码块 44 / 表格行 214），
  标识符与端口不译；三张示意图另存英文版 `docs/diagrams/en/*.svg`。两份 README 顶部互加语言切换。
- **用途说明「谁需要它」**：README 标题下与控制台「文档」页各加一段（`.doc__callout`）——
  「只有一张显卡，却要同时用 Strata / ComfyUI / Tela / MusicGen 这些显存占用大户，又不想手动切应用、
  手动卸载显存」的场景定位。
- **控制面板整改**：总览「控制」面板 6 个「切到 X」改成等宽 2 列按钮网格（`.ctl-grid` / `.ctl-btn`，
  带类别色点与占用中标记），「全部卸载」移到面板标题栏右侧，「最近一次操作」独立成可滚动输出块；
  `renderSwitchActions` 缓存键加入 owner 位；`doSwitch` 的 finally 按原状恢复 disabled。
- **顶栏**：GitHub 链接加 Star / Fork 两个按钮（Fork 带分支图标，两者等宽 64×29）。
- **README 插图**：3 张 SVG（架构总览 / 占用者状态机 / 一次跨后端切换 7 步），替换原 ASCII 框图。

## 1.6.0 — 2026-12-29（除总览外全部视图改表格风格）

只有「总览」保留卡片风格（KPI / 显存曲线 / 服务卡）；services / queues / stats / config / events
五个视图一律改为扁平 `.panel` + 密集 `.tbl` 表格（表头 sticky、行 hover、斑马纹、数字右对齐）。
services 新增服务表（8 列）+ 后端进程表（10 列）；config 三块表格化（类别参数 / 调度超时 / auto_unload）；
事件流改为表格化行并带表头。渲染函数从 `app.js` 拆到新文件 `static/tables.js`（app.js 1199 → 986 行）。
所有旧 DOM id 与 input name 保持不变。

## 1.5.0 — 2026-12-29（UI 重构：侧边栏 + 6 视图 + 双主题设计系统）

控制中台从「一页堆 11 个区块」改成侧边栏 + 顶栏 + 6 个视图（hash 路由）：总览 / 服务 / 队列 /
统计 / 配置 / 事件；深色·浅色双主题（`#btn-theme` 切换，存 `localStorage['arbiter.theme']`）；
重写 `style.css` 为设计系统（30 个 CSS token 深浅各一套、对比度校验、响应式 <1024px 折叠导航）。
新增 `static/ui.js`（路由 + 主题 + `UI.go`）；`app.js` 只改图表取色；`services.js` 删除按钮改 `btn--danger`、
向导从其他视图打开时自动切到 `#/services`；`api.py` 把 `ui.js` / `services.js` 也做 `?v=<版本>` 替换。
57 个旧 DOM id 全部保留，功能不回归。

## 1.4.1 — 2026-12-29（恢复出厂配置：原有 6 个服务）

`config.json` 恢复为原有的 6 个服务（llm / image / video / audio / tela / music，4 个后端
comfy / strata / tela / musicgen；image / video / audio 仍共享 comfy 后端，同后端换类只 `free()`），
与 `config.json.bak` 一致。控制中台的「＋ 添加服务 / 编辑 / 删除」照旧可用，空状态只在把服务全部删完时出现。

## 1.4.0 — 2026-12-29（服务管理：空态起步 + 添加服务向导 + 服务管理 API）

用户需求：「怎么还是这样的界面，我要一个可以管理的中台，刚开始什么节点都没有，可以通过添加服务来创建，
比如文生图、文生视频、llm、获取其他新的服务。」控制中台改成**可管理**：`config.json` 出厂是 0 服务，
控制台显示「还没有服务」+「＋ 添加服务」，选模板填 `name` / `label` / `base` 就能创建一个服务并**热生效**；
卡片可编辑、可删除。

### 新增

- **配置支持 0 服务**（`arbiter/config.py`）：DEFAULTS 的 `backends` / `categories` / `listen.categories` 改 `{}`；
  v0.2 旧配置推导改用独立常量 `LEGACY_BACKENDS` / `LEGACY_CATEGORIES` / `LEGACY_LISTEN_PORTS`；
  `_validate_categories` 允许 0 个类别、`_validate_listen` 0 类别时只校验 admin、`_validate_detect` 空类别不报错。
- **`config.json` 清空为 0 服务**，旧的 6 服务配置备份到 `config.json.bak`。
- **服务模板**（`arbiter/services.py`，`GET /api/service-templates`，7 个）：`text2image` 文生图 / `text2video` 文生视频 /
  `llm` LLM / `tts` 语音合成 / `music` 音乐生成 / `tela` Tela 视频 / `generic` 通用服务（各自的 `backend` / `category` 默认字段）。
- **服务管理 API**（`arbiter/services.py` + `arbiter/api.py`）：
  `GET /api/service-templates`、`GET /api/services`、`POST /api/services`、`PATCH /api/services/{name}`、`DELETE /api/services/{name}`。
  - `POST` 的 `name` 必须是 `^[a-z][a-z0-9_-]{1,31}$` 且不重名、不是 `none`；`base` 必须是 http(s) URL；
    未给字段取 `template`，模板没有的用默认（`health_path=/health`、`unload_path=/unload`、`busy_fields=[]`…）；
    一次写入 `backends.<name>` / `categories.<name>` / `listen.categories.<name>` 并热生效。
  - `port` 不给 → 自动分配：从 18080 起第一个不在 `listen.categories` 值里、也不等于 `listen.admin` 的端口（上限 18199）。
  - `DELETE`：若是 owner 先 `unload` + 释放占用者，再停代理口、删配置与运行期队列；不存在 404。
  - `PATCH`：走 `cfg.patch` 热生效。
- **运行期热增删**：新增 `arbiter/runtime.py` 的 `Runtime`（`start` / `wait` / `stop` / `add_category` / `remove_category`，
  按类别起停 uvicorn 代理口）；`Arbiter.add_category` / `remove_category`；`Deps.runtime`；
  `__main__.py` 改用 `Runtime`，0 后端时 `gpu=0`（不再 `StopIteration`）。
- **前端**（`static/services.js` 等）：「还没有服务」空状态 + 「＋ 添加服务」向导（7 模板、必填 name/label/base、
  可折叠高级项）；类别卡片加「编辑」「删除」（删除二次确认）。
- **文档**：README 新增「服务管理（控制中台）」一节。

### 测试

- 新增 `tests/test_services_api.py`。

## 1.3.0 — 2026-12-29（服务协议 Service：把「后端」抽象成通用服务）

用户需求：「做成一项一项的，不是固定的 strata，comfyui 这种，抽象一个服务，只要这个服务能提供
/health, /unload 接口即可接入。」把 `arbiter/unload.py` 与 `core.Backend` 的行为实现合并成
`arbiter/service.py` 的 `Service`：代码里不再有按后端名字（comfy / strata / tela / musicgen）的行为分支，
四个现有后端只是 `config.json` 里 `backends` 的四份配置。

### 新增

- **`arbiter/service.py`**：`Service` 类（`probe` / `busy` / `has_pending` / `wait_healthy` / `drain` /
  `unload` / `release` / `free` / `describe`；`_comfy_idle` 为兼容旧测试的薄委托）+ `SwitchError`。
- **服务协议**（一个服务 = 一个 HTTP 端点）：`GET {base}{health_path}` 探活、`POST {base}{unload_path}`
  卸载（409 = 忙重试到 deadline，404/405 视为已卸载）、可选 `GET {base}{busy_path}` + `busy_fields` 判忙。
- **配置字段**（`backends.<name>`）：新增 `unload_body`（卸载 POST body）、`busy_fields`（判忙字段名列表）；
  `busy_path` 留空 = 复用 `health_path`，`free_path` 留空 = 退化为 `unload_path`。
- **迁移值**：comfy 补 `unload_path` / `unload_body` / `busy_fields`（`queue_running` / `queue_pending` / `running` / `pending`）；
  tela 补 `busy_fields`（`jobs_in_progress` / `jobs_queued`）；strata / musicgen 的 `busy_fields` 为空（不判忙）。
- **校验与白名单**：`unload_body` / `free_body` 必须是 JSON 对象；`busy_fields` 必须是字符串列表（元素非空）；
  `health_path` / `unload_path` / `busy_path` / `free_path` 给出时必须是以 `/` 开头的字符串；
  `unload_body` / `busy_fields` 进 `BACKEND_EDITABLE` 热更新白名单。
- **文档**：README 新增「接入一个新服务（服务协议）」一节（协议 + 逐字段表 + 一步步接入）；
  `docs/MULTI_CATEGORY_SCHEDULING.md` 增 §19。

### 变化

- 删除 `class Backend`（`arbiter/core.py`）与 `arbiter/unload.py`；`core.py` 改 `from .service import Service, SwitchError`，
  **保留 `Backend = Service` 兼容别名**（`from arbiter.core import Backend` 仍可用）。
- `self.backends = {n: Service(n, cfg, client) for n in cfg.backends}`。
- 行为与迁移前等价（comfy 判忙 `/api/queue` + 卸载 `/api/free`；strata 409 重试；tela `/health` 的 jobs 判忙 + `/free`）。
- 与迁移前的**有意偏差**（均为更安全方向）：
  - 独立判忙端点（显式配了 `busy_path`）回 200 但读不出 JSON 对象 → `drain` 按忙（与迁移前 comfy 一致，只是写进了 `_busy_once`）；
  - 卸载端点回 409 一律重试到 deadline（comfy 的 `/api/free` 以前静默放行；真实 ComfyUI 不会回 409）；
  - 判忙/卸载轮询间隔统一 1s（tela 以前 0.5s）；卸载 POST 超时统一 60s（strata / musicgen 以前 30s）；
  - `busy_fields` 判忙时字符串 `"0"` 也算忙（旧 `int()` 当 0 不忙；tela 实测返回 int，无影响）。
- `auto_unload` 判定逻辑不变；`GENERATE_PATHS` 仍按后端名登记「哪些路径算生成请求」（业务白名单，不是行为分支）。

### 测试

- 新增 `tests/test_service_protocol.py`（虚构后端只配 base + health_path + unload_path 的零代码接入）。

## 1.2.0 — 2026-12-29（auto_unload：自动卸载显存配置化）

把「切换时自动卸载」「空闲自动卸载」这些写死在 `arbiter/core.py` 里的行为收成一个顶级配置节
`auto_unload`，并把卸载动作从 `core.py` 搬到新模块 `arbiter/unload.py`。

### 新增

- **配置节 `auto_unload`**（`arbiter/config.py`）：4 个开关 + 每类别覆盖 ——
  `enabled`（总闸，false ⇒ 所有自动卸载场景视为关闭）、`switch_cross`（跨后端切换时卸载其他后端进程）、
  `switch_same`（同后端换类时 `free()` 释放显存）、`idle`（空闲自动卸载，配合 `idle_unload_s`）、
  `categories: {"<类别>": {"switch_cross"|"switch_same"|"idle": bool}}`（只写要覆盖的场景，缺省继承全局）。
  判定优先级：`enabled` 总闸 > 类别覆盖 > 全局场景开关；`auto_unload` 缺失（旧配置）时各场景默认开启。
- **判定函数 `scene_enabled(cfg_data, scene, category=None)`** 与门面 `Config.auto_unload_enabled(scene, category=None)`
  （`arbiter/config.py`，`SCENES = ("switch_cross", "switch_same", "idle")`）。
- **校验**：`auto_unload` 必须是对象；4 个开关与 `categories.*` 下的值必须严格是 bool（0/1、字符串都拒）；
  `categories` 的键必须是已有类别名，值里的键必须在 `SCENES` 内。
- **热更新**：`auto_unload.enabled` / `switch_cross` / `switch_same` / `idle` 与
  `auto_unload.categories.<类别>.<scene>` 进白名单（`PUT /api/config` 或控制台「参数」区）。
- **新模块 `arbiter/unload.py`**：把 `Backend` 的卸载动作搬成模块级 async 函数
  （`release` / `free` / `comfy_idle` / `strata_unload` / `tela_drain` / `tela_unload`，第一个参数是 backend 对象），
  `Backend.release` / `Backend.free` 保留为薄委托；`unload.py` 不 import `core` / `config`。
- **`/api/status` 的 `config` 摘要暴露 `auto_unload`**（`arbiter/api.py`）；控制台「参数」区新增自动卸载开关
  （4 个全局开关 + 每类别覆盖）。
- **文档**：README 新增「自动卸载策略（auto_unload）」一节，`config.json` 示例与可热更新键清单补齐；
  `docs/MULTI_CATEGORY_SCHEDULING.md` 增 §18。

### 行为

- 跨后端切换：只有 `switch_cross` 为真才卸载其他后端；否则跳过卸载，仍然 `_set_owner(None)` + 等显存
  （显存不够就等 `vram_timeout_s` 后 503，这是预期）。
- 同后端换类：只有 `switch_same` 为真才 `free()`；否则跳过，仍然等显存。
- 空闲自动卸载：`idle` 为假直接跳过；`idle_unload_s=0` 仍然关闭。
- 跳过卸载时不把 `released` 置 True（影响失败时 `keep_src` 判定）。
- **手动 `POST /api/unload` 永远执行，不受 `auto_unload` 影响。**
- `before_load`（加载前腾显存）是 Strata 侧钩子（`scripts/free_comfy.ps1`），arbiter 不管辖，未纳入 `auto_unload`。

### 测试

- 新增 `tests/test_auto_unload*.py`（配置校验 / 判定函数 / 开关接线）。

## 1.1.4 — 2026-12-24（ComfyUI 后台任务被误判「空闲」）

视频生成切到 ComfyUI 后总是超时。根因不在 ComfyUI 慢，而在 arbiter 把
「HTTP 请求结束」当成了「显卡空闲」：ComfyUI 的 `POST /prompt` 0.2s 就返回 prompt_id，
生成在它自己的队列里跑 20+ 分钟，而 `inflight` 只覆盖 HTTP 请求寿命。

### 修复

- **`_comfy_idle` 探针失败不再 fail-open**（`arbiter/core.py`）：`GET /api/queue` 读超时/
  非 JSON 以前直接 `return`（等价于「队列空闲」）→ 紧接着 `POST /api/free` 把正在生成的
  视频打断（实测：165 次轮询后一次读超时 → 立刻 free）。现在只有**连不上**
  （`ConnectError` / `ConnectTimeout`）才当「后端没起」直接返回；其余异常记 warning、
  按忙处理继续等到 deadline，再抛 503「队列仍有任务，拒绝卸载」。
- **调度不再把后台任务当空闲**（`arbiter/core.py`）：新增 `Backend.has_pending()`
  （comfy 看 `queue_running` / `queue_pending`，tela 看 `/health` 的 jobs 计数）与
  `Arbiter._owner_busy()`；`_schedule_once` 在切走 owner 前先问一次后端队列，还有后台
  任务就按住不切（结果缓存 `BUSY_PROBE_TTL_S=1.0` 秒，避免 0.2s 一跳的调度循环把探针
  打成 5 QPS）。`_idle_once` 同样加这道守卫，避免「空闲卸载」把在跑的活卸掉。
- **切换失败不再谎报空闲**（`arbiter/core.py`）：`free()` 收到 200 不等于显存真释放。
  切换失败时若显存探针（`used_mib > VRAM_BUSY_MIB=1024`）仍显示被占，保持原占用者
  而不是置 None —— 控制台不再显示「空闲」而 ComfyUI 还在跑。
- **inflight 不再泄漏**（`arbiter/api.py`）：`_prompt_submitted` 的 `aread()` 抛异常时
  以前会跳过 `arb.exit()`（video 的 `max_inflight=1`，漏一次就再也没有名额）。
  现在异常路径也归还名额并返回 502。
- 新增 `tests/test_background_busy.py`（8 条用例）守住上面四条。

### 注意

- 已安装的进程需要**重启 arbiter** 才生效（`start.bat -bg -Stop` → `start.bat -bg`）。
- 另一层与 arbiter 无关的「超时」：mediagen 的 `video_wait` 默认 900s
  （`dashscope.VIDEO_WAIT_TIMEOUT`，可用环境变量 `MEDIAGEN_VIDEO_WAIT_TIMEOUT` 覆盖），
  而 minimax-h3 视频实测 1200–1935s，所以 `video_wait` 仍会返回 `{timeout:true}`
  （任务本身继续跑，`video_status` 可查）。需要的话把该环境变量调到 1800–2400。

## Unreleased — 2026-12（集成 tela 视频服务）

把桌面上的 **sfumato tela v0.5.26**（`http://127.0.0.1:8765`，跑 MiniMax H3 ref2va，常驻约 8.7 GiB、
峰值约 13.96 GiB）接入统一显存仲裁：新增第 4 个后端 `tela` 与第 6 个类别 `tela`（代理口 `18084`）。

### 新增

- **backend `tela`**：`base=http://127.0.0.1:8765`、`health_path=/health`、`unload_path=/free`、
  `need_free_mib=12000`、`gpu=0`、`label=Tela`。
- **category `tela`**：`backend=tela`、`label="Tela 视频"`、`priority=55`、`need_free_mib=12000`、
  `max_inflight=1`、`max_queue=16`、`sniff=false`、`enabled=true`；`listen.categories.tela=18084`、
  `idle_unload_s.tela=0`。
- **卸载走 `POST /free`**（body `{}`）：与其它后端一样，卸载前先 drain —— 轮询 `GET /health`，
  `jobs_in_progress == 0` 且 `jobs_queued == 0` 才算空，再发 `/free`。
- **`loaded` 兼容 `vram_loaded`**：`Backend.probe()` 优先读 body 的 `loaded`，缺省时回退读
  `vram_loaded`（tela 用它表示是否常驻显存）；认领/对账（`owner_adopt`）语义不变。
- **`GENERATE_PATHS` 增 tela 两行**：`POST /v1/videos`、`POST /v1/images/generations`。
- **客户端接入**：原来直连 `http://127.0.0.1:8765` 的 tela 客户端改成 `http://127.0.0.1:18084`；
  `POST /api/switch?target=tela` 可主动切换，`/api/status`、`/api/endpoints`、`/__arbiter/endpoints`
  与控制台类别卡片 / 后端地址组按配置自动带上 tela。
- 文档：README（架构图、类别表、客户端接入表、GENERATE_PATHS 表、配置参考）与
  `docs/MULTI_CATEGORY_SCHEDULING.md` §17 补齐 tela。

## 1.1.3 — 2026-12（升级后界面不刷新）

升到 1.1.2 后浏览器仍显示旧界面（类别卡片 4 张、访问地址没有 music）：`/static/*` 没设
`Cache-Control`，浏览器按 `Last-Modified` 做启发式缓存，旧 `app.js` 能缓存几小时。

### 修复

- `arbiter/api.py`：`/static` 改用 `_NoCacheStatic`（每次回源校验，ETag 命中回 304），
  `/` 也带 `Cache-Control: no-cache`；
- 首页渲染时把资源 URL 换成 `/static/app.js?v=<__version__>`、
  `/static/style.css?v=<__version__>`：版本一变 URL 就变，浏览器 / 代理都不会再用旧文件；
- 新增 `tests/test_endpoints_health.py::test_admin_index_and_static_are_not_stale_cached`。

### 注意

已在旧缓存里的页面，需**强刷一次**（Ctrl+F5）才会拿到 1.1.3 的 index.html；
之后升级不再需要手动强刷。

## 1.1.2 — 2026-12（music 类别界面补全）

`music`（MusicGen）是后来加进 `config.json` 的第五个类别：后端（`/api/status`、`/api/endpoints`、
`/api/config` 热更新）都已经支持，但控制台还有几处按「四类别」写死。

### 修复

- **访问地址卡片不再写死类别**（`static/app.js` 的 `ENDPOINT_LABELS` / `endpointGroups`）：
  以前按静态表枚举，`music` 的 18083 根本不出现在表里。现在优先读 `/api/endpoints` 的
  `categories`（label / backend / urls），没有该字段的旧后端才回退到静态表。
- **后端服务器地址表单补 MusicGen**（`index.html` + `BACKEND_FIELDS`）：以前只有 ComfyUI / Strata
  两组，MusicGen 的 base / health_path / unload_path 在界面上看不到也改不了。加载与保存共用
  一份 `BACKEND_FIELDS`，以后加后端只改一处。
- **参数表单补 `idle_unload_s`**：`music: 600` 之前只在 config.json 里生效，界面看不到。
  现在每个类别多一个「空闲卸载 (s)」输入（0 = 关闭，读取按「类别键优先、backend 键兼容」）。
- **类别卡片 / 参数列 / 配置列 4 列 → 5 列**（`style.css`）：5 张卡时最后一张会掉到下一行。
- **切换统计的方向键显示中文标签**：`image->music` → `图像生成 → 音乐生成`，`idle->music` →
  `空闲 → 音乐生成`。
- 页面副标题改为「LLM / 图像 / 视频 / 语音 / 音乐 五类别排队」；README 补 music 的类别行、
  客户端接入与局域网地址表。

### 验证

- 无头 Chrome（CDP）打开 `http://127.0.0.1:18099/`：5 张类别卡片（含「音乐生成」）、访问地址表
  出现 `18083`、`musicgen_base` 填成 `http://127.0.0.1:18090`、`cat_music_idle=600`、
  后端卡 3 个（MusicGen 健康）、显存曲线图例含「音乐生成 8.8 GiB」。
- `Config.patch` 模拟前端保存：`idle_unload_s.{llm..music}` 与 `backends.musicgen.*` 均被接受并落盘。

## 1.1.1 — 2026-12（生成请求边界修正）

「什么算一次生成请求」这一条边界，v1.1.0 收得太窄：只认 `POST /prompt`，于是 llm 的
`/v1/chat/completions` 既不计入统计、也不进仲裁（`stats.json` 里 `llm.total` 长期为 0，
跨后端切换永不触发）；同时 `/ws` 一连上就 `switch_to`，打开 WebUI 页面也会把 GPU 抢走。

### 修复

- **生成请求白名单按后端分表**（`arbiter/api.py` 的 `GENERATE_PATHS` + `_is_generation`）：
  `comfy` → `POST /prompt`；`strata` → `POST /v1/chat/completions`、`/v1/completions`、
  `/v1/responses`、`/v1/messages`、`/v1/embeddings`。只有命中白名单才 `acquire()`（占 in-flight、
  排队、可能触发切换）并计入 `requests.<category>`；未知后端按 `comfy` 规则处理（宁可多仲裁，
  不要静默漏计）。
- **路径归一化 `_norm_path`**：匹配前去掉 `api/` 前缀，让 ComfyUI 新版前端的
  `/api/prompt`、`/api/history/{id}`、`/api/view` 与 gateway 的无前缀路径共用同一套规则。
  **只用于判定**，转发仍用原始路径（否则后端的 `/api/free`、`/api/queue` 会被改写）。
- **`start.bat` 双击 = 无窗口后台启动**：之前双击是前台运行（带托盘但黑框一直挂着）。
  现在无参数双击走 `scripts\autostart.vbs`（wscript 无窗口）→ `start-arbiter.ps1` →
  `Start-Process -WindowStyle Hidden`，脚本 0.2s 内退出，只剩托盘图标，日志照旧落 `logs\`；
  看实时日志用 `start.bat --console`（前台 + 托盘，`set ARBITER_NO_TRAY=1` 可关掉托盘）。
  已在运行时不重复拉起（ps1 按进程命令行判断）。排查时注意 Windows 可能把新图标折叠进
  「隐藏的图标」区。
- **`/ws` 不再切换 GPU**：代理口 WebSocket 只转发进度，不再 `switch_to(category)`。
  占用者由 `POST /prompt` 决定，避免「打开 WebUI 页面」打断正在跑的视频 / 语音任务
  （跨后端时还白等一次 20–90s 卸载）。

### 测试

- 新增 `tests/test_proxy_counting.py`（32 例）：路径 × 方法 × 后端判定矩阵、llm 生成请求计数、
  llm / comfy 查询不计数、探针不抢 owner、`/api/prompt` 计数与粘性、转发路径不被归一化改写、
  `/ws` 连接不改变占用者。

## 1.1.0 — 2026-12（多类别调度 v0.3）

互斥粒度从「后端进程」升级为「类别」：`llm` / `image` / `video` / `audio`，
`llm` 走 Strata，`image`/`video`/`audio` 共享 ComfyUI。设计与验收见
[docs/MULTI_CATEGORY_SCHEDULING.md](docs/MULTI_CATEGORY_SCHEDULING.md)。

### 新增

- **四类别排队互斥**：任意时刻只有一个 `owner_category`（不变式
  `owner_backend == categories[owner_category].backend`）；四个代理口 `18080`（llm）/ `18088`（image，
  gateway 兼容入口）/ `18081`（video）/ `18082`（audio），控制口仍 `18099`。
- **同后端换类只 free**：`image ↔ video ↔ audio` 只 `POST /api/free` + 等显存（5–15 s），
  不卸载进程；跨后端才卸对方（20–90 s）。切换历史/统计按 `kind`（`cross` / `same`）分开记。
- **18088 内容嗅探**（`arbiter/detect.py`）：`POST /prompt` 读 workflow 的 `class_type`，按
  `detect.rules` 前缀匹配判 image/video/audio；解析失败回退默认类别，绝不拒绝请求。
- **`prompt_id` 粘性**：`/prompt` 返回后记 `prompt_id -> 类别`（TTL `detect.sticky_ttl_s`、LRU
  `detect.sticky_max`），`/history/{id}` 与 `/view` 沿用同一类别，避免轮询触发无谓切换。
- **分类队列与调度**（`arbiter/core.py`）：`CategoryQueue`（`max_inflight` / `max_queue` /
  `need_free_mib` / `priority` / `head_wait_s` / `last_batches`），单写者调度协程，候选选择顺序为
  冷却（`cooldown_s`）→ 攒批（`batch_min`）→ 等待窗口（`batch_window_s`）→ 防饿死
  （`starvation_s`）→ 优先级。队列满 `429`、排队超时 `503 + Retry-After`。
- **新 API**：`GET /api/queues`、`POST /api/queues/clear?category=`；`/api/status` 新增
  `categories` 与 `detect` 段；`/api/endpoints` 改为 `{admin, <category>...}`（只含 enabled 类别）
  + `categories` 结构；`/api/switch?target=` 接受类别名，兼容旧值 `comfy→image`、`strata→llm`。
- **地址自发现 `GET /__arbiter/endpoints`**（每个代理口）：返回与 `/api/endpoints` 同内容的四类地址，
  **不需要控制台令牌**；应用连任意一个代理口就能拿到全部入口（对应「地址要便于应用查询」）。
- **SSE 新事件**：`queue_enqueue` / `queue_dequeue` / `batch_start` / `batch_done` / `detect` /
  `queue_clear` / `boot` / `unload_all` / `owner_adopt`。
- **`/health` 的 `loaded` 被消费**：探活解析 `loaded` / `model` 写进 `status.backends[].last_probe`，
  控制台「后端进程」区新增「模型：已加载 · <model> / 未加载（显存空着）」；启动与每 10s
  对账时，`owner_category` 为空但后端自报 `loaded: true` 就认领该类（发 `owner_adopt`）。
  同时修了 `last_probe` 只在启动时算一次、控制台健康灯永远是陈旧值的问题。
- **控制台**：类别卡片 4 张（端口/健康/in-flight/队列深度/队头等待/显存需求/优先级 + 切到此类别）、
  队列面板（等待数、最长等待、最近 10 次批大小）、嗅探日志（最近 20 条 `prompt_id -> 类别` 及
  `port`/`sniff`/`sticky` 依据）、显存曲线叠加 4 条 `need_free_mib` 虚线、切换历史标注同/跨后端、
  参数表单支持类别级调参。
- **Prometheus 新指标**：`arbiter_owner_category{category}`、`arbiter_category_inflight{category}`、
  `arbiter_category_queue_len{category}`、`arbiter_category_queue_wait_seconds{category}`、
  `arbiter_category_requests_total{category,outcome}`、`arbiter_detect_total{category,source}`、
  `arbiter_batch_size{category}`、`arbiter_switch_kind_total{kind,result}`。
- **配置**：新增 `categories.<c>`（`backend`/`label`/`priority`/`need_free_mib`/`max_inflight`/
  `max_queue`/`sniff`/`enabled`）、`detect`（`enabled`/`default_category`/`sticky_ttl_s`/
  `sticky_max`/`rules`）、`listen.categories`，`switch` 新增 `batch_min` / `batch_window_s` /
  `cooldown_s` / `starvation_s` / `same_backend_grace_s`；上述大多可 `PUT /api/config` 热改。

### 变更

- `Arbiter.owner` 拆成 `owner_category` + `owner_backend`（`owner` 保留为类别名的别名，托盘在用）；
  对外入口由 `ensure()` 改为 `acquire(category)`。
- `Stats` 维度从后端改为类别（`stats.json` 的 `version: 2`，旧的按后端键的计数在加载时丢弃），
  新增 `switches.by_kind{cross,same}`；`by_pair` 的键变成类别方向（`image->audio`）。
- 启动改为按 `cfg.enabled_categories` 起代理口，`python -m arbiter --check` 打印类别/端口/嗅探/并发/显存。
- `switch.same_backend_grace_s` 已进配置与白名单，但调度器尚未消费（合并实际由
  `batch_min` / `batch_window_s` / `cooldown_s` 控制）。
- `Backend.probe()` 改为解析 `/health` 的 JSON body（之前只看 HTTP 状态码），
  非 JSON 响应仍然按状态码判定、不影响探活。

### 向后兼容

- 配置缺 `categories` 时按旧结构推导：`llm`→`strata`、`image`→`comfy`（继承
  `backends.*.need_free_mib`），`video` / `audio` 置 `enabled: false`（端口不监听）；
  缺 `listen.categories` 时用 `listen.strata` / `listen.comfy` 作为别名。
- `idle_unload_s` 同时接受后端键（`comfy` / `strata`）与类别键（优先）；
  `POST /api/switch?target=comfy|strata` 继续可用。
- **gateway 零改动**：`comfyui.base_url` 仍指 `18088`，靠嗅探归类。

## 1.0.1 — 2026-12

### 新增

- **Windows 快捷启动 `start.bat`**：双击即启动。自动挑解释器（`ARBITER_PY` → `.venv` →
  `C:\python313` → `C:\python312` → `py -3` → `python`，且必须能 import fastapi/uvicorn/httpx），
  18099 已被占用时提示而不重复拉起；`--check` 只校验配置，`-bg` 转调 `start-arbiter.ps1`
  后台启动，`-bg -Status` / `-bg -Stop` 查状态 / 停止，其余参数原样透传给 `python -m arbiter`。
- **开机自启**：`scripts/install-autostart.ps1` 在「启动」文件夹装一个指向
  `scripts/autostart.vbs` 的快捷方式，登录后由 wscript 无窗口拉起服务（带托盘图标），
  日志落 `logs\`；`-Uninstall` 取消。当前用户级，**不需要管理员**。

### 变更

- `scripts/install-windows-task.ps1`：计划任务 Action 改为调用 `start-arbiter.ps1`
  （原为直接跑 `python -m arbiter`，在登录会话里会弹黑窗口且日志丢失），并新增非管理员提示
  （`Register-ScheduledTask` 需管理员，普通用户改用启动文件夹方案）。
- README 快速开始补充 Windows 快捷启动与开机自启说明。

## 0.4.0 — 2026-12

### 新增

- **访问地址展示**：`GET /api/endpoints` 返回控制台 / ComfyUI / Strata 的本机与局域网 URL；
  控制台顶栏显示主地址（点击复制），新增「访问地址」卡片逐条列出并可复制。
  复制兼容 http 非安全上下文（`navigator.clipboard` 不可用时回退 `execCommand`）。
- **系统托盘图标**：`python -m arbiter --tray` 在托盘显示图标，单击打开控制台；
  右键菜单含「打开控制台 / 复制地址 / 实时状态 / 退出」，tooltip 每 5s 刷新。
  图标用 Pillow 现场绘制，无外部图片资源；可选依赖 `[tray]`（pystray + pillow），
  缺失时自动降级为纯后台运行。
- `arbiter/netinfo.py`：地址推导单一实现（只监听环回时不编造局域网 URL）。
- `scripts/start-arbiter.ps1` 默认带托盘启动（`-NoTray` 关闭）。

### 变更

- 启动日志按用途逐行打印所有可访问 URL。
- 单测 28 -> 32。

## 0.3.0 — 2026-12

### 新增

- **后端服务器地址管理**：控制台可编辑 `label` / `base` / `ws` / `health_path` /
  `busy_path` / `free_path` / `unload_path`，保存即生效（无需重启）；新增 `ws` 与 `label` 校验。
- **调用统计**：按后端统计总调用 / 成功 / 4xx / 5xx / 被拒 / 成功率 / 平均与最大延迟。
- **切换统计**：总数、成功、失败、平均与最慢耗时，按方向（`strata->comfy` …）分解。
- **统计持久化**（`arbiter/stats.py`）：落盘 `stats.json`，30s 刷盘 + 退出 flush，
  文件损坏自动降级为空统计。
- 新端点 `GET /api/stats`、`POST /api/stats/reset`；控制台新增「调用统计 / 切换统计 / 后端服务器地址」三块。
- Prometheus 新指标：`arbiter_backend_requests_total{backend,outcome}`、
  `arbiter_backend_latency_ms_avg`、`arbiter_switch_count_total{from,to,result}`、`arbiter_switch_seconds_avg`。

### 变更

- `Arbiter.enter()` 返回起始时间戳，`exit()` 接受状态码/延迟并写入统计；
  新增 `Arbiter.reject()` 记录「没打到后端」的请求。
- 单测 20 -> 28。

## 0.2.1 — 2026-12

### 新增

- **局域网监听**：`listen.host` 与 `listen.admin_host` 分离，默认 `0.0.0.0`；
  启动日志直接打印本机所有可用地址（控制台 / ComfyUI / Strata）。
- **访问控制**（`arbiter/security.py`）：管理口来源 IP 白名单（CIDR）、Bearer token、
  Host 头校验（防 DNS rebinding）；代理口只做 Host 校验，不影响客户端接入。
- **前端令牌支持**：401 时弹框输入，存 `localStorage`，SSE 用 `?token=` 传递。
- `scripts/open-firewall.ps1`：一键放行 18080/18088/18099（需管理员），支持 `-Remove` 撤销。

### 变更

- `/api/health` 的版本号改为读 `arbiter.__version__`，不再硬编码。

## 0.2.0 — 2026-12

### 新增

- **控制中台**：`/api/status`、`/api/events`(SSE)、`/api/switch`、`/api/unload`、`/api/probe`、
  `/api/history`、`/api/config`(GET/PUT)、`/api/metrics`(Prometheus)、`/api/docs`。
- **Web 控制台**：零构建单页（`static/`），含 KPI、canvas 显存曲线（阈值线）、后端卡片、
  切换历史、参数热更新表单、SSE 事件流。
- **配置分层**：`Config` 类负责默认值合并、校验、热更新白名单与落盘；非法配置启动即报错。
- **显存采样**：`pynvml` 优先、`nvidia-smi` 兜底，环形历史供曲线与指标使用。
- **空闲卸载**：`idle_unload_s`（按后端分别配置，0 = 关闭）。
- **事件总线**：慢消费者丢事件，不阻塞仲裁。
- **14 个单测**：不依赖 GPU、不依赖真实后端。

### 变更

- 从单文件脚本拆分为 `arbiter` 包（config / vram / core / api / `__main__`）。
- 切换失败时按「是否已完成卸载」决定 `owner`：已卸载则标记空闲，未卸载则保留原占用者，不再谎报。

### 修复

- 兜底路由 `/{path:path}` 抢先匹配 `/api/status` 与 `/ws`（改为最后注册）。
- `exit()` 计数可能为负。

## 0.1.0 — 2026-12

- 初版：双端口透明代理（18088 ComfyUI / 18080 Strata）、全局独占锁、在途请求 drain、
  ComfyUI `/api/queue` 判忙、Strata `/unload?wait=1` 的 409 重试、等显存回收、
  失败返回 `503 + Retry-After`、WebSocket 透传。
