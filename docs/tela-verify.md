# tela 集成端到端验证报告（verify）

- 验证时间：2026-12-21 16:12–16:20（本地时间）
- 工作目录：`C:\path\to\gpu-arbiter`
- 验证人：verify（组内验收）
- 边界：本次只新增本文件；未改任何代码/配置；未发起任何 tela 生成请求，未 POST /free；未 kill 用户进程。

## 结论（先看这张表）

| # | 检查项 | 结果 |
|---|--------|------|
| 1 | tela 8765 存活（GET /health） | **PASS** |
| 2 | `python -m arbiter --check`：6 类别，含 tela→18084→backend tela | **PASS** |
| 3 | 18099 上的**在跑实例**是否已含 tela | **FAIL（预期内）**：是 42 小时前启动的旧进程，需重启才生效 |
| 4 | 新代码实例的 `/api/status`（categories/backends/last_probe） | **PASS** |
| 5 | `/api/endpoints` 含 tela 地址 | **PASS** |
| 6 | 18084 代理口 `/__arbiter/endpoints` 可达 | **PASS** |
| 7 | 18084 `/health` 代理到 tela（返回 tela 的 health JSON） | **PASS** |
| 8 | 18084 `/system_stats` 的 404 来自 tela 而非 arbiter 自己 | **PASS** |
| 9 | 未触发任何渲染（renders=0 / tela_renders_total 0） | **PASS** |
| 10 | 验证实例已停、临时文件已清 | **PASS** |
| 11 | 全量 pytest | **FAIL**：132 passed / 4 failed（`tests/test_core.py` 断言写死 4 类别 2 后端，**非 tela 集成逻辑错误**，见 §7） |

一句话：**tela 集成在代码与运行时都通了**（配置、探活、代理口、端点表、状态表全部正确），
唯一未闭环的是「18099 上那个跑了两天的旧进程没重载新配置」和「`tests/test_core.py` 有 4 条断言没跟着更新」。

---

## 1. tela 存活（GET http://127.0.0.1:8765/health）— PASS

```powershell
curl.exe -s -m 5 http://127.0.0.1:8765/health
```

```json
{"abi_version":5,"gpu":"RTX 4080 SUPER","idle_unload_seconds":0,"jobs_in_progress":0,"jobs_queued":0,
 "ok":true,"perf":{"has_render":false,"strict_fastpath":false},"preload_codecs":false,"ready":true,
 "renders":0,"residency":{...},"status":"ok","version":"0.5.26",
 "vram_free_mb":15055,"vram_loaded":false,"vram_total_mb":16375}
```

- `version=0.5.26`、`ok=true`、`jobs_in_progress=0`、`jobs_queued=0` → 服务在跑且空闲。
- `vram_loaded=false` / `vram_free_mb=15055`：**不是故障**。scout 为核实 `POST /free` 语义做过一次卸载
  （见 `docs/tela-api-facts.md` 的 `state_side_effect`），当前权重在磁盘侧。首个真实渲染会触发约 28 s 重载。
- 进程：`TCP 127.0.0.1:8765 LISTENING 4320`（未被本次验证动过）。

## 2. `python -m arbiter --check` — PASS

```powershell
python -m arbiter --check
```

```text
OK C:\path\to\gpu-arbiter\config.json
  backends: comfy, strata, tela, musicgen
  detect:   enabled=True default=image rules=['audio', 'video'] sticky_ttl_s=600
  llm    :18080  backend=strata  sniff=off  max_inflight=4 need_free_mib=12000
  image  :18088  backend=comfy   sniff=on   max_inflight=2 need_free_mib=12000
  video  :18081  backend=comfy   sniff=off  max_inflight=1 need_free_mib=12000
  audio  :18082  backend=comfy   sniff=off  max_inflight=2 need_free_mib=8000
  tela   :18084  backend=tela    sniff=off  max_inflight=1 need_free_mib=12000
  music  :18083  backend=musicgen sniff=off  max_inflight=1 need_free_mib=9000
  admin:    :18099
```

对照契约：6 个类别 ✓、`tela :18084 backend=tela` ✓、`sniff=off` ✓、`max_inflight=1` ✓、`need_free_mib=12000` ✓、
backends 含 tela ✓。退出码 0。

## 3. 18099 现有实例：不含 tela（需重启才生效）

```powershell
netstat -ano | findstr ":18099 :18084 :8765"
#  TCP 0.0.0.0:18099    LISTENING  18200     ← arbiter（旧）
#  TCP 127.0.0.1:8765   LISTENING  4320      ← tela
#  （18084 无监听）

curl.exe -s http://127.0.0.1:18099/api/health
# {"ok":true,"version":"1.1.3","uptime_s":151814.2}          ← uptime ≈ 42.2 小时
```

