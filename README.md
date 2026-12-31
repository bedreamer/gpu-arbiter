# GPU Arbiter

简体中文 | [English](README.en.md)

**单卡显存互斥控制中台**：让 ComfyUI / Strata / MusicGen / Tela 共用一块 GPU —— 谁有请求谁持有显存，另一方自动卸载。

> **谁需要它**：如果你**只有一张显卡**，却同时要用 Strata（LLM）、ComfyUI（文生图 / 文生视频 / 语音）、
> Tela（视频）、MusicGen（音乐）这些**显存占用大户**，而你又**不想每次手动切应用、手动卸载显存** ——
> GPU Arbiter 就是为这个场景做的：把客户端地址指过来，剩下的「谁占显存、什么时候让出来」它自己处理。

![架构总览：客户端 → 代理口 → 调度 → 后端 → GPU](docs/diagrams/architecture.svg)

> 图 1 · 架构总览：客户端只改 `base_url` 指向对应类别的代理口，其余交给 GPU Arbiter。
> 6 个代理口（`18080` llm / `18088` image / `18081` video / `18082` audio / `18083` music / `18084` tela）
> 背后是 4 个后端进程（Strata / ComfyUI / MusicGen / Tela），共用一块 GPU。

不需要手动启停，不需要改客户端代码：把 base URL 指到虚拟口即可。

按**类别**排队：`llm` 走 Strata，`image` / `video` / `audio` 共享 ComfyUI 进程，`music` 走 MusicGen（独立进程），
`tela` 走 Tela（独立进程，`127.0.0.1:8765`），
任意时刻只有一个 `owner_category` 持有 GPU。跨后端切换要卸载对方进程（20–90 s），
同后端换类只 `POST /api/free`（5–15 s）。`18088` 仍是 gateway 的唯一出口，
所以它额外做 `class_type` 内容嗅探 + `prompt_id` 粘性，把 TTS / 视频请求分到正确的队列。

## 功能简介

**它解决什么问题**：显存只有 16 GB，多个服务同时常驻会 OOM；手工切来切去又慢又容易打断正在生成的任务。
GPU Arbiter 把「切谁、什么时候切、切之前要不要等」变成自动的：**客户端不改代码，只改 `base_url`**。

**核心概念**

| 概念 | 含义 |
| --- | --- |
| **服务（类别）** | 每个服务一个独立**代理口**（`18080` / `18088` / `18081` / `18082` / `18083` / `18084`…），客户端只改 `base_url` 指向它 |
| **占用者（owner）** | 同一时刻只有一个服务持有 GPU（不变式 `owner_backend == categories[owner].backend`） |
| **切换** | 跨后端 = 卸载对方进程（20–90 s）；同后端换类 = 只 `free()` 释放显存（5–15 s） |
| **自动卸载** | `auto_unload` 开关组（`enabled` 总闸 / `switch_cross` / `switch_same` / `idle`）+ 每类别 `idle_unload_s` |

**关键特性**

- **排队与批处理**：`max_inflight` / `max_queue` / `batch_min` / `cooldown_s` / `starvation_s`；
- **探活与健康对账**：读 `/health` 的 `loaded`，谁真占着显存就以它为准；
- **判忙**：`busy_fields` 指定后端忙 / 闲的字段（如 `queue_running,queue_pending`）；
- **忙时保护**：409 重试、在途 drain，不打断正在跑的任务；
- **可观测**：总览 KPI / 显存曲线 / 队列 / 嗅探 / 统计 / SSE 事件流；
- **接入新服务零代码**：只要 `/health` + `/unload`，在控制台「添加服务」选模板即可。

---

## 为什么需要它

16 GB 卡上，`Strata`（35B-A3B MoE，KV 常驻）与 `ComfyUI`（SDXL/Flux + 文本编码器）峰值都在 10–15 GB，
同时加载必然 OOM。两者都只在「有请求」时才需要显存，所以正确做法不是二选一，而是**按请求仲裁**。

`ComfyUI` 内部还住着三套互斥的模型：Qwen-Image（≈19 GB，靠 offload）、MiniMax H3（≈13 GB）、
IndexTTS-2.5（≈7.5 GB）。它们是**同一个进程**，没法用「卸载进程」互斥，只能靠 `/api/free`
把显存让出来。于是互斥粒度从「后端进程」细化成「类别」：

视频还有第二个家：桌面上的 **Tela**（sfumato tela v0.5.26，`http://127.0.0.1:8765`，跑 MiniMax H3 ref2va，
常驻约 8.7 GiB、峰值约 13.96 GiB）。它是独立进程、独立端口，所以单列成第 4 个后端与第 6 个类别 `tela`
（代理口 `18084`，卸载 `POST /free`）。

| 类别 | 后端 | `need_free_mib` | `max_inflight` | `max_queue` | `priority` |
| --- | --- | --- | --- | --- | --- |
| `llm` | strata | 12000 | 4 | 64 | 100 |
| `image` | comfy | 12000 | 2 | 64 | 80 |
| `video` | comfy | 12000 | 1 | 16 | 60 |
| `audio` | comfy | 8000 | 2 | 64 | 40 |
| `music` | musicgen | 9000 | 1 | 16 | 50 |
| `tela` | tela | 12000 | 1 | 16 | 55 |

| 能力 | ComfyUI 自带 | Strata 自带 | Arbiter 提供 |
| --- | --- | --- | --- |
| 释放显存 | `POST /api/free` | `POST /unload?wait=1` | 统一调用 |
| 空闲自动卸载 | ❌ | `idle_unload_s` | `idle_unload_s` + `auto_unload` 开关（见「自动卸载策略（auto_unload）」） |
| 加载前腾显存 | ❌ | `before_load` | 反向代理拦截请求 |
| 忙时保护 | ❌ | `/unload` 返回 409 | 队列判忙 + 在途计数 |
| 统一观测 | ❌ | ❌ | 控制台 / SSE / Prometheus |

## 快速开始

```powershell
git clone https://github.com/bedreamer/gpu-arbiter.git
cd arbiter
pip install -e ".[ws,fast,tray]"  # ws=ComfyUI /ws 代理，fast=pynvml 采样，tray=系统托盘

# 1) 准备配置（首次部署：copy config.example.json config.json）并校验 / 启动
python -m arbiter --check
python -m arbiter
# 2) 打开控制台 → 点「＋ 添加服务」→ 选模板（文生图 / 文生视频 / LLM / …）→ 填 name / label / base → 立即生效
start http://127.0.0.1:18099
```

`--check` 会打印每个启用类别的端口、后端、嗅探开关、并发与显存需求，以及哪些类别未启用。

> 仓库只带**脱敏示例** `config.example.json`（6 个服务的示例，`security.allow_admin_from` 只含回环地址）；
> 本地部署用的 `config.json` 不进版本库（已 gitignore）。首次部署：`copy config.example.json config.json` 再启动。
> 不想用控制台也行：照「服务管理（控制中台）」里的模板字段，直接改 `config.json` 的 `backends` / `categories`。

Windows 快捷启动：双击仓库根目录的 `start.bat` —— 自动挑解释器（`.venv` → `C:\python313` → `py -3` → `python`）、
**无窗口后台运行 + 系统托盘图标**（日志落 `logs\arbiter.out.log` / `arbiter.err.log`，不留黑框）；
想看实时日志用 `start.bat --console`（前台 + 托盘，`Ctrl+C` 或关窗口停止；`set ARBITER_NO_TRAY=1` 可关掉托盘）；
`start.bat -bg -Status` 看状态，`start.bat -bg -Stop` 停止，`start.bat --check` 只校验配置。
连 cmd 窗口那一瞬闪烁都不想看到：直接双击 `scripts\autostart.vbs`（等价，零窗口）。

开机自启（当前用户，**不需要管理员**）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1            # 安装：登录后自动启动
powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1 -Uninstall # 取消
```

装的是「启动」文件夹里一个指向 `scripts\autostart.vbs` 的快捷方式：登录后由 wscript 无窗口调用
`start-arbiter.ps1`，服务在后台跑（带托盘图标），日志落 `logs\arbiter.out.log` / `arbiter.err.log`。
想要任务计划程序版（可查状态、可设失败重试）就用**管理员**身份跑 `scripts\install-windows-task.ps1`。

客户端接入：

| 客户端 | 原来 | 改成 | 落到哪个类别 |
| --- | --- | --- | --- |
| Strata / OpenAI SDK / Claude Code | `http://127.0.0.1:8081/v1` | `http://127.0.0.1:18080/v1` | `llm` |
| ComfyUI API 脚本（出图） | `http://127.0.0.1:8188` | `http://127.0.0.1:18088` | `image`（嗅探命中可改判 audio/video） |
| ComfyUI WebUI | `8188` | `18088`（HTTP 与 `/ws` 都代理） | `image` |
| 视频生成客户端 | `8188` | `http://127.0.0.1:18081` | `video`（端口即类别，不嗅探） |
| TTS 客户端 | `8188` | `http://127.0.0.1:18082` | `audio`（端口即类别，不嗅探） |
| 音乐生成客户端 | `http://127.0.0.1:18090` | `http://127.0.0.1:18083` | `music`（端口即类别，不嗅探） |
| Tela 视频客户端 | `http://127.0.0.1:8765` | `http://127.0.0.1:18084` | `tela`（端口即类别，不嗅探） |

