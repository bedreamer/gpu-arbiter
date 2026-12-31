# GPU Arbiter @ labserver 部署 Runbook

> 部署日期：2026-12-30 · 目标机：labserver（`<labserver-ip>`，Debian 12，用户 tom）
> 注：文中 `<labserver-ip>` 与 `<your-lan-cidr>` 为占位符，使用前替换为 labserver 的实际内网地址（本仓库为公开仓库，不落内网拓扑）。
> GPU：RTX2060 6GB（6144MiB）· 管理 3 个 GPU 服务：llama-cpp qwen3-vl、pdf-ocr-service、mcp-opuscar-studio

## 1. 部署概览

| 项 | 值 |
|---|---|
| 部署路径 | `/home/tom/gpu-arbiter`（本地盘 sda1，非 NFS） |
| Python | 系统 `/usr/bin/python3` 3.11.2 → venv `.venv` |
| 依赖 | `pip install -e ".[ws,fast]"`（不含 tray；pip 直连 pypi 成功） |
| 进程 1 | arbiter：`.venv/bin/python -m arbiter --config config.json`（pid 文件 `logs/arbiter.pid`） |
| 进程 2 | sidecar：`.venv/bin/python sidecar/llama_sidecar.py`（pid 文件 `logs/sidecar.pid`） |
| 自启 | crontab `@reboot` 两条（先 sidecar 后 arbiter），保留原有 cam_service 条目 |
| 配置 | `config.json`（chmod 600，含 token；模板见 `config.labserver.json`，token 为空） |

## 2. 端口分配表

| 端口 | 用途 | 监听 | 说明 |
|---|---|---|---|
| 18080 | 类别 `llm` 代理口 | 0.0.0.0 | → backend `llama`（经 sidecar 18090 → 8081） |
| 18081 | 类别 `ocr` 代理口 | 0.0.0.0 | → backend `pdfocr`（直连 9600） |
| 18082 | 类别 `studio`（**未监听**） | — | category `enabled=false`：opuscar-studio 容器主进程是 `sleep infinity`，无 HTTP 服务、无显存占用，暂无可仲裁对象 |
| 18090 | llama 卸载桥 sidecar | **仅 127.0.0.1** | 不对外 |
| 18099 | 管理控制台 / API | 0.0.0.0 | Bearer token + `allow_admin_from=["127.0.0.1","::1","<your-lan-cidr>"]` |

## 3. 启停命令（都在 `/home/tom/gpu-arbiter` 下执行）

```sh
# 启动（幂等：已在跑则直接退出）
sh scripts/start_sidecar.sh
sh scripts/start_arbiter.sh

# 停止
kill "$(cat logs/sidecar.pid)" 2>/dev/null
kill "$(cat logs/arbiter.pid)" 2>/dev/null

# 状态
pgrep -af "llama_sidecar|-m arbiter"
curl -s http://127.0.0.1:18090/health          # sidecar：{"status":"ok","loaded":true/false}
# admin 健康（token 在 labserver 上取，见 §6）：
# curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18099/api/health

# 改配置后校验
.venv/bin/python -m arbiter --check
```

## 4. 改配置方法

- 直接编辑 `config.json`（注意 600 权限与 token 字段），然后 `--check` + 重启 arbiter。
- **热改**（不用重启，`PUT /api/config`，需 token）：`switch.*`、backend 协议字段（base/health_path/unload_path/...）、category 的 label/need_free_mib/max_inflight/max_queue/priority。
- **必须重启**：listen 端口、category 的 backend/enabled、新增 backend。
- 重新生成 token：`.venv/bin/python scripts/set_token.py config.json`（覆盖旧 token，随后重启 arbiter）。

## 5. 日志位置

| 文件 | 内容 |
|---|---|
| `logs/arbiter.out.log` / `logs/arbiter.err.log` | arbiter 主进程 stdout/stderr |
| `logs/sidecar.out.log` / `logs/sidecar.err.log` | sidecar stdout/stderr |
| `logs/cron.log` | @reboot 自启脚本输出 |
| `stats.json` | 类别级统计（arbiter 自动落盘） |

## 6. Token 说明（不含明文）

- token 在 labserver 上用 `scripts/set_token.py` 生成（`secrets.token_urlsafe(32)`），**只写入 labserver 的 `config.json`（chmod 600）**，不进报告、不进文档、不进本地仓库。
- 需要使用时在 labserver 上取：
  `python3 -c "import json;print(json.load(open('/home/tom/gpu-arbiter/config.json'))['security']['token'])"`
- 轮换：重跑 `set_token.py` → 重启 arbiter → 通知客户端更新。

## 7. 客户端接入表

