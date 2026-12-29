# tela HTTP API 事实核实（tela-api-facts.md）

核实对象：`http://127.0.0.1:8765` — sfumato tela **v0.5.26**，`abi_version=5`，GPU RTX 4080 SUPER (16375 MiB)。
进程：`C:\path\to\tela\start_serve.bat` 拉起的 `tela.exe serve`（`--listen 127.0.0.1:8765 --allow-local-paths --vram-budget 16gb --spark on`，模型 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`）。
核实方式：只读 HTTP 探测（GET + 故意发空/畸形 body 读 400）+ 二进制字符串扫描（只读）+ `tela.exe serve --help`。**唯一写操作**：一次 `POST /free`（body `{}`，200）。
未触发任何渲染（全程 `renders=0`、`tela_renders_total 0`）。

> ⚠️ **当前实例状态**：因核实第 1 问执行过一次 `POST /free`，tela 现在处于**已卸载权重**状态
> （`vram_loaded=false`、`vram_free_mb=15055`）。下一次真实渲染会触发约 28 s 的冷启动重新加载（见 §4）。
> 后续端到端验证（verify）如果依赖「tela 已常驻显存」，请先意识到这一点。

---

## 0. 与契约不符

**结论：契约中的每一条都成立，没有硬性不符项。** 逐条对照见下表；另有 3 条「实现细节补充」，属于契约未写但不写会踩坑的部分。

| 契约项 | 实测 | 结论 |
|---|---|---|
| `backend tela.base = http://127.0.0.1:8765` | 实际监听 `127.0.0.1:8765`（`serve.log`: `serve listening on 127.0.0.1:8765`） | ✅ 一致 |
| `health_path = /health` | `GET /health` → 200 JSON | ✅ 一致 |
| `unload_path = /free` | `POST /free` body `{}` → 200，`vram_free_mb` 2033 → 15055 | ✅ 一致 |
| `need_free_mib = 12000` | `/free` 后 `vram_free_mb=15055`（≥12000）；卸载前仅 2033 | ✅ 可行 |
| `drain = jobs_in_progress==0 && jobs_queued==0` | `/health` 确有 `jobs_in_progress`、`jobs_queued` 两个整数字段，常态均为 0 | ✅ 一致 |
| `loaded = /health.vram_loaded` | 卸载前 `true` / 卸载后 `false`，与显存变化同步 | ✅ 一致（**且必须用它，不能用 `ready`**） |
| `GENERATE_PATHS = POST /v1/videos` | `GET /v1/videos` → 200（列表）；`POST /v1/videos` 空 body → 400 `missing required string field 'prompt'` | ✅ 存在且仅 POST |
| `GENERATE_PATHS = POST /v1/images/generations` | `GET /v1/images/generations` → 405；`POST` 空 body → 400 `missing required string field 'prompt'` | ✅ 存在且仅 POST |
| `category tela 端口 18084 / max_inflight 1 / max_queue 16 / priority 55` | 属 gpu-arbiter 侧配置，tela 不感知；tela 自身**无内置并发上限开关**，队列由 arbiter 侧把关 | ✅ 不冲突 |

**实现细节补充（契约未写，但集成会踩）：**

1. **`ready` 不能当 loaded 用**：`POST /free` 之后 `vram_loaded` 变 `false`，但 `ready` **仍然是 `true`**、`status` 仍是 `"ok"`、`ok` 仍是 `true`。即 `ready=true` 只表示「HTTP 服务活着、可以接单」，不表示权重在显存里。契约选 `vram_loaded` 是对的。
2. **`POST /free` 同时释放主机内存**：`residency.host_resident_bytes` 从 `28411408128`（≈26.5 GiB）降到 `20999352320`（≈19.6 GiB），`aux_resident` 由 `true` → `false`，`aux_tier` 由 `host_pinned` → `disk`，`preload_codecs` 由 `true` → `false`。所以 `/free` 是一次「真卸载」，不只是清显存。
3. **卸载态首次渲染有 ~28 s 冷启动**：`serve.log` 三次启动均为 `ready_s=27.2~28.17`。arbiter 若在 `vram_loaded=false` 时切到 tela，客户端第一个请求会额外等近 30 s。这一点契约里没有时间预算，建议探活等待留足 ≥ 60 s。