`GET http://127.0.0.1:18099/api/endpoints` 的实际返回（节选）：

```json
{"admin":["http://127.0.0.1:18099","http://192.0.2.10:18099"],
 "llm":[...],"image":[...],"video":[...],"audio":[...],"music":[...],
 "categories":{"llm":{...},"image":{...},"video":{...},"audio":{...},"music":{...}}}
```

`GET http://127.0.0.1:18099/api/status` 同样只有 5 个类别、3 个后端（comfy / strata / musicgen），
`last_used` / `inflight` / `ws_conn` 里都没有 tela 键。

**判定**：这是本次改动**之前**启动的老进程（pid 18200，已连续运行 42 小时），它加载的是内存里的旧配置，
磁盘上 `config.json` 已经改了也不会自动重载类别/端口拓扑（`categories.*.backend/port`、`listen.categories`
按设计必须重启，见 `arbiter/config.py` 的 `CATEGORY_EDITABLE` 注释）。

**按纪律没有 kill 这个用户进程。需要用户/lead 自行重启，命令（二选一）：**

```powershell
cd C:\path\to\gpu-arbiter
# A. 后台方式（推荐，与现状一致）
start.bat -bg -Stop
start.bat -bg
# B. 或直接双击 start.bat（无控制台 + 系统托盘）

# 重启后确认（应看到 tela 与 18084）
curl.exe -s http://127.0.0.1:18099/api/endpoints | findstr /C:"tela" /C:"18084"
curl.exe -s http://127.0.0.1:18084/__arbiter/endpoints
```

> 注意：重启瞬间 18080/18081/18082/18083/18088 会短暂不可用；如果此刻有生成任务在跑，请等它结束再重启。

## 4. 新代码实例的端到端验证（不干扰 18099 的临时实例）

因为 18099 被旧进程占着、又禁止 kill，本次用一个**临时配置**另起一个实例验证新代码：
`tmp/verify-config.json` 与 `config.json` 的 backends/categories 完全一致，只把端口整体挪开避让
（admin 18099→18199，llm 18180 / image 18188 / video 18181 / audio 18182 / music 18183），
**tela 仍保持 18084**（按契约验证代理口），stats 落在 tmp/ 下不碰仓库根的 `stats.json`。

```powershell
python -m arbiter --config tmp/verify-config.json --check      # 先校验（退出码 0，6 类别，tela :18084）
Start-Process python -ArgumentList '-m','arbiter','--config','tmp/verify-config.json' ... -PassThru
# PID=25176；6 秒后 netstat 确认 18084 与 18199 都在 LISTENING（同 PID 25176）
```

### 4.1 `/api/status` — PASS

```powershell
curl.exe -s http://127.0.0.1:18199/api/status
```

```text
GET http://127.0.0.1:18199/api/status -> HTTP 200
categories=['llm', 'image', 'video', 'audio', 'tela', 'music']
backends=['comfy', 'strata', 'tela', 'musicgen']
backend  tela: base=http://127.0.0.1:8765 need_free_mib=12000
               last_probe={"ok": true, "detail": "HTTP 200", "loaded": false, "model": null,
                           "latency_ms": 1.9, "at": 1797840912.37}
category tela: backend=tela port=18084 max_inflight=1 max_queue=16 priority=55 label=Tela 视频
               last_probe={"ok": true, "detail": "HTTP 200", "loaded": false, ...}
```

- `categories` 含 tela ✓、`backends` 含 tela ✓、`last_probe` 有值且 `ok=true` ✓。
- `last_probe.loaded=false` 与 tela `/health` 的 `vram_loaded=false` 一致 → **`probe` 对 `vram_loaded` 的兼容生效**
  （契约要点：tela 的 `ready` 在卸载后仍为 true，不能当 loaded）。
- `inflight/ws_conn/last_used` 均已带 tela 键（面板与 stats 不会 KeyError）。

### 4.2 `/api/endpoints` 与代理口 `/__arbiter/endpoints` — PASS

```powershell
curl.exe -s http://127.0.0.1:18199/api/endpoints
curl.exe -s http://127.0.0.1:18084/__arbiter/endpoints
```

```json
{"admin":["http://127.0.0.1:18199"],"llm":["http://127.0.0.1:18180"],"image":["http://127.0.0.1:18188"],
 "video":["http://127.0.0.1:18181"],"audio":["http://127.0.0.1:18182"],
 "tela":["http://127.0.0.1:18084"],"music":["http://127.0.0.1:18183"],"categories":{...}}
```

两处返回一致（HTTP 200）→ 端点表含 tela ✓，**18084 代理口确实起来了** ✓。

### 4.3 18084 `/health` 代理到 tela — PASS