`comfyui-gateway` **一行代码都不用改**：它的 `comfyui.base_url` 继续指 `18088`，
Arbiter 按 `POST /prompt` 里 workflow 的 `class_type` 判它是 image / video / audio
（见下文「18088 内容嗅探与 prompt_id 粘性」）。

## 局域网访问（多台 PC 共用）

默认配置监听所有网卡（`listen.host = 0.0.0.0`），其他机器直接用本机局域网 IP：

| 用途 | 地址 |
| --- | --- |
| 控制台 | `http://192.0.2.10:18099` |
| LLM（Strata / OpenAI SDK） | `http://192.0.2.10:18080/v1` |
| Image（ComfyUI 兼容入口 + 嗅探） | `http://192.0.2.10:18088` |
| Video | `http://192.0.2.10:18081` |
| Audio | `http://192.0.2.10:18082` |
| Music（MusicGen） | `http://192.0.2.10:18083` |
| Tela（视频生成） | `http://192.0.2.10:18084` |

这些地址也可从 `GET /api/endpoints` 或控制台「访问地址」卡片直接取（只列 `enabled` 的类别）。

三步让它真正可用：

```powershell
# 1) 放行防火墙（需管理员 PowerShell）
powershell -ExecutionPolicy Bypass -File scripts\open-firewall.ps1

# 2) 启动，日志会直接打印可用地址
python -m arbiter

# 3) 其他 PC 上验证
curl.exe http://192.0.2.10:18099/api/health
```

### 访问控制（重要）

把控制面暴露到局域网后，任何能访问 `:18099` 的机器都能切后端、改配置、卸载模型。所以：

- **`security.allow_admin_from`**：管理口的来源 IP 白名单（CIDR），**默认只允许环回**。
  要局域网可用，把网段加进去，例如 `["127.0.0.1", "::1", "192.0.2.0/24"]`。
- **`security.token`**：设了就要求 `Authorization: Bearer <token>` 或 `?token=`；
  浏览器首次访问会弹框输入，令牌存在 `localStorage`。生成一个：
  ```powershell
  python -c "import secrets;print(secrets.token_urlsafe(32))"
  ```
- **`security.trusted_hosts`**：防 DNS rebinding，填了之后只接受这些 Host 头（支持 `*.example.com`）。
- **代理口（18080/18081/18082/18083/18084/18088）不做 IP/令牌限制** —— 它们面向 ComfyUI / Strata 客户端，只做 Host 校验。
  要限制谁能调用模型，请在这些端口前面再套一层带鉴权的反向代理。

只想本机用？把 `listen.host` 与 `listen.admin_host` 改回 `127.0.0.1`；
或保留 `host: 0.0.0.0`、只把 `admin_host` 设成 `127.0.0.1`（代理对外、控制台只在本机）。

## 系统托盘

`python -m arbiter --tray` 会在 Windows 托盘放一个图标（`scripts\start-arbiter.ps1`、`start.bat`
双击、开机自启三条路径都带 `--tray`；`start.bat --console` 不想带托盘时先 `set ARBITER_NO_TRAY=1`）：

| 操作 | 行为 |
| --- | --- |
| 单击图标 | 打开控制台（默认菜单项） |
| 右键 → 复制地址 | 把控制台 URL 放进剪贴板并弹通知 |
| 右键 → 状态行 | 实时显示 `占用 audio · 空闲 952 MiB · 切换 3 成功 / 0 失败`（占用者是类别名，5s 刷新） |
| 右键 → 退出 | 停 HTTP 监听（`should_exit`）、flush 统计后退出 |

要点：

- 图标是 Pillow **现场绘制**的（深色圆角 + 三根青色显存条），不需要外部 png；
- 依赖可选：`pip install -e ".[tray]"`。没装 pystray 时 `--tray` 打一条警告并降级为前台运行，网关功能不受影响；
- 线程模型：pystray 需要窗口消息循环，所以它占主线程，HTTP 服务跑在后台线程；
  退出时通过 `threading.Event` 通知服务线程收尾，再 join；
- 验证托盘真的注册了（无 GUI 环境排查用）：进程的窗口类名会是 `<icon-name><pid>SystemTrayIcon`，
  可用 `Get-Process -Id <pid>` 看线程数（应 ≥ 3：主线程消息循环 + HTTP + tooltip 刷新）。

## 控制中台

`http://127.0.0.1:18099` —— 深/浅双主题的单页控制台，零前端构建、无 CDN 依赖（内网可用）。

**布局**：左侧**侧边栏**（品牌 + 9 个视图导航 + 底部 `多类别排队`），右侧**顶栏**（当前视图标题 / 副标题、
控制台地址、连接状态 `live`、`uptime`、**主题**按钮、**刷新**按钮）+ 视图区。

**路由用 hash**：`#/overview` / `#/services` / `#/queues` / `#/stats` / `#/config` / `#/events`
（无 hash 或未知 hash 回落 `#/overview`）—— 刷新页面停在当前视图，也可以直接收藏/分享带 hash 的地址。
**主题**：顶栏「主题」按钮在深色 / 浅色之间切换，存在 `localStorage['arbiter.theme']`（缺省 dark）。

9 个视图（导航项文字与 `index.html` 的 `data-view` 一一对应）：

| 视图 | hash | 放什么 |
| --- | --- | --- |
| **总览** | `#/overview` | KPI 6 张（当前占用者 = 类别 + 后端，如 `audio (comfy)`；空闲显存 + 阈值条；队列总长；在途请求 / WS 连接；累计调用 / 切换；平均切换耗时）、显存曲线（已用/空闲双线 + 每个类别一条 `need_free_mib` 阈值虚线，最近 3 分钟）、控制（每个类别一个「切到此类别」按钮 + 全部卸载，带执行结果回显）、**类别卡片**（按配置渲染，张数 = 你添加的服务数；0 个服务时显示「还没有服务」引导卡 + 大按钮「＋ 添加服务」；每张有端口、健康灯、in-flight / `max_inflight`、队列深度、队头等待、`need_free_mib`、优先级，以及「切到此类别」/「编辑」/「删除」（删除二次确认）） |
| **服务** | `#/services` | 「＋ 添加服务」按钮与向导（7 个模板，详见「服务管理（控制中台）」）、**后端进程**（折叠：base、健康灯、延迟、所需空闲显存、卸载方式、最近探活）、**后端服务器地址**（按 `backends` 配置逐组渲染，直接改 `label` / `base` / `ws` / `health_path` / `busy_path` / `free_path` / `unload_path`，保存即生效；`busy_fields` / `unload_body` / `free_body` 走 `config.json` 或 `PUT /api/config`）、**访问地址**（按类别逐条列出本机与局域网 URL） |
| **队列** | `#/queues` | 队列面板（每类一行：等待数、最长等待、最近 10 次批大小）、嗅探日志（最近 20 条 `prompt_id -> 类别` 判定及依据 `port` / `sniff` / `sticky`；`detect.enabled=false` 时显示「已关闭」） |
| **统计** | `#/stats` | 调用统计（按类别：总调用 / 成功 / 4xx / 5xx / 被拒 / 成功率 / 平均与最大延迟）、切换统计（总数、成功、失败、平均与最慢耗时，按类别方向与同/跨后端分解）、切换历史（时间、方向 `llm -> audio`、耗时、失败原因，标注「同后端」/「跨后端」）、清零统计 |
| **显存** | `#/vram` | GPU 概览（型号 / 驱动 / 已用 / 空闲 / 总量 / 利用率 / 温度 / 风扇 / 功耗）+ 进程表（PID / 类型 / 进程 / 显存，来自 `nvidia-smi`）；Windows WDDM 下单进程显存为 N/A |
| **配置** | `#/config` | 参数表单：类别级 `need_free_mib` / `max_inflight` / `max_queue` / `priority`、`idle_unload_s`（每个类别一个「空闲卸载 (s)」输入，0 = 关闭）、自动卸载 4 个开关 + 每类别覆盖（`auto_unload.enabled` / `switch_cross` / `switch_same` / `idle` 与 `categories.<类别>` 的 3 个场景覆盖）、四类超时与 `batch_min` / `batch_window_s` / `cooldown_s` / `starvation_s`，保存即写回 `config.json` |
| **事件** | `#/events` | 事件流：SSE 实时推送切换 / 卸载 / 排队 / 批处理 / 嗅探 / 配置变更，可清空 |
| **文档** | `#/docs` | 接入指南：GPU Arbiter 是什么（概念 + 关键特性）、它是怎么工作的（3 张内联 SVG 示意图：架构总览 / 一次跨后端切换 7 步 / 占用者状态机）、接入 agent（对照表 + curl / OpenAI SDK / 环境变量） |
| **关于** | `#/about` | 项目与版本（`/api/health` 实时取）、运行时长、许可 MIT、联系方式与项目地址 |