---

## 1. 端点总表（实测）

| 方法 | 路径 | 实测状态 | 说明 |
|---|---|---|---|
| GET | `/health` | 200 | 健康/状态快照，字段见 §3 |
| GET | `/metrics` | 200 | Prometheus 文本格式（见 §3.2） |
| GET | `/v1/videos` | 200 | 渲染任务列表：`{"data":[],"first_id":null,"has_more":false,"last_id":null,"object":"list"}` |
| GET | `/v1/videos/{id}` | 404（不存在时） | `{"error":{"code":"not_found","message":"video job not found: nope","param":"id",...}}` → 路由存在 |
| POST | `/v1/videos` | 400（空/坏 body） | 生成端点，必填 `prompt` |
| POST | `/v1/images/generations` | 400（空/坏 body） | 生成端点，必填 `prompt` |
| POST | `/v1/images/edits` | 400（空/坏 body） | 第三个生成端点（契约外），必填 `prompt` |
| POST | `/free` | 200 | 卸载权重/释放显存，body `{}` 即可 |
| GET | `/v1/models` | 200 | 模型清单（2 个 H3 模型，INT8，`default_fps=24.0`） |
| GET | `/v1/refmods` | 200 | `{"data":[],"object":"list"}` |
| POST | `/render` | 404 | **已禁用**：`legacy POST /render is disabled (pass --allow-legacy-render to enable)` |
| — | `/status` `/queue` `/jobs` `/v1/jobs` `/version` `/config` `/v1/config` `/shutdown` `/unload` `/v1/unload` `/reload` `/openapi.json` `/docs` `/api` `/v1/health` `/v1/queue` `/ping` `/ready` | 全部 404 | 逐个 GET 探测确认**不存在**（`no route for GET <path>`） |

证据（方法判定）：

```
GET /health            -> 200
GET /metrics           -> 200
GET /free              -> 405      # 路由存在，只允许 POST
GET /v1/videos         -> 200
GET /v1/images/generations -> 405
GET /v1/images/edits   -> 405
GET /v1/models         -> 200
GET /v1/refmods        -> 200
GET /status /queue /jobs /version /config /shutdown /unload /reload /docs /openapi.json -> 404
```

405 响应带 `Allow: POST`：

```
HTTP/1.1 405 Method Not Allowed
Allow: POST
{"error":{"code":"method_not_allowed","message":"method GET not allowed for /free","param":null,"type":"invalid_request_error"}}
```

所有响应都带 `X-Request-Id: req_00000178_2e23038c` 形式的头（可用于日志对账）。

---

## 2. 五问逐条回答

### 问 1 — `POST /free` 语义：是否卸载权重/释放显存、需要什么 body

**事实：**
- `POST /free`，body 传 `{}`（`Content-Type: application/json`）即可，**返回 200**，无需任何鉴权头。
- 效果 = **真卸载权重 + 释放显存**：`vram_loaded` `true → false`，`vram_free_mb` `2033 → 15055`（释放约 **13.0 GiB**），`vram_total_mb` 恒为 `16375`。
- 副作用：主机内存也释放约 7.1 GiB（`host_resident_bytes` 28.4 GB → 21.0 GB），`residency.aux_resident` `true→false`、`aux_tier` `host_pinned→disk`、`preload_codecs` `true→false`。
- 响应体只回显 `ok/status/vram_free_mb/vram_total_mb`，**不回 `vram_loaded`**（要确认是否真卸载得再 GET /health）。
- 耗时约 4 s（整个 curl 往返 4137 ms）。

**证据（命令 + 输出摘录）：**