| 服务 | base_url | 用法 |
|---|---|---|
| qwen3-vl（LLM） | `http://<labserver-ip>:18080/v1` | OpenAI 兼容（`/v1/chat/completions`、`/v1/models` 等），客户端只改 base_url；模型名 `qwen3-vl` |
| pdf-ocr | `http://<labserver-ip>:18081` | 原 API 路径不变（`/api/v1/...`），只改 base_url |
| opuscar-studio | —（未启用） | 待容器有真实 HTTP 服务后：改 `backends.opuscar.base` 为实际地址、`categories.studio.enabled=true`，重启 arbiter |
| 管理控制台 | `http://<labserver-ip>:18099` | 浏览器打开；API 调用需 `Authorization: Bearer <token>`，来源限 127.0.0.1/::1/<your-lan-cidr> |

注意：代理口本身不做令牌/IP 限制（只校验 Host 头防 DNS rebinding）；要限制调用方需自套反向代理。

## 8. 卸载机制说明

arbiter 的卸载是纯 HTTP（`POST base+unload_path`），三个后端接法不同：

- **llama-cpp（sidecar 桥，零代码改动）**：llama-server 无卸载端点，显存只能停容器释放。sidecar（127.0.0.1:18090）挡在 8081 前面：
  - `POST /unload` → `docker stop -t 15 llama-cpp`（释放 ~2.9GB），幂等；
  - `GET /health` → 容器在跑：代理 llama `/health` 并注入 `loaded:true`；容器已停：回 `200 {"loaded":false}`，**不自动拉起**（arbiter 每 10s 对账探活，探活即拉起会让卸载失去意义）；
  - 其它请求 → 惰性拉起（`docker start` + 等 `/health` 就绪，上限 180s）后流式透明代理（支持 SSE）。
  - **代价**：卸载后第一个请求要等容器启动 + 模型加载（约 10–60s）；arbiter 侧读超时无限，不会掐断，但客户端自己的超时要放宽。
- **pdf-ocr（官方 device-policy API）**：`unload_path=/api/v1/device-policy/apply` + `{"profile":"all-cpu"}`（全部语言切 CPU、归还显存，进程常驻）；`free_path=/api/v1/device-policy/reset`（恢复 GPU）。
- **opuscar-studio**：不适用（无服务）。

`auto_unload` 全开：跨后端切换会卸载对方（`switch_cross`）。`idle_unload_s` 当前全 0（关闭空闲自动卸载）——避免 llama 容器被意外停掉；要启用给 `idle_unload_s.llama` 设秒数即可。

## 9. 显存预算（RTX2060 6144MiB）

| 类别 | need_free_mib | 实际占用 | priority |
|---|---|---|---|
| llm | 3200 | ~2940（qwen3-vl 常驻） | 100 |
| ocr | 1200 | ~280（GPU 模式）/ ~0（all-cpu） | 60 |
| studio | 0 | 0 | 40（未启用） |

切换逻辑：切到 llm 前先把 ocr 切 all-cpu（归还 ~280MiB），free ≈ 5.8GB ≥ 3200 ✓；切到 ocr 前 docker stop llama（归还 ~2.9GB）✓。

## 10. 已知坑 / 备注

- `pynvml` 有 FutureWarning（建议换 `nvidia-ml-py`），功能正常，arbiter 的 vram 监控可用。
- `detect.enabled=false`（无 ComfyUI）；`detect.rules` 写空对象会被默认值合并出 audio/video 规则，无害。
- studio 类别保留在配置里但 `enabled=false`：侦察确认 opuscar-studio 容器主进程 `sleep infinity`、无端口映射、不占显存；真正跑服务的兄弟容器 mcp-opuscar 无 GPU 且仅在容器网内（8796 无 host 映射），都不值得纳入仲裁。
- 部署过程未 stop/restart 任何现有容器（llama-cpp 保持 Up）；sidecar 的 `docker stop` 只在 arbiter 触发卸载/切换时才会执行。
- 本地仓库同步了部署产物：`sidecar/llama_sidecar.py`、`scripts/start_arbiter.sh`、`scripts/start_sidecar.sh`、`scripts/set_token.py`、`scripts/deploy_verify.sh`、`config.labserver.json`（token 为空的模板）。重新部署 = 重传 + 重跑 `deploy_verify.sh`。

## 11. 部署验收记录（2026-12-30）

- [x] `.venv/bin/python -m arbiter --check` 通过（backends: llama, pdfocr, opuscar；llm:18080 / ocr:18081；studio 未启用；admin:18099）
- [x] arbiter 与 sidecar 进程运行中
- [x] sidecar `/health` → `{"status":"ok","loaded":true}`；数据路径代理 `/v1/models` 200
- [x] admin `/api/health` 带 token → HTTP 200
- [x] crontab 两条 `@reboot` 就位（原 cam_service 条目保留）
- [x] token 已配置（chmod 600，未明文外泄）