> 旧版「一页堆全部区块」已拆成上面 9 个视图；原有功能与 DOM id 全部保留（只是搬到对应视图里）。
> 0 个服务时进页面会弹**引导层**（`#onboarding`）帮你建第一个服务；点「先看看控制台」或按 ESC 后记在 `localStorage['arbiter.onboarding.dismissed']`，不再自动弹。

界面截图见 [`docs/screenshots/`](docs/screenshots/)（`01-overview` … `07-about`，对应 9 个视图中的 7 个）。

### 统计口径

统计维度是**类别**（不是后端）：同后端的 `image` / `audio` 各算各的，否则「切换太频繁」这类
问题永远看不出来。

**只有真实生成请求才统计、才参与仲裁**（`arbiter/api.py` 的 `GENERATE_PATHS` 白名单）：

| 后端 | 算作生成请求的路径 |
| --- | --- |
| `comfy`（image / video / audio） | `POST /prompt`、`POST /api/prompt`（ComfyUI 新版前端前缀） |
| `strata`（llm） | `POST /v1/chat/completions`、`/v1/completions`、`/v1/responses`、`/v1/messages`、`/v1/embeddings` |
| `musicgen`（music） | `POST /v1/audio/generations` |
| `tela`（tela） | `POST /v1/videos`、`POST /v1/images/generations` |

其余请求（`/system_stats`、`/queue`、`/history`、`/view`、`/object_info`、`/v1/models`、`/health`）
只读状态：**不排队、不占 in-flight、不触发切换、不计数**。否则 3s 一次的探针会把面板刷成虚假高值，
还会把 GPU 从正在生成的类别抢走。

| 指标 | 含义 |
| --- | --- |
| `requests.<category>.total` | 落到该类别的**生成请求**数（含被拒） |
| `ok` | 2xx / 3xx |
| `client_error` | 4xx（客户端参数、鉴权、路径不对） |
| `server_error` | 5xx 或连接失败（后端没起、超时） |
| `rejected` | 没打到后端：切换失败、排队超时、队列满、等显存超时 |
| `latency_ms_avg/max` | 端到端耗时（含切换摊销到本次请求的部分） |
| `switches.by_pair` | 按类别方向累计：`image->audio`、`llm->image` … |
| `switches.by_kind` | 按切换类型累计：`cross`（跨后端，卸进程）/ `same`（同后端换类，只 free） |

累计值落盘到与 `config.json` 同目录的 `stats.json`（已 gitignore）：变更后最多 30s 写入一次，
正常退出再 flush 一次；**强杀（taskkill /F）可能丢失最后 <30s 的计数**。
文件里带 `version: 2`（v1 是按后端键的旧格式），升级后旧的按后端维度的计数会被丢弃，不会污染新报表。
控制台「清零统计」或 `POST /api/stats/reset` 可重置（`since` 同时重置）。

### HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 全量快照（owner_category / owner_backend / categories / detect / inflight / vram / metrics / backends / history / config）；`backends[].last_probe` 带 `ok` / `loaded` / `model` / `at` |
| GET | `/api/events` | SSE 事件流（`switch_start` / `switch_done` / `switch_failed` / `idle_unload` / `queue_enqueue` / `queue_dequeue` / `batch_start` / `batch_done` / `detect` / `queue_clear` / `config` / `stats_reset`） |
| GET | `/api/endpoints` | 可访问 URL：扁平键 `{"admin": [...], "llm": [...], ...}`（只含 enabled 类别）+ `categories` 结构（label / backend / port / sniff / urls） |
| GET | `/__arbiter/endpoints`（**每个代理口**） | 与上一行同内容的地址清单，**不需要控制台令牌**；应用直接问自己连着的那个口就能拿到全部类别地址 |
| GET | `/api/queues` | 各类队列快照：等待数、队头等待、已放行数、最近 10 次批大小 |
| POST | `/api/queues/clear?category=` | 清空某类队列，拒绝全部等待者（返回 `rejected` 数量） |
| POST | `/api/switch?target=llm\|image\|video\|audio\|music\|tela\|none` | 主动切换；兼容旧值 `comfy`→`image`、`strata`→`llm`；失败返回 503 + `Retry-After` |
| POST | `/api/unload` | 等价 `target=none`（全部卸载） |
| POST | `/api/probe?backend=` | 立即探活（维度仍是后端：`comfy` / `strata` / `musicgen` / `tela`） |
| GET | `/api/service-templates` | `{"templates":[...]}`：7 个服务模板（id / label / hint / backend / category） |
| GET | `/api/services` | 服务列表（name / label / port / base / 协议字段 / priority / need_free_mib / max_inflight / max_queue / sniff / enabled / owner / healthy / urls） |
| POST | `/api/services` | 新建服务（模板 + 字段，热生效，见「服务管理（控制中台）」） |
| PATCH | `/api/services/{name}` | 编辑服务（走 `cfg.patch` 热生效） |
| DELETE | `/api/services/{name}` | 删除服务（若是 owner 先卸载 → 停代理口 → 删配置） |
| GET/PUT | `/api/config` | 读取 / 热更新配置（白名单键） |
| GET | `/api/stats` | 调用/切换累计统计（按类别，含派生平均值、成功率） |
| POST | `/api/stats/reset` | 清零统计 |
| GET | `/api/history?limit=` | 切换历史（`from` / `to` 是类别名，带 `kind` = cross / same） |
| GET | `/api/vram` | 显存占用：`{ok, gpu, detail, processes, per_process_memory, ts}`；`detail` 来自 `nvidia-smi --query-gpu`（型号 / 驱动 / 已用 / 空闲 / 总量 / 利用率 / 温度 / 风扇 / 功耗），`processes` 是 `nvidia-smi` 进程表（PID / 类型 / 进程 / 显存）；Windows WDDM 下 `per_process_memory=false`（单进程显存 N/A） |
| GET | `/api/metrics` | Prometheus 文本指标 |
| GET | `/api/docs` | OpenAPI 交互文档 |

`/api/metrics` 关键指标：

| 指标 | 说明 |
| --- | --- |
| `arbiter_vram_free_mib` / `arbiter_vram_used_mib` | 当前 GPU 显存 |
| `arbiter_owner{backend}` | 当前持有 GPU 的后端（1 = 持有，v0.2 语义保留） |
| `arbiter_owner_category{category}` | 当前持有 GPU 的类别（1 = 持有） |
| `arbiter_category_inflight{category}` | 各类别在途请求数 |
| `arbiter_category_queue_len{category}` | 各类别等待队列长度 |
| `arbiter_category_queue_wait_seconds{category}` | 各类别队头等待时长 |
| `arbiter_category_requests_total{category,outcome}` | 按类别与结果的调用次数（outcome = ok / client_error / server_error / rejected） |
| `arbiter_detect_total{category,source}` | 类别判定次数（source = port / sniff / sticky；嗅探未命中回退默认类别时记 `port`） |
| `arbiter_batch_size{category}` | 最近一次切换放行的请求数（调 `batch_min` 用） |
| `arbiter_requests_total` / `arbiter_rejected_total` | 进程内累计放行 / 拒绝数（旧维度保留） |
| `arbiter_switches_total` / `arbiter_switch_failures_total` / `arbiter_switch_seconds_total` | 累计切换计数（旧维度保留） |
| `arbiter_switch_count_total{from,to,result}` | 按类别方向与结果累计 |
| `arbiter_switch_kind_total{kind,result}` | 按 `cross` / `same` 累计 |
| `arbiter_switch_seconds_avg` | 平均切换耗时 |
| `arbiter_uptime_seconds` | 进程运行时长 |

> 按标签组合逐条输出的 counter（`arbiter_detect_total` / `arbiter_switch_count_total` /
> `arbiter_category_requests_total`）在对应事件发生前不会出现，而不是先输出 0 ——
> 告警别写成「指标不存在就报错」。

### 应用侧地址发现（推荐做法）

应用不需要硬编码端口。连上任意一个代理口后问一句就行：

```bash
curl http://127.0.0.1:18088/__arbiter/endpoints
```

```jsonc
{
  "admin": ["http://127.0.0.1:18099", "http://192.0.2.11:18099"],
  "llm":   ["http://127.0.0.1:18080", "http://192.0.2.11:18080"],
  "image": ["http://127.0.0.1:18088", "http://192.0.2.11:18088"],
  "video": ["http://127.0.0.1:18081", "http://192.0.2.11:18081"],
  "audio": ["http://127.0.0.1:18082", "http://192.0.2.11:18082"],
  "categories": {
    "llm":   {"label": "LLM", "backend": "strata", "port": 18080, "sniff": false, "urls": [...]},
    "image": {"label": "图像生成", "backend": "comfy", "port": 18088, "sniff": true, "urls": [...]}
  }
}
```