```powershell
# 卸载前基线
curl.exe -s http://127.0.0.1:8765/health
# {"abi_version":5,...,"jobs_in_progress":0,"jobs_queued":0,"ok":true,
#  "preload_codecs":true,"ready":true,"renders":0,
#  "residency":{...,"aux_resident":true,"aux_tier":"host_pinned","host_resident_bytes":28411408128,...},
#  "status":"ok","version":"0.5.26","vram_free_mb":2033,"vram_loaded":true,"vram_total_mb":16375}

# 唯一的写操作
curl.exe -s -i -X POST http://127.0.0.1:8765/free -H "Content-Type: application/json" -d "{}"
# HTTP/1.1 200 OK
# X-Request-Id: req_00000172_28d64869
# {"ok":true,"status":"ok","vram_free_mb":15055,"vram_total_mb":16375}

# 卸载后
curl.exe -s http://127.0.0.1:8765/health
# {"abi_version":5,...,"jobs_in_progress":0,"jobs_queued":0,"ok":true,
#  "preload_codecs":false,"ready":true,"renders":0,
#  "residency":{...,"aux_resident":false,"aux_tier":"disk","host_resident_bytes":20999352320,...},
#  "status":"ok","version":"0.5.26","vram_free_mb":15055,"vram_loaded":false,"vram_total_mb":16375}
```

**未核实：** 完全不传 body（`Content-Length: 0`）时 `/free` 是否也返回 200 —— 唯一一次写操作已经用掉，没有重试；按 `{}` 的实测结果，arbiter 侧固定发 `{}` 最稳。`/free` 在 `jobs_in_progress>0` 时会不会拒绝（409？）也未核实（不允许触发渲染来验证）—— 这正是 arbiter 必须先 drain 再 `/free` 的原因，契约的 drain 判据要保留。

---

### 问 2 — 生成端点：路径 / 方法 / 必填字段

**事实：**
- 存在三个生成端点，**全部只接受 POST**：
  - `POST /v1/videos`（视频，契约内）
  - `POST /v1/images/generations`（图像，契约内）
  - `POST /v1/images/edits`（图像编辑，**契约外**，arbiter 的 `GENERATE_PATHS` 是否要收它由 lead 决定）
- **唯一被证实必填的字段是 `prompt`（非空字符串）**。空 body、`{}`、`{"prompt":""}` 三种都报同一个错 `missing required string field 'prompt'`；`{"prompt":123}` 报 `'prompt' must be a string`。
- 二进制里 `missing required string field` 只出现两次：`'prompt'` 和 `'out'`（`'out'` 属于已禁用的 legacy `/render`，与 `/v1/*` 无关）。
- 其他可选字段名**没有实证**：要枚举它们就得发一个「只差可选字段」的合法请求，那会真的触发渲染，违反边界。所以只写确定的部分。

**证据：**

```
POST /v1/videos  (无 body, Content-Type: application/json)
-> 400 {"error":{"code":"invalid_request","message":"invalid JSON: [json.exception.parse_error.101] parse error at line 1, column 1: attempting to parse an empty input; ...","param":null,"type":"invalid_request_error"}}

POST /v1/videos  body {}
-> 400 {"error":{"code":"invalid_request","message":"missing required string field 'prompt'","param":"prompt","type":"invalid_request_error"}}

POST /v1/images/generations  body {}
-> 400 {"error":{"code":"invalid_request","message":"missing required string field 'prompt'","param":"prompt","type":"invalid_request_error"}}

POST /v1/images/edits  body {}
-> 400 {"error":{"code":"invalid_request","message":"missing required string field 'prompt'","param":"prompt","type":"invalid_request_error"}}

POST /v1/videos  body {"prompt":123}     # PowerShell 里要写 '{\"prompt\":123}'，否则引号被吞
-> 400 {"error":{"code":"invalid_request","message":"'prompt' must be a string","param":"prompt","type":"invalid_request_error"}}

POST /v1/videos  body {"prompt":""}
-> 400 {"error":{"code":"invalid_request","message":"missing required string field 'prompt'","param":"prompt","type":"invalid_request_error"}}

POST /v1/videos  body {          # 畸形 JSON
-> 400 {"error":{"code":"invalid_request","message":"invalid JSON: [json.exception.parse_error.101] parse error at line 1, column 2: ... unexpected end of input; ...","param":null,"type":"invalid_request_error"}}
```