```powershell
curl.exe -s http://127.0.0.1:18084/health
```

```json
{"abi_version":5,"gpu":"RTX 4080 SUPER","idle_unload_seconds":0,"jobs_in_progress":0,"jobs_queued":0,
 "ok":true,"perf":{"has_render":false,"strict_fastpath":false},"preload_codecs":false,"ready":true,
 "renders":0,"residency":{...},"status":"ok","version":"0.5.26",
 "vram_free_mb":15055,"vram_loaded":false,"vram_total_mb":16375}
```

与直连 `127.0.0.1:8765/health` 的返回**逐字节一致**，响应头里 `x-request-id: req_00000477_f06e5aee`
是 tela 生成的（tela 自己的请求计数），证明是 tela 应答而非 arbiter 合成。

### 4.4 18084 `/system_stats` 的 404 来自 tela（不是 arbiter 自己的 404）— PASS

```powershell
curl.exe -s -i http://127.0.0.1:18084/system_stats
```

```text
HTTP/1.1 404 Not Found
server: uvicorn
x-request-id: req_00000476_3e2f29e3
content-type: application/json

{"error":{"code":"not_found","message":"no route for GET /system_stats","param":null,"type":"invalid_request_error"}}
```

直连 tela 的同路径对照：

```text
$ curl.exe -s -i http://127.0.0.1:8765/system_stats
HTTP/1.1 404 Not Found
X-Request-Id: req_00000473_d0744793
{"error":{"code":"not_found","message":"no route for GET /system_stats",...}}
```

- 两者 body 一致，且 18084 的响应带着 tela 的 `x-request-id` 序列 → **这个 404 是 tela 返回后被代理透传**。
- 辅助证据：`code_search "no route for"` 在 `arbiter/` 下 0 命中 → arbiter 自己不会产出这段文案。
- 结论：代理不是「白名单之外一律 404」，非生成路径照样转发给后端（`arbiter/api.py` 的注释：不在
  `GENERATE_PATHS` 里的一律当查询/探针，直连后端、不排队、不占名额）。

### 4.5 生成路径已挂上代理（只读方式验证，未生成）— PASS

```powershell
curl.exe -s http://127.0.0.1:18084/v1/videos
# {"data":[],"first_id":null,"has_more":false,"last_id":null,"object":"list"}

curl.exe -s http://127.0.0.1:18084/metrics
# tela_ready 1 / tela_jobs_queued 0 / tela_jobs_active 0
# tela_requests_total 456 / tela_renders_total 0 / tela_vram_free_bytes 15786311680
```

- `GET /v1/videos` 经代理拿到 tela 的任务列表；`/metrics` 也透传。
- `GENERATE_PATHS`（`arbiter/api.py:146`）已含 `tela: frozenset({"v1/videos", "v1/images/generations"})`；
  `_is_generation` 只在 `method == POST` 时为真，所以上面两条 GET 不进入调度、不触发切换（**全程没有 POST**）。
- `tela_renders_total 0` + `/health` 的 `renders: 0` → **没有发起任何生成请求**，符合约束。

### 4.6 实例日志：探活正常、无报错

```text
INFO httpx: GET http://127.0.0.1:8188/system_stats "HTTP/1.1 200 OK"
INFO httpx: GET http://127.0.0.1:8081/health       "HTTP/1.0 200 OK"
INFO httpx: GET http://127.0.0.1:8765/health       "HTTP/1.1 200 OK"     ← tela 每轮探活
INFO httpx: GET http://127.0.0.1:18090/health      "HTTP/1.1 200 OK"
```

4 个后端周期性探活全 200，无 ERROR/WARNING。

## 5. 未做/做不了的动作（明确边界）

| 动作 | 为什么没做 |
|------|-----------|
| `POST /v1/videos`、`POST /v1/images/generations` | 任务明令禁止触发真实渲染 |
| `POST /free` | 同上；且 scout 已核实过语义（`docs/tela-api-facts.md`） |
| `GET /api/switch?target=tela` | 会真走一次切换：当前 owner 为空、tela `vram_loaded=false` 且系统可用显存 11398 MiB < `need_free_mib` 12000，会卡到 `vram_timeout_s=91s` 后失败，且可能给 comfy 发 `/api/free` 影响用户正在跑的服务。切换逻辑由 `tests/test_tela_integration.py` 覆盖 |
| 重启 18099 | 那是用户跑了两天的进程，按纪律不 kill；命令见 §3 |

## 6. 清理（PASS）

```powershell
Stop-Process -Id 25176 -Force
netstat -ano | findstr ":18084 :18199 :18099 :8765" | findstr LISTENING
#  TCP 0.0.0.0:18099   LISTENING  18200   ← 用户旧实例，仍在
#  TCP 127.0.0.1:8765  LISTENING  4320    ← tela，仍在
```