每个代理口的答案一致（都是全量类别），所以客户端只知道自己连的那个口也能发现全部入口。
控制台的 `/api/endpoints` 返回同一份结构，但它受 `security.allow_admin_from` / `token` 约束。

### `loaded`：后端到底占不占显存

Strata 的 `/health` 永远回 `200`，真正说明状态的是 body 里的 `loaded`：

```json
{"status": "ok", "model": "qwen4-35b-a3b-ud-iq3_xxs", "loaded": false, "service": "strata"}
```

- `loaded: false` = 模型没加载，**显存其实是空的**（此时切走它不需要真等 20–90s）。
- Arbiter 每 10s 探活一次（`_monitor_loop`），把 `loaded` / `model` / `at` 写进
  `status.backends[].last_probe`，控制台「后端进程」区的「模型」一行就是它；
- 启动时与每轮探活后都会对账：**`owner_category` 为空但某后端自报 `loaded: true`**
  （比如你在 Arbiter 之外直接让 Strata 加载了模型）→ 直接认领为该类别的占用者，
  并发一条 `owner_adopt` 事件。反向（已占用但 `loaded: false`）**不自动释放**，
  避免手动切过去还没发请求时占用者被对账循环丢掉。

- **tela 的 `loaded` 叫 `vram_loaded`**：`/health` 回 `vram_loaded: true/false`（是否常驻显存）。
  `Service.probe()` 在 body 缺 `loaded` 时回退读它，其余语义同上（认领/对账逻辑一致）；
  它的 `busy_fields` 是 `jobs_in_progress` 与 `jobs_queued`（`busy_path` 留空 → 复用 `health_path`，见下文「两种切换」）。

## 服务管理（控制中台）

控制中台从**空**开始：`config.json` 可以是 **0 个服务**（`backends` / `categories` / `listen.categories` 全为 `{}`），
进程照常起 admin 口（18099），只是没有代理口；`/api/status` 的 `categories` 是空数组。
控制台显示「还没有服务」引导卡 + 大按钮「＋ 添加服务」——点开向导选模板、填 `name` / `label` / `base` 就能创建，
**立即生效**（不用重启）。

> 仓库只带脱敏示例 `config.example.json`；本地 `config.json` 已 gitignore。
> 首次部署 `copy config.example.json config.json` 后重启即可。

### 添加向导的 7 个模板

`GET /api/service-templates` 返回 `{"templates":[...]}`：7 个模板（`id` / `label` / `hint` / `backend` / `category`）：

| 模板 id | 名称 | 协议（探活 / 判忙 / 卸载） | category 默认（priority / need_free_mib / max_inflight / max_queue / sniff） |
| --- | --- | --- | --- |
| `text2image` | 文生图 | ComfyUI 协议：`/system_stats` + `/api/queue` + `/api/free` | 80 / 12000 / 2 / 64 / true |
| `text2video` | 文生视频 | 同文生图 | 60 / 12000 / 1 / 16 / false |
| `llm` | LLM | `/health` + `/unload?wait=1`，不判忙 | 100 / 12000 / 4 / 64 / false |
| `tts` | 语音合成 | 同文生图 | 40 / 8000 / 2 / 64 / false |
| `music` | 音乐生成 | `/health` + `/unload?wait=1`，不判忙 | 50 / 9000 / 1 / 16 / false |
| `tela` | Tela 视频 | `/health` 的 `jobs_in_progress` / `jobs_queued` 判忙 + `/free` | 55 / 12000 / 1 / 16 / false |
| `generic` | 通用服务 | `/health` + `/unload`，不判忙 | 50 / 8000 / 1 / 16 / false |

各模板的 `backend` 字段（未列出的字段用默认：`unload_body={}`、`free_body={}`、`free_path=""`、`busy_path=""`）：

| 模板 | `health_path` | `unload_path` | `unload_body` | `busy_path` | `busy_fields` | `free_path` | `free_body` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `text2image` / `text2video` / `tts` | `/system_stats` | `/api/free` | `{"unload_models": true, "free_memory": true}` | `/api/queue` | `["queue_running","queue_pending","running","pending"]` | `/api/free` | `{"unload_models": true, "free_memory": true}` |
| `llm` / `music` | `/health` | `/unload?wait=1` | `{}` | `""` | `[]` | `""` | `{}` |
| `tela` | `/health` | `/free` | `{}` | `""` | `["jobs_in_progress","jobs_queued"]` | `""` | `{}` |
| `generic` | `/health` | `/unload` | `{}` | `""` | `[]` | `""` | `{}` |

### 服务管理 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/service-templates` | `{"templates":[...]}`：7 个模板（`id` / `label` / `hint` / `backend` / `category`） |
| GET | `/api/services` | `{"services":[{name,label,port,base,health_path,unload_path,busy_fields,free_path,priority,need_free_mib,max_inflight,max_queue,sniff,enabled,owner,healthy,urls}]}` |
| POST | `/api/services` | 新建服务（见下），200 → `{"ok":true,"service":{...}}` |
| PATCH | `/api/services/{name}` | 改 `label` / `priority` / `need_free_mib` / `max_inflight` / `max_queue` / `base` / 路径与协议字段（走 `cfg.patch` 热生效）；200 → `{"ok":true,"service":{...}}`；不存在 404 |
| DELETE | `/api/services/{name}` | 删服务，200 → `{"ok":true,"name":...}`；不存在 404 |

`POST /api/services` 的 body：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `name` | 是 | 服务名，`^[a-z][a-z0-9_-]{1,31}$`；不能与现有重名（409），不能是 `none`（400） |
| `label` | 否 | 显示名（类别 label）；缺省 = 模板的 label，没给模板则用 `name` |
| `template` | 否 | 模板 id：`text2image` / `text2video` / `llm` / `tts` / `music` / `tela` / `generic`；给了就取它的 `backend` / `category` 默认值 |
| `base` | 是 | 服务地址，`http(s)://` 开头 |
| `port` | 否 | 代理口；不给就自动分配 |
| `priority` / `need_free_mib` / `max_inflight` / `max_queue` / `sniff` | 否 | 类别级字段，缺省取模板 |
| `health_path` / `unload_path` / `unload_body` / `busy_path` / `busy_fields` / `free_path` / `free_body` | 否 | 服务协议字段，缺省取模板；模板没有的用默认（`health_path=/health`、`unload_path=/unload`、`busy_fields=[]`、`unload_body={}`、`free_body={}`、`free_path=""`、`busy_path=""`） |

示例（只填必填项，其余全取 `generic` 模板）：

```json
{
  "name": "foo",
  "label": "Foo 生成",
  "template": "generic",
  "base": "http://127.0.0.1:9999"
}
```

一次写入三处并**热生效**：`backends.<name>`、`categories.<name>`（`{backend: name, label, priority, need_free_mib,
max_inflight, max_queue, sniff, enabled: true}`）、`listen.categories.<name> = port`；随后起代理口、给 Arbiter 加队列 / 后端，
**不用重启**。

**端口自动分配**：`port` 不给时从 **18080** 起，找第一个既不在 `listen.categories` 现有值里、也不等于 `listen.admin` 的端口
（上限 18199）；显式给的 `port` 与其它类别 / admin 冲突 → 409。

**删除**：`DELETE /api/services/{name}` —— 若该服务当前是 owner（正持有 GPU）先 `unload_all()`（卸载 + 释放占用者），
再停掉它的代理口、从 `config.json` 与运行期 Arbiter 里删掉（端口随之释放）；服务不存在 → 404。
删除时顺带清掉 `auto_unload.categories.<name>` 覆盖；`detect.default_category` 若指向被删类别会自动改指其它类别。

创建 / 编辑 / 删除后 SSE 会推 `service_added` / `service_updated` / `service_removed` 事件。
出错时回 400 / 404 / 409 + `{"error": "..."}`。

## 工作原理

![占用者状态机：空闲 → 服务中 → 排空 → 释放 → 等显存 → 探活 → 回到服务中](docs/diagrams/owner-state-machine.svg)

> 图 2 · 占用者状态机：同一时刻只有一个 owner 持有 GPU；探活通过才回到「服务中」，空闲超过 `idle_unload_s` 回到「空闲」。

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Acquiring: 请求到达（category = X）
    Acquiring --> Serving: owner_category == X
    Acquiring --> Draining: 需要切换
    Draining --> Releasing: 在途归零 + ComfyUI 队列空
    Releasing --> WaitingVRAM: /unload（跨后端）或 /api/free（同后端）
    WaitingVRAM --> Probing: free >= categories[X].need_free_mib
    Probing --> Serving: 健康检查通过
    Serving --> Serving: 同类请求且未超 max_inflight
    Serving --> Draining: 异类请求
    Serving --> Idle: 空闲超过 idle_unload_s