> 踩坑记录：PowerShell 里 `curl.exe -d '{"prompt":123}'` 会把内层双引号吃掉，服务端收到 `{prompt:123}` 报的是 JSON 语法错而不是字段类型错。要写成 `-d '{\"prompt\":123}'`。以后写探针脚本注意。

**与生成相关的其他事实：**
- `GET /v1/videos` 返回 OpenAI 风格列表对象 `{"data":[],"first_id":null,"has_more":false,"last_id":null,"object":"list"}`，当前为空（`renders=0`）。
- `GET /v1/models` 返回 2 个模型：`minimax_h3_fl2va_pruned_int8_convrot.safetensors`、`minimax_h3_ref2va_pruned_int8_convrot.safetensors`（`family=h3`, `format=INT8`, `default_fps=24.0`, `capabilities.audio/image/video/controlnet/dials/spectral=true`）。
- `tela.exe serve --help` 显示服务端支持 `--api-key`、`--api-key-file`、`--start-free`、`--idle-unload-seconds <n>`、`--crf`、`--pix-fmt`、`--video-codec`、`--video-preset` 等启动参数；请求侧字段的 JSON 名字**未在 help 里列出**。

---

### 问 3 — 忙判据：`jobs_in_progress`、`jobs_queued` 语义，是否有别的忙字段

**事实：**
- `/health` 的忙字段只有两个整数：`jobs_in_progress`（正在跑的任务数）和 `jobs_queued`（排队等待的任务数）。**没有** `busy` 之类的布尔字段。
- 对应 Prometheus 指标（`GET /metrics`）：`tela_jobs_active`（= jobs_in_progress）、`tela_jobs_queued`，另有 `tela_ready`、`tela_requests_total`、`tela_renders_total`、`tela_vram_free_bytes`。
- 另有几个**容易被误当忙判据、实际不是**的字段：
  - `perf.has_render`：当前 `false`（进程起来后没渲染过）。**语义未核实**，可能是「本进程是否渲染过」的缓存标志，不是「此刻在渲染」。**不要拿它当 drain 判据。**
  - `renders`：累计渲染次数（当前 0），单调递增，不是忙标志。
  - `residency.aux_evictions` / `spill_bytes`：显存/内存压力计数器，当前 0。
- 契约的 `drain = jobs_in_progress==0 && jobs_queued==0` **完全可用**，两个字段名与实测一致。

**证据：**

```
GET /health
-> {...,"jobs_in_progress":0,"jobs_queued":0,"ok":true,
    "perf":{"has_render":false,"strict_fastpath":false},"preload_codecs":false,
    "ready":true,"renders":0,"residency":{...},"status":"ok","version":"0.5.26",
    "vram_free_mb":15055,"vram_loaded":false,"vram_total_mb":16375}

GET /metrics
# TYPE tela_ready gauge
tela_ready 1
# TYPE tela_jobs_queued gauge
tela_jobs_queued 0
# TYPE tela_jobs_active gauge
tela_jobs_active 0
# TYPE tela_requests_total counter
tela_requests_total 230
# TYPE tela_renders_total counter
tela_renders_total 0
# TYPE tela_vram_free_bytes gauge
tela_vram_free_bytes 15786311680
```

**未核实：** 一次真实渲染期间 `jobs_in_progress` / `jobs_queued` 的实际跳变（1 个 in_progress、排队是否计入 queued）没有观测过——不触发渲染。字段语义按名字推断，但契约用的就是这个判据，字段存在且类型正确已确认。

---

### 问 4 — loaded 判据：`vram_loaded` 与 `ready` 含义；`idle_unload_seconds` 是什么、能否设置