- 只停了自己起的 PID 25176；18084 / 18199 已释放。
- 已删除临时文件：`tmp/verify-config.json`、`tmp/verify_probe.py`、`tmp/stats.json`、
  `tmp/verify.out.log`、`tmp/verify.err.log`（`tmp/__pycache__` 是既有目录，未动）。

---

## 7. FAIL 项：`tests/test_core.py` 4 条断言写死「4 类别 / 2 后端」

```powershell
python -m pytest -q
# 4 failed, 132 passed, 1 warnings
#   tests/test_core.py::test_defaults_and_validation
#   tests/test_core.py::test_status_and_metrics_shape
#   tests/test_core.py::test_build_endpoints_loopback_only
#   tests/test_core.py::test_build_endpoints_skips_disabled_category
```

`--tb=line` 的失败点（全部是**集合/列表相等**，左=实际，右=期望）：

| 位置 | 断言 | 实际 vs 期望 |
|------|------|--------------|
| `tests/test_core.py:29` | `set(cfg.backends) == {"comfy","strata"}` | `{'comfy','strata','tela'} != {'comfy','strata'}` |
| `tests/test_core.py:31` | `cfg.enabled_categories == ["llm","image","video","audio"]` | 多一个 `'tela'` |
| `tests/test_core.py:162` | `names == ["llm","image","video","audio"]` | 多一个 `'tela'` |
| `tests/test_core.py:326` | `set(build_endpoints(cfg)) == {"admin","llm","image","video","audio"}` | 多一个 `'tela'` |
| `tests/test_core.py:360` | `set(build_endpoints(cfg)) == {"admin","llm","image"}`（禁用 video/audio 后） | 多一个 `'tela'` |

根因：`tests/conftest.py:24` 的 `cfg` 夹具写的是**空配置文件**（`{}`）→ 拿到的是 `arbiter/config.py` 的
`DEFAULTS`。cfgdev 把 tela 加进了 `DEFAULTS`（backends 3 个、categories 5 个），这 5 行断言仍是加 tela
之前的快照。**与 tela 的运行时行为无关，不是集成逻辑错误**（132 条通过里含 `tests/test_tela_integration.py` 全绿）。

两种修法，交 lead 定（`tests/test_core.py` 不在任何成员的文件边界内）：

- **A（推荐）**：把上面 5 行期望值补上 tela（`{"comfy","strata","tela"}`、
  `["llm","image","video","audio","tela"]`、端点集合加 `"tela"`），顺带更新 `conftest.py:25` 的 docstring
  （「4 类别」→「5 类别」）。理由：`DEFAULTS` 自洽，空配置也能跑通；`--check` 读 `config.json` 不受影响。
- **B**：按 musicgen 的先例，把 tela 只写进 `config.json`、不进 `DEFAULTS`（这样 5 行断言原样通过）。
  代价是空配置/新装机器默认没有 tela，且 `EDITABLE` 白名单（按 `DEFAULTS` 生成）不含 `backends.tela.*`
  / `categories.tela.*`，`PUT /api/config` 就改不了 tela 的参数。

> 顺带记录一个**既有**（非本次引入）的不一致：`DEFAULTS` 里没有 `music` 类别和 `musicgen` 后端，
> 它们只存在于 `config.json`。所以「空配置」是 5 类别 3 后端，「本机 config.json」是 6 类别 4 后端。
> 本次 tela 走的是「进 DEFAULTS」这条路，与 music 的先例不同，选 A 时建议一并知会。

## 8. 复现全部验证的最小命令清单

```powershell
cd C:\path\to\gpu-arbiter

# 1) tela 存活
curl.exe -s -m 5 http://127.0.0.1:8765/health

# 2) 配置自检（应含 tela :18084 backend=tela，共 6 类别）
python -m arbiter --check

# 3) 现有 18099 是什么版本（旧进程无 tela → 需重启）
curl.exe -s http://127.0.0.1:18099/api/health
curl.exe -s http://127.0.0.1:18099/api/endpoints | findstr /C:"tela" /C:"18084"

# 4) 重启后应满足（重启命令见 §3）
curl.exe -s http://127.0.0.1:18099/api/status     | findstr /C:"tela"
curl.exe -s http://127.0.0.1:18099/api/endpoints  | findstr /C:"18084"
curl.exe -s http://127.0.0.1:18084/__arbiter/endpoints
curl.exe -s http://127.0.0.1:18084/health         # 应为 tela 的 health JSON
curl.exe -s -i http://127.0.0.1:18084/system_stats   # 404 文案来自 tela，带 tela 的 x-request-id

# 5) 测试
python -m pytest -q
```