```

五条不变式（`arbiter/core.py` 顶部注释同步维护）：

1. 同一时刻只有一个 `owner_category`，且不变式 `owner_backend == categories[owner_category].backend`；
2. 在途请求数 > 0 时绝不卸载该后端（先 drain，超时则 503，而不是打断生成）；
3. 卸载动作幂等，且后端没起时视为已让出（不阻塞切换）；
4. 所有等待都有上限 —— 超时抛 `503 + Retry-After`，客户端重试即可，绝不无限挂起；
5. 只有一个调度协程决定「下一个谁上 GPU」（单写者），避免并发切换互相打断。

**ComfyUI 的关键细节**：`POST /prompt` 立即返回、任务在后台执行，所以不能只看 HTTP 请求数。
Arbiter 会轮询 `GET /api/queue`（`busy_fields`），直到 `queue_running` 与 `queue_pending` 都为空才发 `/api/free`，
否则会打断正在采样的图。

**Strata 的关键细节**：`POST /unload?wait=1` 在有请求时返回 **409**。Arbiter 把它当作「还没空」，
重试到 `drain_timeout_s` 为止 —— 生成中的长回答不会被截断。

> 这些差异全是**配置字段**（`busy_fields` / `unload_path` / `free_path` / `unload_body`）表达的，代码里没有
> 按后端名字的分支 —— 任何服务只要提供 `/health` + `/unload`（或它自己配的路径）行为一致，见「接入一个新服务（服务协议）」。

**跨后端 drain 的粒度**：按**后端**汇总在途数（`backend_inflight`），不是只看单个类别 ——
同后端下 `image` 与 `audio` 虽不同类，但共用一个进程，卸载前必须两边都空。

### 两种切换

![一次跨后端切换的 7 步：请求到达代理口 → 判定类别 → 排队 → drain → 卸载对方 → 等显存 → 探活后转发](docs/diagrams/switch-flow.svg)

> 图 3 · 一次跨后端切换（7 步）：从请求到达代理口，到探活通过后转发给后端。

| 类型 | 何时 | 动作 | 实测代价 | 统计 |
| --- | --- | --- | --- | --- |
| **跨后端** | `llm` ↔ `image`/`video`/`audio` | 卸载对方服务（`drain` → `POST unload_path`，如 `/unload?wait=1` / `/api/free`）→ 等显存 → 探活 | 20–90 s | `kind=cross` |
| **同后端换类** | `image` ↔ `video` ↔ `audio` | 轻量释放（`drain` → `POST free_path`，没配 `free_path` 就退化成 `unload_path`）→ 等显存 → 探活，**不碰进程** | 5–15 s | `kind=same` |

动作完全由 `backends.<name>` 的服务协议字段决定（`health_path` / `unload_path` / `unload_body` / `busy_path` /
`busy_fields` / `free_path` / `free_body`，见「接入一个新服务（服务协议）」）—— 代码里没有按后端名字的分支。

`tela` 是独立进程（`127.0.0.1:8765`）：它与任何其它类别都是**跨后端**切换 —— 先 drain
（`busy_fields` = `jobs_in_progress` / `jobs_queued`，`busy_path` 留空 → 读 `/health`），再 `POST /free`（body `{}`）。

同后端换类的完整序列（以 `comfy` 的配置为例；其它服务按各自的 `busy_fields` / `free_path` / `free_body` / `health_path`）：

1. 等 `owner_category` 的在途请求归零（`drain_timeout_s`）；
2. 等对方队列空（`busy_fields` 任一非空即忙；comfy 是 `/api/queue` 的 running + pending 都为 0）；
3. `POST {base}{free_path}`（body = `free_body`；comfy 是 `/api/free` + `{"unload_models": true, "free_memory": true}`）；
4. 轮询显存直到 free ≥ `categories[target].need_free_mib`（`vram_timeout_s`）；
5. `GET {base}{health_path}` 探活（comfy 是 `/system_stats`）；
6. `owner_category = target`。

第 2 步不能省：`POST /prompt` 立即返回、任务在后台跑，只看 HTTP 在途数会打断正在采样的图。

### 自动卸载策略（auto_unload）

「要不要自动卸载显存」由顶级配置节 `auto_unload` 统一管理（旧配置没有这个键时各场景默认开启，向后兼容）。
4 个开关 + 每类别覆盖：

| 键 | 场景 | 关掉后的行为 |
| --- | --- | --- |
| `enabled` | 总闸 | 为 `false` 时**所有**自动卸载场景一律视为关闭 |
| `switch_cross` | 跨后端切换：卸载对方后端进程（`_release_backend`） | 不卸对方进程，直接等显存 |
| `switch_same` | 同后端换类：`free()` 只释放显存 | 不发 `/api/free`，直接等显存 |
| `idle` | 空闲自动卸载（配合 `idle_unload_s`） | 空闲超过阈值也不卸；`idle_unload_s=0` 仍然关闭 |

判定优先级（`arbiter/config.py` 的 `scene_enabled(cfg_data, scene, category)`，唯一实现）：

1. `auto_unload` 缺失（旧配置）→ `True`（向后兼容）；
2. `auto_unload.enabled == false` → `False`（总闸，一票否决）；
3. 给了 `category` 且 `auto_unload.categories[category]` 显式写了该 `scene` → 用类别的值；
4. 否则用 `auto_unload.<scene>`（缺省 `True`）。

即：**`enabled` 总闸 > 类别覆盖 > 全局场景开关** —— 总闸是否决项，类别覆盖翻不了它。
`Config.auto_unload_enabled(scene, category=None)` 是它的门面方法。

每类别覆盖只写要覆盖的场景，缺省继承全局：

```jsonc
"auto_unload": {
  "enabled": true,          // 总闸：false ⇒ 所有自动卸载场景关闭
  "switch_cross": true,     // 跨后端切换：卸载对方进程
  "switch_same": true,      // 同后端换类：只 free() 释放显存
  "idle": true,             // 空闲自动卸载（配合 idle_unload_s；0 仍关闭）
  "categories": {           // 按类别覆盖（键必须是 categories 里已有的类别名）
    "video": { "idle": false }   // 例：video 不做空闲卸载，其余继承全局
  }
}
```

- `categories` 的键必须是 `data["categories"]` 里已有的类别名；值里只认 `switch_cross` / `switch_same` / `idle`，
  且必须是 bool（0/1、字符串会被 `Config.validate()` 拒）。
- 开关只管「自动」路径：**手动 `POST /api/unload`（`unload_all()`）永远执行，不受 `auto_unload` 影响**。
- 关掉开关只是跳过卸载动作本身，**不绕过显存门槛**：跨后端跳过卸载后仍然 `_set_owner(None)` + `await _wait_vram(target)`；
  同后端跳过 `free()` 后仍然 `await _wait_vram(target)`。显存不够就等 `vram_timeout_s` 后 503 —— 这是预期。
- **`before_load`（加载前腾显存）不在管辖范围**：它是 Strata 侧的原生钩子（`strata-<model>.json` 里的
  `before_load` 命令，调 `scripts/free_comfy.ps1`），由 Strata 自己调用，arbiter 代码里没有对应实现，
  **未纳入 `auto_unload`**（见「与 Strata 原生能力叠加」）。

### 排队与调度

每类一个队列（`CategoryQueue`），`max_inflight` 控并发、`max_queue` 控堆积。
调度器 `pick_candidate()` 的判定顺序（`arbiter/core.py`）：

1. **冷却**：距上次切换 < `cooldown_s` 不切，除非候选优先级更高；
2. **攒批**：某类队列长度 ≥ `batch_min` → 选它（切换代价被整批摊薄）；
3. **等超窗口**：某类队头等待 ≥ `batch_window_s` → 选它（长尾不被无限推后）；
4. **防饿死**：任何队列等超 `starvation_s` → 强制上；
5. **优先级**：以上都不满足时选 `priority` 最高的非空队列。

背压：超 `max_queue` 立即 `429 + Retry-After: 5`；队头等超 `queue_timeout_s` 抛 `503 + Retry-After: 15`。

### 18088 内容嗅探与 prompt_id 粘性

`18088` 既是 image 的显式入口，也是 gateway 的唯一出口，所以它必须自己分辨 image / video / audio：

- 只对 `POST /prompt`（`content-type` 含 `json`）生效，读 workflow 里每个节点的 `class_type`，
  按 `detect.rules` 逐类**前缀匹配**（大小写不敏感，`audio` 先于 `video`）；
- 命中即判为该类别（`source=sniff`），都没命中回退 `detect.default_category`（默认 `image`，`source=port`）；
- 解析失败 / 非 JSON / 空 body **绝不拒绝请求**，直接回退端口默认类别；
- `/prompt` 返回 2xx 后把 `prompt_id -> 类别` 写进粘性表（TTL `detect.sticky_ttl_s`，LRU `detect.sticky_max`），
  后续 `/history/{id}` 与 `/view?filename=` 按 id 命中（`source=sticky`），避免轮询把正在跑的 audio 任务
  误判成 image 而多付一次 5–15 s 切换；
- `18081` / `18082` 是显式入口，**不做嗅探**：端口即类别，零歧义。

关闭嗅探：`detect.enabled=false`（全局）或把某类 `categories.<c>.sniff` 置 false（逐端口）。

### 与 gateway 的零改动契约

| gateway 行为 | Arbiter 依赖点 |
| --- | --- |
| `comfyui.base_url = http://127.0.0.1:18088` | 18088 必须是兼容入口且带嗅探 |
| 提交 `POST /prompt`，body 是 API-format workflow | 嗅探读 `class_type` |
| 轮询 `GET /history/{prompt_id}` | 粘性表按 prompt_id 命中 |
| 取文件 `GET /view?filename=&subfolder=&type=` | 粘性表按 filename / stem 命中（可选） |
| 音频模板用 `IndexTTSEngineNode` + `SaveAudio` | 嗅探规则必须包含这两个节点名 |