**事实：**
- `vram_loaded`（bool）= **权重是否驻留在显存**。实测 `true`（2033 MiB 空闲）→ `POST /free` → `false`（15055 MiB 空闲）。**这才是 loaded 判据**。
- `ready`（bool）= **HTTP 服务是否可接单**。`POST /free` 之后 `ready` 仍为 `true`、`status` 仍为 `"ok"`、`ok` 仍为 `true`。所以 `ready` 不能替代 `vram_loaded`（用错会导致 arbiter 永远认为 tela 占着显存，永远不切走）。
- `status` 字段恒为 `"ok"`（本次全部观测中），推测加载中会是别的值（`serve.log` 里有 `(loading weights...)` 阶段），但**加载中态没实测**。
- `idle_unload_seconds`（int）= **空闲多少秒后自动卸载权重**，当前 `0` = 关闭（永不自动卸载）。它来自启动参数 `--idle-unload-seconds <n>`（`tela.exe serve --help` 列出；二进制里有 `idle-unload-seconds must be in 0..` 校验与 `idle unload failed: ` 日志串）。
- **不能通过 HTTP 设置**：路由表里没有 `/config`、`/unload`、`/reload` 之类端点（全部 404，见 §1），`/health` 只读。环境变量表里也**没有** `TELA_IDLE_UNLOAD_SECONDS`（只有 `TELA_LISTEN`、`TELA_API_KEY`、`TELA_MODELS`、`TELA_VRAM_BUDGET`、`TELA_RAM_BUDGET`、`TELA_GPU_LIMIT`、`TELA_OUTPUT_DIR`、`TELA_CACHE`、`TELA_SPILL_DIR`、`TELA_PRELOAD_CODECS`、`TELA_STRICT_FASTPATH`、`TELA_CRF`、`TELA_VIDEO_CODEC`、`TELA_VIDEO_PRESET`、`TELA_FFMPEG`、`TELA_FFPROBE`、`TELA_OFFLINE`、`TELA_OVERWRITE`、`TELA_OUTPUT_NAME`、`TELA_PREVIEW_PROTO`、`TELA_ASSETS_DIR`、`TELA_WORK_DIR`、`TELA_RECIPES`、`TELA_L2_HINTS`、`TELA_CORS_ORIGIN`）。**结论：只能改 `start_serve.bat` / `tela_tray.pyw` 的启动参数。**
- 当前 `start_serve.bat` 与 `tela_tray.pyw` 都没有传 `--idle-unload-seconds`，所以是默认 0；arbiter 的 `idle_unload_s.tela=0` 与之一致（卸载时机完全交给 arbiter）。
- 顺带：`--start-free` 存在（启动时不加载权重），如果将来希望 arbiter 拉起 tela 时不预占 8.7 GiB 显存，这个开关可用。

**证据：**

```
# vram_loaded 与 ready 的对照（同一次 POST /free 前后）
卸载前: "ready":true, "vram_loaded":true,  "vram_free_mb":2033
卸载后: "ready":true, "vram_loaded":false, "vram_free_mb":15055

# idle_unload_seconds 的来源
tela.exe serve --help
-> tela serve [--models <dir>] [--checkpoint <file> | --preset <file>] [--port 8765 | --listen 127.0.0.1:8765]
   [--api-key <key> | --api-key-file <path>] [--start-free] [--idle-unload-seconds <n>] [--crf <0..51>] ...

# 二进制字符串扫描（只读）
>> idle_unload_seconds
>> idle-unload-seconds
>> idle-unload-seconds must be in 0..
>> idle unload failed:
>> start-free
>> TELA_API_KEY / TELA_LISTEN / TELA_VRAM_BUDGET / ... （无 TELA_IDLE_UNLOAD_SECONDS）

# 运行期无法改
GET /config      -> 404
GET /v1/config   -> 404
GET /unload      -> 404
GET /v1/unload   -> 404
GET /reload      -> 404
GET /shutdown    -> 404
```

---

### 问 5 — 鉴权：是否有 token / Authorization / Host 校验

**事实：**
- **当前实例没有任何鉴权**：不带任何头的 `GET /health`、`GET /v1/videos`、`POST /free` 全部 200；带 `Authorization: Bearer ****` 也是 200；带错的 `X-API-Key: wrong` 还是 200。
- **没有 Host 头校验**：`-H "Host: evil.example.com"` 的 `GET /health` 仍返回 200 + 正常 JSON（不是 421/400）。
- 服务只监听回环 `127.0.0.1:8765`（`--listen 127.0.0.1:8765`），所以安全性靠绑定而非鉴权。
- 但**鉴权能力是存在的、只是没启用**：`tela serve` 支持 `--api-key <key>` / `--api-key-file <path>`，环境变量 `TELA_API_KEY` 也在；二进制里有 `invalid_api_key` 错误码、`Authorization: Bearer ` 前缀解析、允许头列表 `Authorization, Content-Type, X-API-Key, X-Request-Id, OpenAI-Organization, OpenAI-Project, x-stainless-*`，以及一条明确警告：
  `listening on {} with no --api-key: anyone able to reach this port can submit renders`。
- 结论对 arbiter 的影响：**gpu-arbiter 的 backend 配置里不需要 token/header 字段**；`--api-key` 目前没传（`start_serve.bat`、`tela_tray.pyw` 里都没有）。如果将来给 tela 加了 `--api-key`，arbiter 侧就得能带 `Authorization: Bearer <key>` 或 `X-API-Key: <key>`，否则探活会被 401 挡住——**目前无此需求**。

**证据：**

```
curl.exe -s -o NUL -w 'http_code=%{http_code}' -H 'Authorization: Bearer ****' http://127.0.0.1:8765/health
-> http_code=200

curl.exe -s -o NUL -w 'http_code=%{http_code}' -H 'X-API-Key: wrong' http://127.0.0.1:8765/health
-> http_code=200

curl.exe -s -i -H 'Host: evil.example.com' http://127.0.0.1:8765/health
-> HTTP/1.1 200 OK  {"abi_version":5,...}

# 二进制字符串（只读扫描）
>> --api-key / --api-key-file / api-key-file must not contain a newline
>> api_key must not contain CR or LF characters
>> invalid_api_key
>> Authorization, Content-Type, X-API-Key, X-Request-Id, OpenAI-Organization, OpenAI-Project, x-stainless-...
>> Authorization: Bearer
>> listening on {} with no --api-key: anyone able to reach this port can submit renders
>> TELA_API_KEY
```

---

## 3. `/health` 字段全表（实测快照）

```json
{
  "abi_version": 5,
  "gpu": "RTX 4080 SUPER",
  "idle_unload_seconds": 0,
  "jobs_in_progress": 0,
  "jobs_queued": 0,
  "ok": true,
  "perf": { "has_render": false, "strict_fastpath": false },
  "preload_codecs": false,
  "ready": true,
  "renders": 0,
  "residency": {
    "aux_evictions": 0,
    "aux_resident": false,
    "aux_tier": "disk",
    "degraded_reason": "",
    "has_aux_stages": true,
    "heap_parks": 1,
    "host_resident_bytes": 20999352320,
    "preload_requested": true,
    "spill_bytes": 0
  },
  "status": "ok",
  "version": "0.5.26",
  "vram_free_mb": 15055,
  "vram_loaded": false,
  "vram_total_mb": 16375
}
```

| 字段 | 类型 | 含义（实测/推断） | arbiter 是否该用 |
|---|---|---|---|
| `ok` | bool | 服务自检通过 | 可用于探活成功判定 |
| `status` | string | `"ok"`；加载中应为其它值（未实测） | 参考 |
| `ready` | bool | HTTP 可接单（**卸载后仍 true**） | ❌ 不能当 loaded |
| `vram_loaded` | bool | 权重是否驻留显存 | ✅ **loaded 判据** |
| `vram_free_mb` | int | 当前空闲显存 MiB | ✅ 可用于 need_free 校验 |
| `vram_total_mb` | int | 16375（16 GiB 卡） | 参考 |
| `jobs_in_progress` | int | 正在跑的任务数 | ✅ drain 判据之一 |
| `jobs_queued` | int | 排队任务数 | ✅ drain 判据之一 |
| `idle_unload_seconds` | int | 空闲自动卸载秒数，0=关；仅启动参数可设 | 参考（应为 0） |
| `renders` | int | 累计渲染次数（本进程） | 参考 |
| `version` | string | `"0.5.26"` | 参考 |
| `abi_version` | int | `5` | 参考 |
| `gpu` | string | `"RTX 4080 SUPER"` | 参考 |
| `perf.has_render` | bool | 语义未核实（疑似「本进程渲染过」），**不是忙标志** | ❌ 不要用 |
| `perf.strict_fastpath` | bool | 语义未核实 | ❌ |
| `preload_codecs` | bool | 卸载后变 false（预加载的编解码器也被释放） | 参考 |
| `residency.*` | object | 主机侧驻留/溢出统计；卸载后 `aux_resident=false`、`aux_tier="disk"`、`host_resident_bytes` 降 7.1 GiB | 参考 |