## 配置参考

> 仓库带的是脱敏示例 `config.example.json`（6 个服务）；本地 `config.json` 已 gitignore。
> 想要空中台：把 `backends` / `categories` / `listen.categories` 写成 `{}`，或用控制台删完所有服务。
> 下面是一份**填满 6 个模板服务**的完整示例，可照抄或对照。

```jsonc
{
  "listen":  {
    "host": "127.0.0.1",
    "admin_host": "",                          // 留空 = 跟 host
    "admin": 18099,
    "categories": { "llm": 18080, "image": 18088, "video": 18081, "audio": 18082,
                    "music": 18083, "tela": 18084 },
    "comfy": 18088,                            // v0.2 别名：缺 categories 时据此推导 image 端口
    "strata": 18080                            // 同上，推导 llm 端口
  },
  "categories": {
    "llm":   { "backend": "strata", "label": "LLM",      "priority": 100,
               "need_free_mib": 12000, "max_inflight": 4, "max_queue": 64,
               "sniff": false, "enabled": true },
    "image": { "backend": "comfy",  "label": "图像生成", "priority": 80,
               "need_free_mib": 12000, "max_inflight": 2, "max_queue": 64,
               "sniff": true,  "enabled": true },   // 只有 18088 默认开嗅探
    "video": { "backend": "comfy",  "label": "视频生成", "priority": 60,
               "need_free_mib": 12000, "max_inflight": 1, "max_queue": 16,
               "sniff": false, "enabled": true },
    "audio": { "backend": "comfy",  "label": "语音合成", "priority": 40,
               "need_free_mib": 8000,  "max_inflight": 2, "max_queue": 64,
               "sniff": false, "enabled": true },
    "music": { "backend": "musicgen", "label": "音乐生成", "priority": 50,
               "need_free_mib": 9000,  "max_inflight": 1, "max_queue": 16,
               "sniff": false, "enabled": true },
    "tela":  { "backend": "tela",   "label": "Tela 视频", "priority": 55,
               "need_free_mib": 12000, "max_inflight": 1, "max_queue": 16,
               "sniff": false, "enabled": true }
  },
  "detect": {
    "enabled": true,                 // 全局开关；与 categories.<c>.sniff 同时为真才嗅探
    "default_category": "image",     // 嗅探不出时的回退类别（必须是已知类别）
    "sticky_ttl_s": 600,             // prompt_id -> 类别的粘性 TTL
    "sticky_max": 512,               // 粘性表容量（LRU）
    "rules": {                       // 按插入顺序匹配（audio 先），节点名前缀、大小写不敏感
      "audio": ["IndexTTSEngineNode", "UnifiedTTSTextNode", "CosyVoiceEngineNode",
                "Qwen3TTSEngineNode", "F5TTSEngineNode", "SaveAudio"],
      "video": ["MiniMaxH3", "LTXVScheduler", "WanVideo", "SVD", "SaveVideo"]
    }
  },
  "backends": {
    "comfy": {
      "label": "ComfyUI",
      "base": "http://127.0.0.1:8188",      // 真实后端
      "ws": "ws://127.0.0.1:8188",          // WebUI 进度通道
      "health_path": "/system_stats",       // 探活：GET {base}{health_path}
      "busy_path": "/api/queue",            // 判忙：GET {base}{busy_path}
      "busy_fields": ["queue_running", "queue_pending", "running", "pending"],   // 任一非空/非 0/True 即忙
      "unload_path": "/api/free",           // 卸载：POST {base}{unload_path}
      "unload_body": { "unload_models": true, "free_memory": true },   // 卸载 POST 的 JSON body
      "free_path": "/api/free",             // 轻量释放（同后端换类）：POST {base}{free_path}
      "free_body": { "unload_models": true, "free_memory": true },
      "need_free_mib": 12000,               // 切到它之前要求的空闲显存（旧字段，按类别标定）
      "gpu": 0
    },
    "strata": {
      "label": "Strata",
      "base": "http://127.0.0.1:8081",
      "health_path": "/health",
      "unload_path": "/unload?wait=1",
      "unload_body": {},
      "busy_fields": [],                     // 不判忙（忙时靠 409 重试到 deadline）
      "need_free_mib": 12000,
      "gpu": 0
    },
    "musicgen": {
      "label": "MusicGen",
      "base": "http://127.0.0.1:18090",
      "health_path": "/health",
      "unload_path": "/unload?wait=1",
      "unload_body": {},
      "busy_fields": [],
      "need_free_mib": 9000,
      "gpu": 0
    },
    "tela": {
      "label": "Tela",
      "base": "http://127.0.0.1:8765",       // tela serve（独立进程）
      "health_path": "/health",             // 探活；body 用 vram_loaded 表示是否常驻显存
      "busy_fields": ["jobs_in_progress", "jobs_queued"],   // 判忙（busy_path 留空 → 复用 health_path）
      "unload_path": "/free",               // 卸载；先 drain 到 jobs_in_progress/jobs_queued 都为 0
      "unload_body": {},
      "need_free_mib": 12000,
      "gpu": 0
    }
  },
  "switch": {
    "queue_timeout_s": 900,   // 排队上限
    "drain_timeout_s": 300,   // 等对方请求跑完的上限
    "vram_timeout_s": 90,     // 等显存回收的上限
    "probe_timeout_s": 120,   // 等目标后端可用的上限
    "poll_s": 0.5,
    "batch_min": 3,           // 队列够长就切：切换代价被整批摊薄
    "batch_window_s": 5,      // 队头等这么久就切：避免长尾饿死
    "cooldown_s": 30,         // 刚切完的冷静期（高优先级可越过）
    "starvation_s": 120,      // 任何队列等超这个秒数就强制上
    "same_backend_grace_s": 3 // 同后端换类的合并窗口（目前仅配置项，见下方说明）
  },
  "idle_unload_s": { "comfy": 0, "strata": 300, "music": 600, "tela": 0 },   // 0 = 关闭；也可写类别名
  "auto_unload": {                          // 自动卸载显存开关组（旧配置无此键 → 各场景默认开启）
    "enabled": true,                        // 总闸：false ⇒ 所有自动卸载场景关闭（手动 POST /api/unload 不受影响）
    "switch_cross": true,                   // 跨后端切换时是否卸载其他后端进程
    "switch_same": true,                    // 同后端换类时是否 free() 释放显存
    "idle": true,                           // 空闲自动卸载是否生效（配合 idle_unload_s；0 仍关闭）
    "categories": {}                        // 每类别覆盖：{"<类别>": {"switch_cross": bool, "switch_same": bool, "idle": bool}}
  },
  "ui": { "sample_interval_s": 1.0, "history_points": 180 }
}
```

`idle_unload_s` 支持两种键：`comfy` / `strata`（v0.2 兼容，按后端）与
`llm` / `image` / `video` / `audio` / `music` / `tela`（按类别，**优先**）。没写类别键就回退到后端键。

`auto_unload` 是自动卸载的开关组（4 个开关 + 每类别覆盖，优先级：`enabled` 总闸 > 类别覆盖 > 全局），
手动 `POST /api/unload` 不受它影响；详见「自动卸载策略（auto_unload）」。

`auto_unload.categories` 的键必须是上面 `categories` 里已有的类别名，值里的键只认 `switch_cross` / `switch_same` / `idle`。

> `switch.same_backend_grace_s` 目前只进了配置与热更新白名单，**调度器尚未消费**：
> 同后端换类的合并实际由 `batch_min` / `batch_window_s` / `cooldown_s` 控制。
> 保留该键是为了与设计文档 §7.4 对齐、后续补实现时不改配置结构。

可热更新（控制台对应表单或 `PUT /api/config`）：

- `backends.*` 的 `label` / `base` / `ws` / `health_path` / `busy_path` / `busy_fields` /
  `free_path` / `free_body` / `unload_path` / `unload_body` / `gpu` / `need_free_mib`；
- `categories.<c>` 的 `label` / `need_free_mib` / `max_inflight` / `max_queue` / `priority`；
- `switch.*` 四类超时与 `batch_min` / `batch_window_s` / `cooldown_s` / `starvation_s` /
  `same_backend_grace_s`；
- `detect.enabled` / `detect.default_category` / `detect.sticky_ttl_s` / `detect.rules.audio` /
  `detect.rules.video`；