---

## 4. 错误模型（统一 OpenAI 风格）

```json
{"error":{"code":"<code>","message":"<human>","param":"<field|null>","type":"<type>"}}
```

| HTTP | code | 触发条件（实测） |
|---|---|---|
| 400 | `invalid_request` | body 为空 / 畸形 JSON / 缺必填字段 / 字段类型错 |
| 404 | `not_found` | 未知路由（`no route for GET /nope`）、job 不存在（`video job not found: nope`）、legacy `/render` 被禁（`legacy POST /render is disabled (pass --allow-legacy-render to enable)`） |
| 405 | `method_not_allowed` | 方法不匹配，响应带 `Allow: POST` |
| 401（推断） | `invalid_api_key` | 仅在启用 `--api-key`/`TELA_API_KEY` 时出现（**当前实例不会触发**，未实测） |

---

## 5. 对 gpu-arbiter 集成的直接含义（事实推出来的建议，不改代码）

1. `Backend.probe()` 读 `vram_loaded`（不是 `ready`，也不是 `loaded`）——契约已定，实测支持。
2. `drain` 读 `jobs_in_progress == 0 and jobs_queued == 0`；这两个字段在 `/health` 里恒存在。
3. 卸载 = `POST {base}/free`，`Content-Type: application/json`，body `{}`；响应只有 `ok/status/vram_free_mb/vram_total_mb`，**要确认卸载成功得再 GET /health 看 `vram_loaded=false`**。
4. 时间预算：`/free` 约 4 s；卸载态冷启动重新加载约 27–28 s（`serve.log` `ready_s=27.2~28.17`），第一次渲染还要再加渲染本身（`serve.log` 里一次 12.2 s / 峰值 13.96 GiB）。所以「切到 tela」的探活等待超时不要低于 60 s。
5. 不需要任何鉴权头；也不要加 Host 校验（服务端不做）。
6. `GENERATE_PATHS` 契约里的两条路径都正确；`POST /v1/images/edits` 是第三个生成端点，要不要纳入由 lead 定（当前契约未列）。
7. 卸载后 `ready` 仍为 `true`，如果 arbiter 有「endpoint 可达即认为 tela 在服务」的逻辑，不会误报——但如果反过来用 `ready` 判 loaded，会永远判成已加载。

---

## 6. 未核实清单（诚实边界）

| 项 | 为什么没核实 |
|---|---|
| 一次真实渲染期间 `jobs_in_progress` / `jobs_queued` 的跳变 | 不允许触发渲染 |
| `POST /v1/videos`、`/v1/images/generations` 的**可选字段**（时长/分辨率/种子/参考图等） | 只能靠发一个「只缺可选字段」的合法请求来枚举，那会真的触发渲染 |
| `/free` 在 `jobs_in_progress>0` 时是否拒绝、`/free` 不带 body 是否 200 | 唯一一次写操作已用掉 |
| 加载中态的 `status` 取值、`ready` 是否 `false` | 需要重启 tela 才能观测（不允许 kill 进程） |
| 401 `invalid_api_key` 的响应体 | 当前实例没开 `--api-key`，改启动参数超出边界 |
| `perf.has_render`、`perf.strict_fastpath` 的准确语义 | 二进制字符串没给出说明，需要源码或官方文档（未检索到公开文档） |

---

*本文档只记录实测事实与由事实推出的结论；所有命令都在 `C:\path\to\gpu-arbiter` 下用 PowerShell 执行，输出摘录为原样截取。*