- `idle_unload_s.<类别或后端>`、`security.token` / `allow_admin_from`；
- `auto_unload.enabled` / `auto_unload.switch_cross` / `auto_unload.switch_same` / `auto_unload.idle`，
  以及 `auto_unload.categories.<类别>.<switch_cross|switch_same|idle>`（类别必须是 `categories` 里已有的类别名）。

**只能改文件重启**：`listen.*`（监听地址/端口）、`categories.<c>.backend`（换后端等于换拓扑）、
`categories.<c>.sniff` / `enabled`（决定是否监听、是否嗅探）。

### `need_free_mib` 怎么标定

`need_free_mib` 现在**按类别**标定（`categories.<c>.need_free_mib`），后端级的
`backends.<n>.need_free_mib` 只用于旧配置推导：

| 类别 | 标定方法 | 参考值 |
| --- | --- | --- |
| `llm` | 跑 Strata 最长上下文后看 used | 12000 |
| `image` | 跑一次 Qwen-Image 出图后看 used | 12000 |
| `video` | 跑一次 MiniMax H3 后看 used | 12000 |
| `audio` | 跑一次 IndexTTS 合成后看 used（实测 7.5 GB） | 8000 |
| `music` | 跑一次 MusicGen 生成后看 used | 9000 |
| `tela` | 跑一次 MiniMax H3 ref2va 后看 used（常驻 8.7 GiB、峰值 13.96 GiB） | 12000 |

```powershell
# 只跑目标类别的工作流，加载/合成一次后：
nvidia-smi --query-gpu=memory.total,memory.used --format=csv,noheader,nounits
```

取「总显存 − 该类峰值」+ 800~1500 MiB 余量。它的语义是**确认对方真的让干净了**，
不是给后端预留。设太高会一直超时（`503 等待显存超时`），设太低会 OOM。
`audio` 取 8000（而不是 image 的 12000），否则每次切到 audio 都要多等几秒空转。

## 接入一个新服务（服务协议）

**代码里没有任何按后端名字的分支**：`comfy` / `strata` / `tela` / `musicgen` 只是 `config.json` 里的四份配置。
`arbiter/service.py` 的 `Service` 类只认字段（`health_path` / `unload_path` / `busy_fields` / …），
所以接入一个新服务 = 在 `config.json` 里写一份配置，**不用改代码**。

### 协议：一个服务 = 一个 HTTP 端点

| 必需/可选 | 请求 | 语义 |
| --- | --- | --- |
| 必需 | `GET {base}{health_path}` | 探活。HTTP < 500 视为 ok；JSON body 里 `loaded`（优先）/ `vram_loaded` 表示是否占显存，`model` 是模型名（可选） |
| 必需 | `POST {base}{unload_path}` | 卸载显存（body = `unload_body`）。2xx 成功；**409 = 忙**（重试到 deadline）；**404/405 = 没有该端点**（视为已卸载）；其他 ≥400 只记告警不抛；请求异常只记告警不抛（卸载必须幂等且不致命） |
| 可选 | `GET {base}{busy_path}` | 判忙。响应 JSON 里 `busy_fields` 列出的字段任一「非空 / 非 0 / True」即忙 |

细节：

- `busy_fields` 为空 ⇒ 该服务**不判忙**：`busy()` 返回 `None`，`drain()` 立即返回（不等待，直接去卸载）。
- `busy_path` 留空 ⇒ 复用 `health_path`（`tela` 就是这样：`/health` 的 `jobs_in_progress` / `jobs_queued` 兼作判忙）。
- 判忙响应不是 dict / 解析失败 / 请求异常 ⇒ `busy()` 返回 `None`（判不了，按不忙放行）。
- `drain`：`ConnectError` / `ConnectTimeout` ⇒ 服务没起，视为已让出直接返回；其它异常 ⇒ 记 warning、按忙继续等；
  `busy()` 为 `True` ⇒ 睡 1s 再查；为 `False` 或 `None`（判不了）⇒ 返回；到 deadline 仍忙 ⇒ `SwitchError(503, "{label} 仍有任务，拒绝卸载以免打断生成", retry=20)`。
- `unload`：`<400` 返回；`409` ⇒ 睡 1s 重试到 deadline，超时抛 `SwitchError(503, "{label} 仍在生成，无法卸载", retry=15)`；
  `404/405` ⇒ 视为已卸载；其它 `≥400` / 请求异常 ⇒ 只记 warning 不抛。
- `release` = `drain` + `unload`（跨后端切换）；`free` = `drain` +（`free_path` 非空 ? `POST {base}{free_path}`（`free_body`） : `unload`）（同后端换类）。
- 兼容名：`has_pending()` = `busy()`；`_comfy_idle()` 是 `drain()` 的薄委托（旧测试在用）。

### 配置字段（`backends.<name>`）

全部有默认值：旧配置缺字段时由 `deep_merge(DEFAULTS, raw)` 自动补齐；新服务只写要改的键即可。

| 字段 | 默认 | 含义 |
| --- | --- | --- |
| `base` | 必填 | http(s) 地址 |
| `health_path` | `/health` | 探活路径 |
| `unload_path` | `/unload` | 卸载路径 |
| `unload_body` | `{}` | 卸载 POST 的 JSON body |
| `busy_path` | `""` = 用 `health_path` | 判忙路径 |
| `busy_fields` | `[]` | 判忙字段名列表；空 = 该服务不判忙 |
| `free_path` | `""` | 轻量释放路径（同后端换类）；空 = 退化为 `unload` |
| `free_body` | `{}` | 轻量释放 POST body |
| `label` | 后端名 | 显示名（控制台 / 日志 / 错误文案） |
| `ws` | `""` | WebUI 进度通道（可选，只有 ComfyUI 这类有 ws 的服务需要） |
| `gpu` | `0` | 显存探针用哪张卡（pynvml 索引） |
| `need_free_mib` | `0` | 旧字段，仅用于旧配置推导 `categories.<c>.need_free_mib`（现在按类别标定） |

> `Config.validate` 会拦：`base` 必须是 http(s) URL、`label` 非空、`health_path` 非空且以 `/` 开头；
> `busy_path` / `free_path` 允许空串（空 = 回退语义）；`unload_body` / `free_body` 必须是 JSON 对象；
> `busy_fields` 必须是字符串列表（元素非空）。

现有 4 个后端就是这组字段的四份配置：

| 后端 | `health_path` | `unload_path` | `unload_body` | `busy_path` | `busy_fields` | `free_path` | `free_body` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `comfy` | `/system_stats` | `/api/free` | `{"unload_models": true, "free_memory": true}` | `/api/queue` | `["queue_running","queue_pending","running","pending"]` | `/api/free` | `{"unload_models": true, "free_memory": true}` |
| `strata` | `/health` | `/unload?wait=1` | `{}` | `""` | `[]` | `""` | `{}` |
| `tela` | `/health` | `/free` | `{}` | `""`（= `health_path`） | `["jobs_in_progress","jobs_queued"]` | `""` | `{}` |
| `musicgen` | `/health` | `/unload?wait=1` | `{}` | `""` | `[]` | `""` | `{}` |

- `comfy` 的 `free_path` 与 `unload_path` 相同（同后端换类只走 `/api/free`，不碰进程）；`busy_fields` 同时列了 `running` / `pending`（兼容旧版 `/api/queue` 的字段名）。
- `tela` 的 `busy_path` 留空 → 用 `/health` 的 `jobs_in_progress` / `jobs_queued` 判忙。
- `strata` / `musicgen` 不判忙（`busy_fields: []`），卸载遇到 409 会重试到 `drain_timeout_s`。

### 一步步接入

1. **`config.json` 的 `backends` 加一项**（最少要 `base` + `label` + `health_path`；`unload_path` 缺省 `/unload`）：

   ```jsonc
   "foo": {
     "label": "Foo",
     "base": "http://127.0.0.1:9999",
     "health_path": "/health",
     "unload_path": "/unload"
   }
   ```

   要判忙就加 `busy_path` + `busy_fields`；同后端换类要轻量释放就加 `free_path` + `free_body`；
   卸载 POST 需要 body 就加 `unload_body`。
2. **`categories` 加一项**：`backend` 指向它，并定 `label` / `priority` / `need_free_mib` / `max_inflight` / `max_queue` / `sniff` / `enabled`：

   ```jsonc
   "foo": { "backend": "foo", "label": "Foo 生成", "priority": 70,
            "need_free_mib": 12000, "max_inflight": 1, "max_queue": 16,
            "sniff": false, "enabled": true }
   ```

   再在 `listen.categories` 给它一个不重复的代理端口（如 `"foo": 18085`，不能与其它类别 / `admin` 重复）。
3. **重启 arbiter**（`listen.*`、`categories.<c>.backend` / `sniff` / `enabled` 属「只能改文件重启」）；
   `backends.*` 的路径 / `busy_fields` / `unload_body` 等字段可热更新（`PUT /api/config`）。
4. **验证**：`POST /api/probe?backend=foo` 看探活、`POST /api/switch?target=foo` 试切换、看控制台「后端进程」区。

> 还有一处按后端名登记的常量表：`arbiter/api.py` 的 `GENERATE_PATHS` —— 「哪些路径算生成请求」。
> 新服务若要参与排队 / 切换，把它的生成请求路径加进 `GENERATE_PATHS`；没登记的后端按 `comfy` 的规则回退
> （只认 `POST /prompt`，见「统计口径」）。这是业务白名单，不是卸载 / 判忙的行为分支。
> 若新服务跑在 18088 上还需要内容嗅探，再配 `detect.rules`。

## 部署

### Windows（任务计划，开机自启）

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-windows-task.ps1
# 卸载：Unregister-ScheduledTask -TaskName GpuArbiter -Confirm:$false
```

### Windows 防火墙与解释器路径（踩坑记录）

现象：本机能打开 `http://127.0.0.1:18099`，其它 PC 打不开 `http://192.0.2.10:18099`。

按顺序查两件事：

```powershell
# 1) 服务到底在不在
Get-NetTCPConnection -State Listen | ? LocalPort -in 18080,18088,18099
# 2) 防火墙按“程序路径”放行，看哪个 python.exe 在白名单
Get-NetFirewallRule -Direction Inbound -Enabled True -Action Allow |
  % { $a = $_ | Get-NetFirewallApplicationFilter; if ($a.Program -match 'python') { $a.Program } }
```

**关键点**：Windows 防火墙的 “Python” 允许规则只针对具体路径（如 `C:\python313\python.exe`）。
venv 里的 `.venv\Scripts\python.exe` 是**独立副本**，路径不匹配 → 入站被静默丢弃（本机自测仍然是通的，很容易误判）。

两种修法：

| 方案 | 做法 | 代价 |
| --- | --- | --- |
| A. 用已放行的解释器 | `scripts\start-arbiter.ps1` 会自动挑一个装好依赖且在防火墙白名单里的解释器 | 依赖得装在那个解释器里 |
| B. 给端口加规则 | 管理员运行 `scripts\open-firewall.ps1` | 需 UAC，但可继续用 venv |

日常启停用这个脚本（会自动选解释器、写 `logs\`、打印局域网地址）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1          # 启动
powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Status  # 状态
powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Stop    # 停止
```

验证跨机是否真的通了（在另一台机器上）：

```bash
curl -s -m 5 http://192.0.2.10:18099/api/health
```

### Linux（systemd）

```bash
sudo cp scripts/arbiter.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now arbiter
journalctl -u arbiter -f
```

### 与 Strata 原生能力叠加（推荐）

在 `strata-<model>.json` 里再开三件套，即使请求绕过网关直连 Strata，也能自动腾显存：

```jsonc
"idle_unload_s": 300,
"min_free_vram_mib": 12000,
"before_load": ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", "C:\\path\\to\\arbiter\\scripts\\free_comfy.ps1"],
"before_load_timeout_s": 180,
"before_load_strict": true
```

`scripts/free_comfy.ps1` 会先查 ComfyUI 队列，空队列才 `/api/free`，不会打断出图。

> `before_load`（加载前腾显存）是 **Strata 侧的原生钩子**（`strata-<model>.json` 里的命令，调 `scripts/free_comfy.ps1`），
> 由 Strata 自己调用；arbiter 代码里没有对应实现，**不管辖、也未纳入 `auto_unload`**。

## 故障排查

| 症状 | 原因 | 处理 |
| --- | --- | --- |
| 控制台显示「还没有服务」、没有代理口 | 配置里 0 个服务（`backends` / `categories` 为空） | 点「＋ 添加服务」选模板创建（立即生效）；或 `copy config.example.json config.json` 后重启 |
| `503 等待显存超时：image 需要 12000 MiB，当前空闲 900 MiB` | 对方没让出 / 该类 `need_free_mib` 过高 | 看控制台类别卡片；`POST /api/probe`；降 `categories.image.need_free_mib` |
| `503 audio 仍有 1 个请求在跑` | 长连接（SSE 流式）未结束 | 正常行为；等它结束或调大 `drain_timeout_s` |
| `503 ComfyUI 队列仍有任务，拒绝卸载` | 工作流还在采样 | 等队列清空；或 `POST /interrupt` 后重试 |
| `503 strata 不可用（Connection refused）` | 端口不对（常见：配置 8080、实际 8081） | `Get-NetTCPConnection -State Listen \| ? LocalPort -in 8080,8081` |
| WebUI 连上但进度不动 | 未安装 `websockets` | `pip install -e ".[ws]"`，或 UI 直连 8188 |
| `502 xxx 连接失败` | 后端进程没起 | 启动后端；网关不会替你启动进程 |
| `429 xxx 队列已满（64），稍后重试` | 该类等待数超 `max_queue` | 调大 `max_queue`，或让客户端串行/降并发（gateway 的 `async:true` 就是为这个场景） |
| `503 audio 排队超过 900s` | 该类队头等超 `queue_timeout_s` | 看 `/api/queues` 谁在占着 GPU；必要时 `POST /api/queues/clear?category=audio` |
| `503 audio 队列已被管理端清空` | 有人调了 `/api/queues/clear` | 正常行为；重试即可 |
| TTS 请求被归到了 `image` | 嗅探未命中（节点名不在 `detect.rules`） | 看控制台「嗅探日志」的 `source`：`port` 表示没嗅出来；把节点名加进 `detect.rules.audio` |
| `audio` 长时间不出结果 | 被 image 长队列压着 | `starvation_s` 会兜底；也可调高 `categories.audio.priority` |
| `image ↔ audio` 反复互切 | `cooldown_s` / `batch_min` 太小 | 调大 `cooldown_s`（默认 30s）与 `batch_min`（默认 3）；看 `arbiter_switch_kind_total{kind="same"}` |
| 两个后端来回切、抖动 | 交替访问 + TTL 太短 | 调大 `idle_unload_s`，或客户端加缓存/批量；也可关 `auto_unload.idle` |

日志在 stdout；切到 `--log-level debug` 可看每次显存采样。

## 已知限制

1. **单卡**：一个全局互斥（`owner_category`）；多卡/MIG 需要按卡分组，当前不支持。
2. **切换有代价且不对称**：跨后端 20–90 s（卸进程 + 重载），同后端换类 5–15 s（只 `/api/free`）。
   频繁交替访问必然抖动 —— 靠 `cooldown_s` / `batch_min` 攒批缓解，不是消除。
3. **不负责启动后端进程**：只卸载/等待，不 `spawn`。ComfyUI / Strata / MusicGen / Tela 需各自常驻（Strata 可用 `--lazy`）。
4. **代理不缓存**：纯流式透传，首字节即转发；`/upload/image` 这类大 body 会完整读入内存一次。
5. **嗅探是启发式**：只看 `class_type` 节点名前缀，不解析工作流语义。规则可配，未命中回退默认类别，
   `detect.enabled=false` 可整体关闭。
6. **鉴权**：默认只监听 `127.0.0.1`。暴露到局域网前请自行加反向代理鉴权。

## 目录结构

```
arbiter/
├── arbiter/
│   ├── config.py     # 配置加载 / 校验 / 热更新白名单
│   ├── vram.py       # pynvml 优先、nvidia-smi 兜底的显存采样
│   ├── core.py       # 事件总线、分类队列 + 独占状态机 + 调度
│   ├── service.py    # 服务协议 Service：探活 / 判忙 / drain / 卸载 / 释放（配置驱动，不认后端名字）
│   ├── services.py   # 服务模板（7 个）+ 服务管理：新建 / 删除 / 列表 / 端口自动分配
│   ├── runtime.py    # 运行期增删：按类别起停 uvicorn 代理口（不用重启）
│   ├── detect.py     # 18088 内容嗅探（class_type）+ prompt_id 粘性表
│   ├── stats.py      # 调用/切换累计统计（按类别），30s 落盘
│   ├── netinfo.py    # 可访问地址推导（本机/局域网 URL）
│   ├── tray.py       # 系统托盘图标（可选 pystray）
│   ├── api.py        # 透明代理 + 控制 API + SSE
│   └── __main__.py   # 启动入口：Runtime 起控制口 + 各类别代理口
├── static/           # 控制台（index.html / style.css / app.js / ui.js / services.js）
├── tests/            # 不依赖 GPU 与真实后端的单测
├── scripts/          # free_comfy.ps1 / 任务计划 / systemd
├── config.example.json  # 脱敏示例配置（首次部署 copy 成 config.json）
└── config.json          # 本地部署配置（gitignore，不进仓库）
```

## 开发

```bash
pip install -e ".[dev]"
pytest -q
ruff check .
```

## 设计文档

| 文档 | 内容 |
| --- | --- |
| [docs/MULTI_CATEGORY_SCHEDULING.md](docs/MULTI_CATEGORY_SCHEDULING.md) | 多类别互斥调度（LLM / Image / Video / Audio / Music / Tela）：类别排队、六端口拓扑、同后端与跨后端两种切换、18088 内容嗅探、tela 增量（§17） |

## License

MIT
