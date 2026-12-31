# GPU Arbiter
English | [简体中文](README.md)

**Single-GPU VRAM mutex console**: lets ComfyUI / Strata / MusicGen / Tela share one GPU — whoever has a request holds the VRAM, and the other side is unloaded automatically.

> **Who needs it**: if you have **only one GPU** yet want to use Strata (LLM), ComfyUI (text-to-image / text-to-video / TTS),
> Tela (video) and MusicGen (music) — all **VRAM-heavy** — at the same time, and you **do not want to switch apps or unload VRAM by hand** every time —
> GPU Arbiter is built for exactly this: point the client address at it, and it takes care of the rest ("who holds the VRAM, when to give it up").

![Architecture overview: clients → proxy ports → scheduler → backends → GPU](docs/diagrams/en/architecture.svg)

> Figure 1 · Architecture overview: clients only change `base_url` to point at the proxy port of their category; GPU Arbiter handles the rest.
> 6 proxy ports (`18080` llm / `18088` image / `18081` video / `18082` audio / `18083` music / `18084` tela)
> front 4 backend processes (Strata / ComfyUI / MusicGen / Tela) sharing one GPU.

No manual start/stop, no client code changes: just point the base URL at the virtual port.

Requests are queued by **category**: `llm` goes to Strata, `image` / `video` / `audio` share the ComfyUI process, `music` goes to MusicGen (its own process),
`tela` goes to Tela (its own process, `127.0.0.1:8765`).
At any moment only one `owner_category` holds the GPU. A cross-backend switch unloads the other process (20–90 s);
a same-backend category change only does `POST /api/free` (5–15 s). `18088` is still the gateway's only exit,
so it additionally does `class_type` content sniffing + `prompt_id` sticky, routing TTS / video requests to the right queue.

## Feature overview

**What problem it solves**: with only 16 GB of VRAM, several resident services will OOM; switching by hand is slow and easily interrupts a running generation.
GPU Arbiter automates "who switches, when to switch, whether to wait before switching": **clients change no code, only `base_url`**.

**Core concepts**

| Concept | Meaning |
| --- | --- |
| **Service (category)** | one dedicated **proxy port** per service (`18080` / `18088` / `18081` / `18082` / `18083` / `18084`…); clients only change `base_url` to point at it |
| **Owner** | only one service holds the GPU at a time (invariant `owner_backend == categories[owner].backend`) |
| **Switch** | cross-backend = unload the other process (20–90 s); same-backend category change = only `free()` VRAM (5–15 s) |
| **Auto-unload** | the `auto_unload` switch group (`enabled` master switch / `switch_cross` / `switch_same` / `idle`) + per-category `idle_unload_s` |

**Key features**

- **Queueing and batching**: `max_inflight` / `max_queue` / `batch_min` / `cooldown_s` / `starvation_s`;
- **Health probing and reconciliation**: reads `loaded` from `/health`; whoever really holds the VRAM is taken as the owner;
- **Busy detection**: `busy_fields` names the fields that tell whether a backend is busy / idle (e.g. `queue_running,queue_pending`);
- **Busy protection**: 409 retries, inflight drain — never interrupts a running task;
- **Observability**: overview KPIs / VRAM chart / queues / sniff log / stats / SSE event stream;
- **Zero-code service onboarding**: just `/health` + `/unload`; pick a template in the console's "Add service" dialog.

---

## Why it is needed

On a 16 GB card, `Strata` (35B-A3B MoE, KV resident) and `ComfyUI` (SDXL/Flux + text encoder) both peak at 10–15 GB;
loading both at once is guaranteed OOM. Both need VRAM only when there is a request, so the right answer is not either-or but **per-request arbitration**.

`ComfyUI` also hosts three mutually exclusive models: Qwen-Image (≈19 GB, offloaded), MiniMax H3 (≈13 GB),
IndexTTS-2.5 (≈7.5 GB). They live in **the same process**, so they cannot be mutually excluded by "unloading a process" —
only `/api/free` can release the VRAM. Hence the exclusion granularity is refined from "backend process" to "category":

Video has a second home: **Tela** on the desktop (sfumato tela v0.5.26, `http://127.0.0.1:8765`, runs MiniMax H3 ref2va;
~8.7 GiB resident, ~13.96 GiB peak). It is a separate process on a separate port, so it is listed as the 4th backend and the 6th category `tela`
(proxy port `18084`, unload `POST /free`).

| Category | Backend | `need_free_mib` | `max_inflight` | `max_queue` | `priority` |
| --- | --- | --- | --- | --- | --- |
| `llm` | strata | 12000 | 4 | 64 | 100 |
| `image` | comfy | 12000 | 2 | 64 | 80 |
| `video` | comfy | 12000 | 1 | 16 | 60 |
| `audio` | comfy | 8000 | 2 | 64 | 40 |
| `music` | musicgen | 9000 | 1 | 16 | 50 |
| `tela` | tela | 12000 | 1 | 16 | 55 |

| Capability | ComfyUI built-in | Strata built-in | Provided by Arbiter |
| --- | --- | --- | --- |
| Free VRAM | `POST /api/free` | `POST /unload?wait=1` | unified call |
| Idle auto-unload | ❌ | `idle_unload_s` | `idle_unload_s` + `auto_unload` switches (see "Auto-unload policy (auto_unload)") |
| Free VRAM before load | ❌ | `before_load` | reverse proxy intercepts requests |
| Busy protection | ❌ | `/unload` returns 409 | queue busy detection + inflight count |
| Unified observability | ❌ | ❌ | console / SSE / Prometheus |

## Quick start

```powershell
git clone https://github.com/bedreamer/gpu-arbiter.git
cd arbiter
pip install -e ".[ws,fast,tray]"  # ws=ComfyUI /ws proxy, fast=pynvml sampling, tray=system tray

# 1) Prepare config (first deploy: copy config.example.json config.json) and validate / start
python -m arbiter --check
python -m arbiter
# 2) Open the console → click "＋ Add service" → pick a template (text-to-image / text-to-video / LLM / …) → fill name / label / base → effective immediately
start http://127.0.0.1:18099
```

`--check` prints each enabled category's port, backend, sniff switch, concurrency and VRAM requirement, plus which categories are disabled.

> The repo only ships a **sanitized example** `config.example.json` (an example with 6 services; `security.allow_admin_from` contains loopback addresses only);
> the locally deployed `config.json` is not in version control (gitignored). First deploy: `copy config.example.json config.json`, then start.
> Prefer not to use the console? Follow the template fields in "Service management (console)" and edit `backends` / `categories` in `config.json` directly.

Windows quick start: double-click `start.bat` in the repo root — it picks an interpreter automatically (`.venv` → `C:\python313` → `py -3` → `python`),
runs **windowless in the background with a system tray icon** (logs go to `logs\arbiter.out.log` / `arbiter.err.log`, no black console window);
for live logs use `start.bat --console` (foreground + tray, stop with `Ctrl+C` or by closing the window; `set ARBITER_NO_TRAY=1` disables the tray);
`start.bat -bg -Status` shows status, `start.bat -bg -Stop` stops it, `start.bat --check` only validates config.
If even the brief cmd window flash is unwanted: double-click `scripts\autostart.vbs` (same thing, zero window).

Autostart at logon (current user, **no admin required**):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1            # install: auto-start at logon
powershell -ExecutionPolicy Bypass -File scripts\install-autostart.ps1 -Uninstall # uninstall
```

This installs a shortcut in the Startup folder that points at `scripts\autostart.vbs`: at logon, wscript calls
`start-arbiter.ps1` without a window; the service runs in the background (with tray icon) and logs go to `logs\arbiter.out.log` / `arbiter.err.log`.
For the Task Scheduler version (status queries, retry on failure) run `scripts\install-windows-task.ps1` as **administrator**.

Client integration:

| Client | Before | After | Category |
| --- | --- | --- | --- |
| Strata / OpenAI SDK / Claude Code | `http://127.0.0.1:8081/v1` | `http://127.0.0.1:18080/v1` | `llm` |
| ComfyUI API script (image generation) | `http://127.0.0.1:8188` | `http://127.0.0.1:18088` | `image` (a sniff hit may reclassify as audio/video) |
| ComfyUI WebUI | `8188` | `18088` (both HTTP and `/ws` are proxied) | `image` |
| Video generation client | `8188` | `http://127.0.0.1:18081` | `video` (port = category, no sniffing) |
| TTS client | `8188` | `http://127.0.0.1:18082` | `audio` (port = category, no sniffing) |
| Music generation client | `http://127.0.0.1:18090` | `http://127.0.0.1:18083` | `music` (port = category, no sniffing) |
| Tela video client | `http://127.0.0.1:8765` | `http://127.0.0.1:18084` | `tela` (port = category, no sniffing) |

`comfyui-gateway` needs **no code change at all**: its `comfyui.base_url` keeps pointing at `18088`,
and Arbiter decides image / video / audio from the `class_type` of the workflow in `POST /prompt`
(see "18088 content sniffing and prompt_id sticky" below).

## LAN access (shared by multiple PCs)

The default config listens on all interfaces (`listen.host = 0.0.0.0`); other machines use this host's LAN IP directly:

| Purpose | Address |
| --- | --- |
| Console | `http://192.0.2.10:18099` |
| LLM (Strata / OpenAI SDK) | `http://192.0.2.10:18080/v1` |
| Image (ComfyUI-compatible entry + sniffing) | `http://192.0.2.10:18088` |
| Video | `http://192.0.2.10:18081` |
| Audio | `http://192.0.2.10:18082` |
| Music (MusicGen) | `http://192.0.2.10:18083` |
| Tela (video generation) | `http://192.0.2.10:18084` |

These addresses are also available from `GET /api/endpoints` or the console's "Access URLs" card (enabled categories only).

Three steps to make it actually reachable:

```powershell
# 1) Open the firewall (admin PowerShell required)
powershell -ExecutionPolicy Bypass -File scripts\open-firewall.ps1

# 2) Start; the log prints the available addresses
python -m arbiter

# 3) Verify from another PC
curl.exe http://192.0.2.10:18099/api/health
```

### Access control (important)

Once the control plane is exposed to the LAN, any machine that can reach `:18099` can switch backends, change config and unload models. So:

- **`security.allow_admin_from`**: source IP allowlist (CIDR) for the admin port, **loopback only by default**.
  To allow LAN access, add your subnet, e.g. `["127.0.0.1", "::1", "192.0.2.0/24"]`.
- **`security.token`**: when set, requires `Authorization: Bearer <token>` or `?token=`;
  the browser prompts for it on first visit and stores it in `localStorage`. Generate one:
  ```powershell
  python -c "import secrets;print(secrets.token_urlsafe(32))"
  ```
- **`security.trusted_hosts`**: DNS-rebinding protection; when set, only these Host headers are accepted (supports `*.example.com`).
- **Proxy ports (18080/18081/18082/18083/18084/18088) have no IP/token restriction** — they serve ComfyUI / Strata clients and only do Host validation.
  To restrict who can call the models, put an authenticated reverse proxy in front of these ports.

Local-only? Set `listen.host` and `listen.admin_host` back to `127.0.0.1`;
or keep `host: 0.0.0.0` and set only `admin_host` to `127.0.0.1` (proxies public, console local only).

## System tray

`python -m arbiter --tray` puts an icon in the Windows tray (`scripts\start-arbiter.ps1`, double-clicking `start.bat`,
and autostart all pass `--tray`; for `start.bat --console` without the tray, run `set ARBITER_NO_TRAY=1` first):

| Action | Behavior |
| --- | --- |
| Click the icon | Open the console (default menu item) |
| Right-click → Copy address | Put the console URL on the clipboard and show a notification |
| Right-click → Status line | Live display `owner audio · free 952 MiB · switches 3 ok / 0 failed` (the owner is the category name, refreshed every 5 s) |
| Right-click → Exit | Stop the HTTP listeners (`should_exit`), flush stats, then exit |

Notes:

- the icon is **drawn on the fly** with Pillow (dark rounded square + three cyan VRAM bars); no external png needed;
- optional dependency: `pip install -e ".[tray]"`. Without pystray, `--tray` logs a warning and falls back to foreground mode; gateway functions are unaffected;
- thread model: pystray needs a window message loop, so it owns the main thread while the HTTP servers run on background threads;
  on exit a `threading.Event` tells the server thread to finish, then join;
- to verify the tray icon is really registered (for headless troubleshooting): the process window class name is `<icon-name><pid>SystemTrayIcon`,
  and `Get-Process -Id <pid>` shows the thread count (should be ≥ 3: main message loop + HTTP + tooltip refresh).

## Console

`http://127.0.0.1:18099` — a dark/light two-theme single-page console, zero front-end build, no CDN dependencies (works on an intranet).

**Layout**: a left **sidebar** (brand + 9 view navigation items + `Multi-category queueing` at the bottom), and on the right a **top bar** (current view title / subtitle,
console address, connection state `live`, `uptime`, **Theme** button, **Refresh** button) + the view area.

**Routing uses hash**: `#/overview` / `#/services` / `#/queues` / `#/stats` / `#/config` / `#/events`
(no hash or an unknown hash falls back to `#/overview`) — refreshing keeps the current view, and hash URLs can be bookmarked/shared directly.
**Theme**: the top bar's Theme button toggles dark / light; stored in `localStorage['arbiter.theme']` (default dark).

9 views (navigation labels map 1:1 to `data-view` in `index.html`):

| View | hash | Contents |
| --- | --- | --- |
| **Overview** | `#/overview` | 6 KPI cards (current owner = category + backend, e.g. `audio (comfy)`; free VRAM + threshold bar; total queue length; inflight requests / WS connections; cumulative calls / switches; average switch time), VRAM chart (used/free dual lines + one `need_free_mib` threshold dashed line per category, last 3 minutes), controls (a "Switch to this category" button per category + Unload all, with result feedback), **category cards** (rendered from config, count = the number of services you added; with 0 services, shows the "No services yet" guide card + big "＋ Add service" button; each card has port, health light, in-flight / `max_inflight`, queue depth, head wait, `need_free_mib`, priority, plus "Switch to this category" / "Edit" / "Delete" (delete asks for confirmation)) |
| **Services** | `#/services` | "＋ Add service" button and wizard (7 templates, see "Service management (console)"), **backend processes** (collapsible: base, health light, latency, required free VRAM, unload method, last probe), **backend server addresses** (one group per `backends` entry; edit `label` / `base` / `ws` / `health_path` / `busy_path` / `free_path` / `unload_path` directly and it takes effect on save; `busy_fields` / `unload_body` / `free_body` go through `config.json` or `PUT /api/config`), **access URLs** (per category, local and LAN URLs) |
| **Queues** | `#/queues` | queue panel (one row per category: waiting count, max wait, last 10 batch sizes), sniff log (last 20 `prompt_id -> category` decisions with reason `port` / `sniff` / `sticky`; shows "Disabled" when `detect.enabled=false`) |
| **Stats** | `#/stats` | request stats (per category: total calls / ok / 4xx / 5xx / rejected / success rate / avg and max latency), switch stats (total, ok, failed, avg and slowest time, broken down by category direction and same/cross-backend), switch history (time, direction `llm -> audio`, duration, failure reason, tagged "same-backend" / "cross-backend"), reset stats |
| **VRAM** | `#/vram` | GPU overview (model / driver / used / free / total / utilization / temperature / fan / power) + process table (PID / type / process / VRAM, from `nvidia-smi`); on Windows WDDM per-process VRAM is N/A |
| **Config** | `#/config` | parameter form: per-category `need_free_mib` / `max_inflight` / `max_queue` / `priority`, `idle_unload_s` (one "idle unload (s)" input per category, 0 = off), the 4 auto-unload switches + per-category overrides (`auto_unload.enabled` / `switch_cross` / `switch_same` / `idle` and the 3 scene overrides under `categories.<category>`), the four timeouts and `batch_min` / `batch_window_s` / `cooldown_s` / `starvation_s`; saving writes `config.json` |
| **Events** | `#/events` | event stream: SSE pushes switches / unloads / queueing / batching / sniffing / config changes in real time; can be cleared |
| **Docs** | `#/docs` | integration guide: what GPU Arbiter is (concepts + key features), how it works (3 inline SVG diagrams: architecture overview / the 7 steps of a cross-backend switch / owner state machine), connecting an agent (comparison table + curl / OpenAI SDK / environment variables) |
| **About** | `#/about` | project and version (live from `/api/health`), uptime, MIT license, contact and project URL |

> The old "one page with all blocks" layout is split into the 9 views above; all existing features and DOM ids are kept (just moved into the matching view).
> With 0 services, entering the page pops an **onboarding overlay** (`#onboarding`) to help create the first service; clicking "Just look around" or pressing ESC records it in `localStorage['arbiter.onboarding.dismissed']` and it will not pop up again.

Screenshots: [`docs/screenshots/`](docs/screenshots/) (`01-overview` … `07-about`, covering 7 of the 9 views).

### Metric definitions

Stats are keyed by **category** (not backend): `image` / `audio` on the same backend are counted separately, otherwise problems like "switching too often"
would never show up.

**Only real generation requests are counted and take part in arbitration** (the `GENERATE_PATHS` allowlist in `arbiter/api.py`):

| Backend | Paths counted as generation requests |
| --- | --- |
| `comfy` (image / video / audio) | `POST /prompt`, `POST /api/prompt` (ComfyUI new frontend prefix) |
| `strata` (llm) | `POST /v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/v1/messages`, `/v1/embeddings` |
| `musicgen` (music) | `POST /v1/audio/generations` |
| `tela` (tela) | `POST /v1/videos`, `POST /v1/images/generations` |

All other requests (`/system_stats`, `/queue`, `/history`, `/view`, `/object_info`, `/v1/models`, `/health`)
are read-only: **not queued, no in-flight slot, no switch, not counted**. Otherwise the 3s probe would inflate the panel with fake numbers,
and could even steal the GPU from a generating category.

| Metric | Meaning |
| --- | --- |
| `requests.<category>.total` | number of **generation requests** routed to that category (including rejected) |
| `ok` | 2xx / 3xx |
| `client_error` | 4xx (bad client params, auth, wrong path) |
| `server_error` | 5xx or connection failure (backend down, timeout) |
| `rejected` | never reached the backend: switch failed, queue timeout, queue full, VRAM wait timeout |
| `latency_ms_avg/max` | end-to-end latency (including the switch cost amortized into this request) |
| `switches.by_pair` | cumulative by category direction: `image->audio`, `llm->image` … |
| `switches.by_kind` | cumulative by switch kind: `cross` (cross-backend, unload process) / `same` (same-backend category change, free only) |

Counters are persisted to `stats.json` next to `config.json` (gitignored): written at most once every 30s after a change,
and flushed once more on a clean exit; **a hard kill (taskkill /F) may lose the last <30s of counts**.
The file carries `version: 2` (v1 was keyed by backend); after upgrading, old backend-dimension counts are dropped and do not pollute the new report.
The console's "Reset stats" or `POST /api/stats/reset` resets them (`since` is reset too).

### HTTP API

| Method | Path | Description |
| --- | --- | --- |
| GET | `/api/status` | full snapshot (owner_category / owner_backend / categories / detect / inflight / vram / metrics / backends / history / config); `backends[].last_probe` carries `ok` / `loaded` / `model` / `at` |
| GET | `/api/events` | SSE event stream (`switch_start` / `switch_done` / `switch_failed` / `idle_unload` / `queue_enqueue` / `queue_dequeue` / `batch_start` / `batch_done` / `detect` / `queue_clear` / `config` / `stats_reset`) |
| GET | `/api/endpoints` | reachable URLs: flat keys `{"admin": [...], "llm": [...], ...}` (enabled categories only) + a `categories` structure (label / backend / port / sniff / urls) |
| GET | `/__arbiter/endpoints` (**every proxy port**) | same address list as the row above, **no console token required**; an app asks the proxy port it is already connected to and gets all category addresses |
| GET | `/api/queues` | per-category queue snapshot: waiting count, head wait, served count, last 10 batch sizes |
| POST | `/api/queues/clear?category=` | clear one category's queue, rejecting all waiters (returns the `rejected` count) |
| POST | `/api/switch?target=llm\|image\|video\|audio\|music\|tela\|none` | switch explicitly; accepts legacy values `comfy`→`image`, `strata`→`llm`; failure returns 503 + `Retry-After` |
| POST | `/api/unload` | equivalent to `target=none` (unload everything) |
| POST | `/api/probe?backend=` | probe now (still backend-dimensioned: `comfy` / `strata` / `musicgen` / `tela`) |
| GET | `/api/service-templates` | `{"templates":[...]}`: the 7 service templates (id / label / hint / backend / category) |
| GET | `/api/services` | service list (name / label / port / base / protocol fields / priority / need_free_mib / max_inflight / max_queue / sniff / enabled / owner / healthy / urls) |
| POST | `/api/services` | create a service (template + fields, hot-applied, see "Service management (console)") |
| PATCH | `/api/services/{name}` | edit a service (hot-applied via `cfg.patch`) |
| DELETE | `/api/services/{name}` | delete a service (if it is the owner: unload → stop proxy port → remove config) |
| GET/PUT | `/api/config` | read / hot-update config (allowlisted keys) |
| GET | `/api/stats` | cumulative call/switch stats (by category, with derived averages and success rate) |
| POST | `/api/stats/reset` | reset stats |
| GET | `/api/history?limit=` | switch history (`from` / `to` are category names, with `kind` = cross / same) |
| GET | `/api/vram` | VRAM usage: `{ok, gpu, detail, processes, per_process_memory, ts}`; `detail` comes from `nvidia-smi --query-gpu` (model / driver / used / free / total / utilization / temperature / fan / power), `processes` is the `nvidia-smi` process table (PID / type / process / VRAM); on Windows WDDM `per_process_memory=false` (per-process VRAM N/A) |
| GET | `/api/metrics` | Prometheus text metrics |
| GET | `/api/docs` | OpenAPI interactive docs |

Key `/api/metrics` metrics:

| Metric | Description |
| --- | --- |
| `arbiter_vram_free_mib` / `arbiter_vram_used_mib` | current GPU VRAM |
| `arbiter_owner{backend}` | backend currently holding the GPU (1 = holds, v0.2 semantics kept) |
| `arbiter_owner_category{category}` | category currently holding the GPU (1 = holds) |
| `arbiter_category_inflight{category}` | inflight requests per category |
| `arbiter_category_queue_len{category}` | waiting queue length per category |
| `arbiter_category_queue_wait_seconds{category}` | head wait seconds per category |
| `arbiter_category_requests_total{category,outcome}` | request count by category and outcome (outcome = ok / client_error / server_error / rejected) |
| `arbiter_detect_total{category,source}` | category decision count (source = port / sniff / sticky; when sniffing misses and falls back to the default category it is recorded as `port`) |
| `arbiter_batch_size{category}` | requests released by the last switch (to tune `batch_min`) |
| `arbiter_requests_total` / `arbiter_rejected_total` | in-process cumulative released / rejected counts (legacy dimension kept) |
| `arbiter_switches_total` / `arbiter_switch_failures_total` / `arbiter_switch_seconds_total` | cumulative switch counters (legacy dimension kept) |
| `arbiter_switch_count_total{from,to,result}` | cumulative by category direction and result |
| `arbiter_switch_kind_total{kind,result}` | cumulative by `cross` / `same` |
| `arbiter_switch_seconds_avg` | average switch duration |
| `arbiter_uptime_seconds` | process uptime |

> Counters emitted per label combination (`arbiter_detect_total` / `arbiter_switch_count_total` /
> `arbiter_category_requests_total`) do not exist before the corresponding event happens, rather than starting at 0 —
> do not write alerts as "error if the metric is missing".

### Endpoint discovery from applications (recommended)

Applications do not need to hard-code ports. Connect to any proxy port and ask:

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
    "image": {"label": "Image generation", "backend": "comfy", "port": 18088, "sniff": true, "urls": [...]}
  }
}
```

Every proxy port gives the same answer (all categories), so a client that only knows the port it is connected to can discover every entry point.
The console's `/api/endpoints` returns the same structure, but is subject to `security.allow_admin_from` / `token`.

### `loaded`: does the backend actually hold VRAM

Strata's `/health` always returns `200`; what really tells the state is `loaded` in the body:

```json
{"status": "ok", "model": "qwen4-35b-a3b-ud-iq3_xxs", "loaded": false, "service": "strata"}
```

- `loaded: false` = the model is not loaded, **VRAM is actually free** (switching away from it does not have to wait the real 20–90 s).
- Arbiter probes every 10 s (`_monitor_loop`) and writes `loaded` / `model` / `at` into
  `status.backends[].last_probe`; that is the "Model" row in the console's "Backend processes" area;
- At startup and after every probe round Arbiter reconciles: **`owner_category` is empty but a backend reports `loaded: true`**
  (for example you loaded a model into Strata directly, outside Arbiter) → it is adopted as that category's owner,
  and an `owner_adopt` event is emitted. The reverse (occupied but `loaded: false`) is **not released automatically**,
  so a manual switch that has not sent a request yet does not lose its owner to the reconcile loop.

- **For tela, `loaded` is called `vram_loaded`**: `/health` returns `vram_loaded: true/false` (whether it is resident in VRAM).
  `Service.probe()` falls back to reading it when the body has no `loaded`; the rest of the semantics are the same
  (adopt / reconcile logic is identical); its `busy_fields` are `jobs_in_progress` and `jobs_queued`
  (`busy_path` left empty → reuse `health_path`, see "The two kinds of switch" below).

## Service management (web console)

The console starts from **empty**: `config.json` may hold **0 services** (`backends` / `categories` / `listen.categories` all `{}`);
the process still starts the admin port (18099), just with no proxy ports; `categories` in `/api/status` is an empty array.
The console shows a "No services yet" onboarding card plus a large "+ Add service" button — open the wizard, pick a template and
fill in `name` / `label` / `base` to create a service; it takes effect **immediately** (no restart).

> The repository only ships a sanitized example `config.example.json`; the local `config.json` is gitignored.
> On first deployment run `copy config.example.json config.json` and restart.

### The 7 wizard templates

`GET /api/service-templates` returns `{"templates":[...]}`: 7 templates (`id` / `label` / `hint` / `backend` / `category`):

| Template id | Name | Protocol (probe / busy check / unload) | category defaults (priority / need_free_mib / max_inflight / max_queue / sniff) |
| --- | --- | --- | --- |
| `text2image` | Text-to-image | ComfyUI protocol: `/system_stats` + `/api/queue` + `/api/free` | 80 / 12000 / 2 / 64 / true |
| `text2video` | Text-to-video | Same as text-to-image | 60 / 12000 / 1 / 16 / false |
| `llm` | LLM | `/health` + `/unload?wait=1`, no busy check | 100 / 12000 / 4 / 64 / false |
| `tts` | Speech synthesis | Same as text-to-image | 40 / 8000 / 2 / 64 / false |
| `music` | Music generation | `/health` + `/unload?wait=1`, no busy check | 50 / 9000 / 1 / 16 / false |
| `tela` | Tela video | `/health` `jobs_in_progress` / `jobs_queued` busy check + `/free` | 55 / 12000 / 1 / 16 / false |
| `generic` | Generic service | `/health` + `/unload`, no busy check | 50 / 8000 / 1 / 16 / false |

The `backend` fields of each template (fields not listed use defaults: `unload_body={}`, `free_body={}`, `free_path=""`, `busy_path=""`):

| Template | `health_path` | `unload_path` | `unload_body` | `busy_path` | `busy_fields` | `free_path` | `free_body` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `text2image` / `text2video` / `tts` | `/system_stats` | `/api/free` | `{"unload_models": true, "free_memory": true}` | `/api/queue` | `["queue_running","queue_pending","running","pending"]` | `/api/free` | `{"unload_models": true, "free_memory": true}` |
| `llm` / `music` | `/health` | `/unload?wait=1` | `{}` | `""` | `[]` | `""` | `{}` |
| `tela` | `/health` | `/free` | `{}` | `""` | `["jobs_in_progress","jobs_queued"]` | `""` | `{}` |
| `generic` | `/health` | `/unload` | `{}` | `""` | `[]` | `""` | `{}` |

### Service management API

| Method | Path | Description |
| --- | --- | --- |
| GET | `/api/service-templates` | `{"templates":[...]}`: 7 templates (`id` / `label` / `hint` / `backend` / `category`) |
| GET | `/api/services` | `{"services":[{name,label,port,base,health_path,unload_path,busy_fields,free_path,priority,need_free_mib,max_inflight,max_queue,sniff,enabled,owner,healthy,urls}]}` |
| POST | `/api/services` | Create a service (see below), 200 → `{"ok":true,"service":{...}}` |
| PATCH | `/api/services/{name}` | Change `label` / `priority` / `need_free_mib` / `max_inflight` / `max_queue` / `base` / path and protocol fields (goes through `cfg.patch`, applied hot); 200 → `{"ok":true,"service":{...}}`; 404 if missing |
| DELETE | `/api/services/{name}` | Delete a service, 200 → `{"ok":true,"name":...}`; 404 if missing |

Body of `POST /api/services`:

| Field | Required | Description |
| --- | --- | --- |
| `name` | yes | Service name, `^[a-z][a-z0-9_-]{1,31}$`; must not clash with an existing name (409), must not be `none` (400) |
| `label` | no | Display name (category label); default = the template's label, or `name` when no template was given |
| `template` | no | Template id: `text2image` / `text2video` / `llm` / `tts` / `music` / `tela` / `generic`; when given, its `backend` / `category` defaults are used |
| `base` | yes | Service address, must start with `http(s)://` |
| `port` | no | Proxy port; auto-assigned when omitted |
| `priority` / `need_free_mib` / `max_inflight` / `max_queue` / `sniff` | no | Category-level fields, default from the template |
| `health_path` / `unload_path` / `unload_body` / `busy_path` / `busy_fields` / `free_path` / `free_body` | no | Service protocol fields, default from the template; when the template has none the defaults are (`health_path=/health`, `unload_path=/unload`, `busy_fields=[]`, `unload_body={}`, `free_body={}`, `free_path=""`, `busy_path=""`) |

Example (only the required fields; everything else comes from the `generic` template):

```json
{
  "name": "foo",
  "label": "Foo generation",
  "template": "generic",
  "base": "http://127.0.0.1:9999"
}
```

Three places are written at once and applied **hot**: `backends.<name>`, `categories.<name>` (`{backend: name, label, priority, need_free_mib,
max_inflight, max_queue, sniff, enabled: true}`), `listen.categories.<name> = port`; then the proxy port is started and the queue / backend
is added to Arbiter — **no restart needed**.

**Automatic port assignment**: when `port` is omitted, start at **18080** and take the first port that is neither an existing value in
`listen.categories` nor equal to `listen.admin` (upper bound 18199); an explicit `port` that clashes with another category / admin → 409.

**Delete**: `DELETE /api/services/{name}` — if the service is currently the owner (holding the GPU), first `unload_all()`
(unload + release the owner), then stop its proxy port and remove it from `config.json` and the running Arbiter (the port is
released with it); a missing service → 404.
Deleting also clears the `auto_unload.categories.<name>` override; if `detect.default_category` points at the deleted category
it is re-pointed to another category automatically.

After create / edit / delete, SSE pushes `service_added` / `service_updated` / `service_removed` events.
Errors return 400 / 404 / 409 + `{"error": "..."}`.

## How it works

![Owner state machine: Idle → Serving → Draining → Releasing → Waiting VRAM → Probing → back to Serving](docs/diagrams/en/owner-state-machine.svg)

> Figure 2 · Owner state machine: only one owner holds the GPU at a time; it returns to "Serving" only after the health probe passes, and goes back to "Idle" once it has been idle longer than `idle_unload_s`.

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Acquiring: request arrives (category = X)
    Acquiring --> Serving: owner_category == X
    Acquiring --> Draining: switch required
    Draining --> Releasing: inflight reaches zero + ComfyUI queue empty
    Releasing --> WaitingVRAM: /unload (cross-backend) or /api/free (same-backend)
    WaitingVRAM --> Probing: free >= categories[X].need_free_mib
    Probing --> Serving: health probe passes
    Serving --> Serving: same-category request, under max_inflight
    Serving --> Draining: request of another category
    Serving --> Idle: idle longer than idle_unload_s
```

Five invariants (kept in sync with the comment at the top of `arbiter/core.py`):

1. There is only one `owner_category` at a time, and the invariant `owner_backend == categories[owner_category].backend` holds;
2. A backend is never unloaded while it has inflight requests > 0 (drain first; on timeout answer 503 instead of interrupting a generation);
3. Unload actions are idempotent, and a backend that is not running counts as already yielded (does not block the switch);
4. Every wait is bounded — on timeout raise `503 + Retry-After`, the client just retries; nothing ever hangs forever;
5. A single scheduler coroutine decides "who gets the GPU next" (single writer), so concurrent switches cannot interrupt each other.

**The ComfyUI detail**: `POST /prompt` returns immediately and the job runs in the background, so counting HTTP requests is not enough.
Arbiter polls `GET /api/queue` (`busy_fields`) until both `queue_running` and `queue_pending` are empty, and only then sends `/api/free`;
otherwise it would interrupt an image that is still sampling.

**The Strata detail**: `POST /unload?wait=1` returns **409** while a request is in flight. Arbiter treats that as "not free yet" and
retries until `drain_timeout_s` — a long answer being generated is never cut off.

> All of these differences are expressed as **config fields** (`busy_fields` / `unload_path` / `free_path` / `unload_body`); there is no
> branch on backend name in the code — any service that provides `/health` + `/unload` (or whatever paths it configures) behaves the same,
> see "Onboarding a new service (service protocol)".

**Granularity of cross-backend drain**: inflight counts are aggregated **per backend** (`backend_inflight`), not per category —
under the same backend `image` and `audio` are different categories but share one process, so both must be empty before unloading.

### The two kinds of switch

![The 7 steps of a cross-backend switch: request arrives at the proxy port → category decided → queued → drain → unload the other side → wait for VRAM → probe, then forward](docs/diagrams/en/switch-flow.svg)

> Figure 3 · One cross-backend switch (7 steps): from the request arriving at the proxy port to forwarding it to the backend after the health probe passes.

| Kind | When | Action | Measured cost | Statistics |
| --- | --- | --- | --- | --- |
| **Cross-backend** | `llm` ↔ `image`/`video`/`audio` | Unload the other service (`drain` → `POST unload_path`, e.g. `/unload?wait=1` / `/api/free`) → wait for VRAM → probe | 20–90 s | `kind=cross` |
| **Same-backend, different category** | `image` ↔ `video` ↔ `audio` | Lightweight free (`drain` → `POST free_path`, falling back to `unload_path` when `free_path` is not configured) → wait for VRAM → probe, **the process is left alone** | 5–15 s | `kind=same` |

The action is decided entirely by the service protocol fields of `backends.<name>` (`health_path` / `unload_path` / `unload_body` / `busy_path` /
`busy_fields` / `free_path` / `free_body`, see "Onboarding a new service (service protocol)") — there is no branch on backend name in the code.

`tela` is a separate process (`127.0.0.1:8765`): between it and any other category the switch is **cross-backend** — drain first
(`busy_fields` = `jobs_in_progress` / `jobs_queued`, `busy_path` empty → read `/health`), then `POST /free` (body `{}`).

The full sequence for a same-backend category change (using the `comfy` configuration as the example; other services follow their own `busy_fields` / `free_path` / `free_body` / `health_path`):

1. Wait until the inflight requests of `owner_category` reach zero (`drain_timeout_s`);
2. Wait until the other side's queue is empty (any non-empty `busy_fields` means busy; for comfy both running and pending in `/api/queue` are 0);
3. `POST {base}{free_path}` (body = `free_body`; for comfy that is `/api/free` + `{"unload_models": true, "free_memory": true}`);
4. Poll VRAM until free ≥ `categories[target].need_free_mib` (`vram_timeout_s`);
5. `GET {base}{health_path}` health probe (for comfy that is `/system_stats`);
6. `owner_category = target`.

Step 2 cannot be skipped: `POST /prompt` returns immediately and the job runs in the background, so counting only HTTP inflight requests
would interrupt an image that is still sampling.

### Auto-unload policy (auto_unload)

Whether VRAM is unloaded automatically is governed by the top-level config section `auto_unload` (in old configs without this key every
scenario defaults to on, for backward compatibility).
4 switches plus per-category overrides:

| Key | Scenario | Behaviour when off |
| --- | --- | --- |
| `enabled` | Master switch | When `false`, **all** auto-unload scenarios count as off |
| `switch_cross` | Cross-backend switch: unload the other backend's process (`_release_backend`) | Do not unload the other process, just wait for VRAM |
| `switch_same` | Same-backend category change: `free()` only releases VRAM | Do not send `/api/free`, just wait for VRAM |
| `idle` | Idle auto-unload (together with `idle_unload_s`) | Do not unload even past the idle threshold; `idle_unload_s=0` still turns it off |

Resolution priority (`scene_enabled(cfg_data, scene, category)` in `arbiter/config.py`, the single implementation):

1. `auto_unload` missing (old config) → `True` (backward compatible);
2. `auto_unload.enabled == false` → `False` (master switch, one vote vetoes);
3. A `category` was given and `auto_unload.categories[category]` explicitly sets that `scene` → use the category's value;
4. Otherwise use `auto_unload.<scene>` (default `True`).

That is: **`enabled` master switch > category override > global scenario switch** — the master switch is a veto and a category override
cannot flip it. `Config.auto_unload_enabled(scene, category=None)` is its facade method.

Per-category overrides only list the scenarios they override; the rest inherit the global value:

```jsonc
"auto_unload": {
  "enabled": true,          // master switch: false ⇒ all auto-unload scenarios off
  "switch_cross": true,     // cross-backend switch: unload the other process
  "switch_same": true,      // same-backend category change: free() VRAM only
  "idle": true,             // idle auto-unload (with idle_unload_s; 0 still turns it off)
  "categories": {           // per-category overrides (keys must be existing category names)
    "video": { "idle": false }   // e.g. no idle unload for video, everything else inherited
  }
}
```

- The keys of `categories` must be existing category names in `data["categories"]`; the value only accepts `switch_cross` / `switch_same` / `idle`,
  and they must be bool (0/1 or strings are rejected by `Config.validate()`).
- The switches only govern the *automatic* paths: **a manual `POST /api/unload` (`unload_all()`) always runs, unaffected by `auto_unload`**.
- Turning a switch off only skips the unload action itself, it does **not bypass the VRAM gate**: a cross-backend switch that skips unloading still does `_set_owner(None)` + `await _wait_vram(target)`;
  a same-backend switch that skips `free()` still does `await _wait_vram(target)`. If VRAM is insufficient it waits `vram_timeout_s` and then answers 503 — that is expected.
- **`before_load` (free VRAM before loading) is out of scope**: it is a native hook on the Strata side (the `before_load` command in
  `strata-<model>.json`, calling `scripts/free_comfy.ps1`), invoked by Strata itself; the arbiter code has no corresponding implementation,
  so it is **not covered by `auto_unload`** (see "Stacking with native Strata features").

### Queueing and scheduling

One queue per category (`CategoryQueue`); `max_inflight` bounds concurrency, `max_queue` bounds the backlog.
The decision order of the scheduler `pick_candidate()` (`arbiter/core.py`):

1. **Cooldown**: do not switch if less than `cooldown_s` since the last switch, unless the candidate has a higher priority;
2. **Batching**: some queue length ≥ `batch_min` → pick it (the switch cost is amortised over the whole batch);
3. **Window elapsed**: some queue's head wait ≥ `batch_window_s` → pick it (the long tail is not pushed back forever);
4. **Starvation guard**: any queue waiting longer than `starvation_s` → forced in;
5. **Priority**: when none of the above applies, pick the non-empty queue with the highest `priority`.

Backpressure: exceeding `max_queue` answers `429 + Retry-After: 5` immediately; a head wait past `queue_timeout_s` raises `503 + Retry-After: 15`.

### 18088 content sniffing and prompt_id stickiness

`18088` is both image's explicit entry point and the gateway's only exit, so it has to tell image / video / audio apart by itself:

- Only applies to `POST /prompt` (`content-type` contains `json`): reads the `class_type` of every node in the workflow and
  **prefix-matches** it category by category against `detect.rules` (case-insensitive, `audio` before `video`);
- A hit assigns that category (`source=sniff`); if nothing matches it falls back to `detect.default_category` (default `image`, `source=port`);
- A parse failure / non-JSON / empty body **never rejects the request**; it just falls back to the port's default category;
- After `/prompt` returns 2xx, `prompt_id -> category` is written into the sticky table (TTL `detect.sticky_ttl_s`, LRU `detect.sticky_max`),
  so subsequent `/history/{id}` and `/view?filename=` calls match by id (`source=sticky`) and a polling loop does not mistake a running
  audio job for an image job and pay another 5–15 s switch;
- `18081` / `18082` are explicit entry points and **do no sniffing**: the port is the category, zero ambiguity.

Turning sniffing off: `detect.enabled=false` (global) or `categories.<c>.sniff` set to false for one category (per port).

### Zero-change contract with the gateway

| Gateway behaviour | What Arbiter relies on |
| --- | --- |
| `comfyui.base_url = http://127.0.0.1:18088` | 18088 must be a compatible entry point with sniffing |
| Submits `POST /prompt`, body is an API-format workflow | Sniffing reads `class_type` |
| Polls `GET /history/{prompt_id}` | The sticky table matches by prompt_id |
| Fetches files with `GET /view?filename=&subfolder=&type=` | The sticky table matches by filename / stem (optional) |
| Audio templates use `IndexTTSEngineNode` + `SaveAudio` | The sniffing rules must include these two node names |

## Configuration reference

> The repo ships a sanitized example `config.example.json` (6 services); the local `config.json` is gitignored.
> To start with an empty console: set `backends` / `categories` / `listen.categories` to `{}`, or delete all services in the console.
> Below is a complete example **filled with all 6 template services** — copy it or use it as a reference.

```jsonc
{
  "listen":  {
    "host": "127.0.0.1",
    "admin_host": "",                          // empty = same as host
    "admin": 18099,
    "categories": { "llm": 18080, "image": 18088, "video": 18081, "audio": 18082,
                    "music": 18083, "tela": 18084 },
    "comfy": 18088,                            // v0.2 alias: derives the image port when categories is missing
    "strata": 18080                            // same: derives the llm port
  },
  "categories": {
    "llm":   { "backend": "strata", "label": "LLM",      "priority": 100,
               "need_free_mib": 12000, "max_inflight": 4, "max_queue": 64,
               "sniff": false, "enabled": true },
    "image": { "backend": "comfy",  "label": "Image generation", "priority": 80,
               "need_free_mib": 12000, "max_inflight": 2, "max_queue": 64,
               "sniff": true,  "enabled": true },   // only 18088 enables sniffing by default
    "video": { "backend": "comfy",  "label": "Video generation", "priority": 60,
               "need_free_mib": 12000, "max_inflight": 1, "max_queue": 16,
               "sniff": false, "enabled": true },
    "audio": { "backend": "comfy",  "label": "Speech synthesis", "priority": 40,
               "need_free_mib": 8000,  "max_inflight": 2, "max_queue": 64,
               "sniff": false, "enabled": true },
    "music": { "backend": "musicgen", "label": "Music generation", "priority": 50,
               "need_free_mib": 9000,  "max_inflight": 1, "max_queue": 16,
               "sniff": false, "enabled": true },
    "tela":  { "backend": "tela",   "label": "Tela video", "priority": 55,
               "need_free_mib": 12000, "max_inflight": 1, "max_queue": 16,
               "sniff": false, "enabled": true }
  },
  "detect": {
    "enabled": true,                 // global switch; sniffing runs only when this and categories.<c>.sniff are both true
    "default_category": "image",     // fallback category when sniffing fails (must be a known category)
    "sticky_ttl_s": 600,             // sticky TTL for prompt_id -> category
    "sticky_max": 512,               // sticky table capacity (LRU)
    "rules": {                       // matched in insertion order (audio first); node-name prefixes, case-insensitive
      "audio": ["IndexTTSEngineNode", "UnifiedTTSTextNode", "CosyVoiceEngineNode",
                "Qwen3TTSEngineNode", "F5TTSEngineNode", "SaveAudio"],
      "video": ["MiniMaxH3", "LTXVScheduler", "WanVideo", "SVD", "SaveVideo"]
    }
  },
  "backends": {
    "comfy": {
      "label": "ComfyUI",
      "base": "http://127.0.0.1:8188",      // the real backend
      "ws": "ws://127.0.0.1:8188",          // WebUI progress channel
      "health_path": "/system_stats",       // health probe: GET {base}{health_path}
      "busy_path": "/api/queue",            // busy check: GET {base}{busy_path}
      "busy_fields": ["queue_running", "queue_pending", "running", "pending"],   // any non-empty / non-zero / True means busy
      "unload_path": "/api/free",           // unload: POST {base}{unload_path}
      "unload_body": { "unload_models": true, "free_memory": true },   // JSON body of the unload POST
      "free_path": "/api/free",             // lightweight free (same-backend class switch): POST {base}{free_path}
      "free_body": { "unload_models": true, "free_memory": true },
      "need_free_mib": 12000,               // free VRAM required before switching to it (legacy field, calibrated per category)
      "gpu": 0
    },
    "strata": {
      "label": "Strata",
      "base": "http://127.0.0.1:8081",
      "health_path": "/health",
      "unload_path": "/unload?wait=1",
      "unload_body": {},
      "busy_fields": [],                     // no busy check (when busy, retry 409 until the deadline)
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
      "base": "http://127.0.0.1:8765",       // tela serve (standalone process)
      "health_path": "/health",             // health probe; the body reports vram_loaded for VRAM residency
      "busy_fields": ["jobs_in_progress", "jobs_queued"],   // busy check (busy_path empty -> reuse health_path)
      "unload_path": "/free",               // unload; drain first until jobs_in_progress/jobs_queued are both 0
      "unload_body": {},
      "need_free_mib": 12000,
      "gpu": 0
    }
  },
  "switch": {
    "queue_timeout_s": 900,   // queue timeout
    "drain_timeout_s": 300,   // max wait for the other side's requests to finish
    "vram_timeout_s": 90,     // max wait for VRAM to be reclaimed
    "probe_timeout_s": 120,   // max wait for the target backend to become healthy
    "poll_s": 0.5,
    "batch_min": 3,           // switch once the queue is long enough: the switch cost is amortized over the batch
    "batch_window_s": 5,      // switch once the head has waited this long: avoids starving the long tail
    "cooldown_s": 30,         // cooldown right after a switch (high priority may override)
    "starvation_s": 120,      // force any queue up after waiting this many seconds
    "same_backend_grace_s": 3 // merge window for same-backend class switches (config only for now, see below)
  },
  "idle_unload_s": { "comfy": 0, "strata": 300, "music": 600, "tela": 0 },   // 0 = disabled; category names also work
  "auto_unload": {                          // auto-unload switch group (old configs lack this key -> every scene defaults to on)
    "enabled": true,                        // master switch: false ⇒ all auto-unload scenes off (manual POST /api/unload unaffected)
    "switch_cross": true,                   // whether to unload other backend processes on a cross-backend switch
    "switch_same": true,                    // whether to free() VRAM on a same-backend class switch
    "idle": true,                           // whether idle auto-unload is active (with idle_unload_s; 0 still disables it)
    "categories": {}                        // per-category overrides: {"<category>": {"switch_cross": bool, "switch_same": bool, "idle": bool}}
  },
  "ui": { "sample_interval_s": 1.0, "history_points": 180 }
}
```

`idle_unload_s` accepts two kinds of keys: `comfy` / `strata` (v0.2 compatibility, per backend) and
`llm` / `image` / `video` / `audio` / `music` / `tela` (per category, **preferred**). If no category key is present it falls back to the backend key.

`auto_unload` is the switch group for auto-unload (4 switches + per-category overrides; priority: `enabled` master switch > category override > global).
A manual `POST /api/unload` is not affected by it; see "Auto-unload policy (auto_unload)" for details.

Keys of `auto_unload.categories` must be category names that already exist in `categories` above; the only keys allowed inside a value are `switch_cross` / `switch_same` / `idle`.

> `switch.same_backend_grace_s` is currently only wired into the config and the hot-reload whitelist — **the scheduler does not consume it yet**:
> same-backend class switching is actually governed by `batch_min` / `batch_window_s` / `cooldown_s`.
> The key is kept for alignment with design doc §7.4, so adding the implementation later needs no config schema change.

Hot-reloadable (via the matching console form or `PUT /api/config`):

- `backends.*`: `label` / `base` / `ws` / `health_path` / `busy_path` / `busy_fields` /
  `free_path` / `free_body` / `unload_path` / `unload_body` / `gpu` / `need_free_mib`;
- `categories.<c>`: `label` / `need_free_mib` / `max_inflight` / `max_queue` / `priority`;
- the four timeouts in `switch.*` plus `batch_min` / `batch_window_s` / `cooldown_s` / `starvation_s` /
  `same_backend_grace_s`;
- `detect.enabled` / `detect.default_category` / `detect.sticky_ttl_s` / `detect.rules.audio` /
  `detect.rules.video`;
- `idle_unload_s.<category-or-backend>`, `security.token` / `allow_admin_from`;
- `auto_unload.enabled` / `auto_unload.switch_cross` / `auto_unload.switch_same` / `auto_unload.idle`,
  and `auto_unload.categories.<category>.<switch_cross|switch_same|idle>` (the category must be an existing name in `categories`).

**File edit + restart only**: `listen.*` (listen address / port), `categories.<c>.backend` (changing the backend changes the topology),
`categories.<c>.sniff` / `enabled` (whether the port is served, whether sniffing is on).

### How to calibrate `need_free_mib`

`need_free_mib` is now calibrated **per category** (`categories.<c>.need_free_mib`); the backend-level
`backends.<n>.need_free_mib` is only used for legacy config derivation:

| Category | How to calibrate | Reference value |
| --- | --- | --- |
| `llm` | Run Strata with the longest context, then read used | 12000 |
| `image` | Run one Qwen-Image generation, then read used | 12000 |
| `video` | Run one MiniMax H3 job, then read used | 12000 |
| `audio` | Run one IndexTTS synthesis, then read used (measured 7.5 GB) | 8000 |
| `music` | Run one MusicGen generation, then read used | 9000 |
| `tela` | Run one MiniMax H3 ref2va job, then read used (resident 8.7 GiB, peak 13.96 GiB) | 12000 |

```powershell
# Run only a workflow of the target category; after one load / synthesis:
nvidia-smi --query-gpu=memory.total,memory.used --format=csv,noheader,nounits
```

Take "total VRAM − the category's peak" plus 800–1500 MiB of headroom. Its meaning is **confirming the other side really gave VRAM back**,
not reserving VRAM for the backend. Set it too high and every wait times out (`503 VRAM wait timeout`); set it too low and you get OOM.
`audio` uses 8000 (not the image's 12000), otherwise every switch to audio idles for a few extra seconds.

## Adding a new service (service protocol)

**There is no branch on backend name anywhere in the code**: `comfy` / `strata` / `tela` / `musicgen` are just four entries in `config.json`.
The `Service` class in `arbiter/service.py` only looks at fields (`health_path` / `unload_path` / `busy_fields` / …),
so adding a new service = writing one config entry in `config.json`, **no code change**.

### Protocol: one service = one HTTP endpoint

| Required/Optional | Request | Semantics |
| --- | --- | --- |
| Required | `GET {base}{health_path}` | Health probe. HTTP < 500 counts as ok; in the JSON body `loaded` (preferred) / `vram_loaded` says whether VRAM is occupied, `model` is the model name (optional) |
| Required | `POST {base}{unload_path}` | Unload VRAM (body = `unload_body`). 2xx = success; **409 = busy** (retry until the deadline); **404/405 = endpoint missing** (treated as already unloaded); any other ≥400 only logs a warning, never raises; request errors only log a warning, never raise (unload must be idempotent and non-fatal) |
| Optional | `GET {base}{busy_path}` | Busy check. If any field listed in `busy_fields` in the response JSON is "non-empty / non-zero / True", the service is busy |

Details:

- Empty `busy_fields` ⇒ the service **has no busy check**: `busy()` returns `None`, `drain()` returns immediately (no waiting, go straight to unload).
- Empty `busy_path` ⇒ reuse `health_path` (`tela` works this way: the `jobs_in_progress` / `jobs_queued` in `/health` double as the busy check).
- Busy response is not a dict / parse failure / request error ⇒ `busy()` returns `None` (undecidable, let it through as not busy).
- `drain`: `ConnectError` / `ConnectTimeout` ⇒ the service is not up, treat as already released and return; any other exception ⇒ log a warning and keep waiting as busy;
  `busy()` is `True` ⇒ sleep 1s and probe again; `False` or `None` (undecidable) ⇒ return; still busy at the deadline ⇒ `SwitchError(503, "{label} still has tasks; refusing to unload to avoid interrupting generation", retry=20)`.
- `unload`: `<400` returns; `409` ⇒ sleep 1s and retry until the deadline, then raise `SwitchError(503, "{label} is still generating; cannot unload", retry=15)`;
  `404/405` ⇒ treat as already unloaded; any other `≥400` / request error ⇒ log a warning only, never raise.
- `release` = `drain` + `unload` (cross-backend switch); `free` = `drain` + (`free_path` non-empty ? `POST {base}{free_path}` (`free_body`) : `unload`) (same-backend class switch).
- Compatibility names: `has_pending()` = `busy()`; `_comfy_idle()` is a thin delegate to `drain()` (used by older tests).

### Config fields (`backends.<name>`)

All have defaults: when an old config is missing fields, `deep_merge(DEFAULTS, raw)` fills them in automatically; a new service only needs to write the keys it changes.

| Field | Default | Meaning |
| --- | --- | --- |
| `base` | required | http(s) address |
| `health_path` | `/health` | health probe path |
| `unload_path` | `/unload` | unload path |
| `unload_body` | `{}` | JSON body of the unload POST |
| `busy_path` | `""` = use `health_path` | busy-check path |
| `busy_fields` | `[]` | list of busy-check field names; empty = this service has no busy check |
| `free_path` | `""` | lightweight free path (same-backend class switch); empty = falls back to `unload` |
| `free_body` | `{}` | JSON body of the lightweight free POST |
| `label` | backend name | display name (console / logs / error messages) |
| `ws` | `""` | WebUI progress channel (optional; only services with a ws channel like ComfyUI need it) |
| `gpu` | `0` | which GPU the VRAM probe uses (pynvml index) |
| `need_free_mib` | `0` | legacy field, only used to derive `categories.<c>.need_free_mib` for old configs (now calibrated per category) |

> `Config.validate` rejects: `base` must be an http(s) URL, `label` non-empty, `health_path` non-empty and starting with `/`;
> `busy_path` / `free_path` may be empty strings (empty = fallback semantics); `unload_body` / `free_body` must be JSON objects;
> `busy_fields` must be a list of strings (elements non-empty).

The four existing backends are just four configs over this field set:

| Backend | `health_path` | `unload_path` | `unload_body` | `busy_path` | `busy_fields` | `free_path` | `free_body` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `comfy` | `/system_stats` | `/api/free` | `{"unload_models": true, "free_memory": true}` | `/api/queue` | `["queue_running","queue_pending","running","pending"]` | `/api/free` | `{"unload_models": true, "free_memory": true}` |
| `strata` | `/health` | `/unload?wait=1` | `{}` | `""` | `[]` | `""` | `{}` |
| `tela` | `/health` | `/free` | `{}` | `""` (= `health_path`) | `["jobs_in_progress","jobs_queued"]` | `""` | `{}` |
| `musicgen` | `/health` | `/unload?wait=1` | `{}` | `""` | `[]` | `""` | `{}` |

- `comfy`'s `free_path` equals its `unload_path` (same-backend class switch only hits `/api/free`, the process is left alone); `busy_fields` also lists `running` / `pending` (for compatibility with the older `/api/queue` field names).

- `tela` leaves `busy_path` empty → busy is read from `jobs_in_progress` / `jobs_queued` on `/health`.
- `strata` / `musicgen` do not report busy (`busy_fields: []`); an unload that hits 409 retries until `drain_timeout_s`.

### Step-by-step onboarding

1. **Add an entry to `backends` in `config.json`** (at minimum `base` + `label` + `health_path`; `unload_path` defaults to `/unload`):

   ```jsonc
   "foo": {
     "label": "Foo",
     "base": "http://127.0.0.1:9999",
     "health_path": "/health",
     "unload_path": "/unload"
   }
   ```

   Add `busy_path` + `busy_fields` if the service reports busy; add `free_path` + `free_body` for a lightweight
   same-backend class switch; add `unload_body` if the unload POST needs a body.
2. **Add an entry to `categories`**: point `backend` at it, and set `label` / `priority` / `need_free_mib` / `max_inflight` / `max_queue` / `sniff` / `enabled`:

   ```jsonc
   "foo": { "backend": "foo", "label": "Foo generation", "priority": 70,
            "need_free_mib": 12000, "max_inflight": 1, "max_queue": 16,
            "sniff": false, "enabled": true }
   ```

   Then give it a unique proxy port in `listen.categories` (e.g. `"foo": 18085`; it must not collide with any other category or with `admin`).
3. **Restart arbiter** (`listen.*`, `categories.<c>.backend` / `sniff` / `enabled` are "edit the file and restart" only);
   `backends.*` paths / `busy_fields` / `unload_body` and similar fields are hot-reloadable (`PUT /api/config`).
4. **Verify**: `POST /api/probe?backend=foo` for the health probe, `POST /api/switch?target=foo` to try a switch, and look at the console's "Backend processes" area.

> One more constant table is keyed by backend name: `GENERATE_PATHS` in `arbiter/api.py` — which paths count as generation requests.
> For a new service to take part in queueing / switching, add its generation request paths to `GENERATE_PATHS`; an unregistered backend falls back to the `comfy` rules
> (only `POST /prompt` counts, see "Counting rules"). This is a business whitelist, not a behavior branch for unload / busy detection.
> If the new service runs on 18088 and also needs content sniffing, configure `detect.rules` as well.

## Deployment

### Windows (Task Scheduler, auto-start at boot)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-windows-task.ps1
# Uninstall: Unregister-ScheduledTask -TaskName GpuArbiter -Confirm:$false
```

### Windows firewall and interpreter path (pitfall notes)

Symptom: `http://127.0.0.1:18099` opens on this machine, but other PCs cannot open `http://192.0.2.10:18099`.

Check two things, in this order:

```powershell
# 1) Is the service actually listening
Get-NetTCPConnection -State Listen | ? LocalPort -in 18080,18088,18099
# 2) The firewall allows by program path — see which python.exe is on the whitelist
Get-NetFirewallRule -Direction Inbound -Enabled True -Action Allow |
  % { $a = $_ | Get-NetFirewallApplicationFilter; if ($a.Program -match 'python') { $a.Program } }
```

**Key point**: the Windows firewall's "Python" allow rules are per exact path (e.g. `C:\python313\python.exe`).
The `.venv\Scripts\python.exe` inside a venv is an **independent copy**, so the path does not match → inbound packets are silently dropped (localhost tests still pass, which makes this easy to misdiagnose).

Two fixes:

| Option | What to do | Cost |
| --- | --- | --- |
| A. Use an already-allowed interpreter | `scripts\start-arbiter.ps1` automatically picks an interpreter that has the dependencies installed and is on the firewall whitelist | Dependencies must be installed for that interpreter |
| B. Add a rule for the ports | Run `scripts\open-firewall.ps1` as administrator | Needs UAC, but the venv keeps working |

Use this script for day-to-day start/stop (it picks the interpreter, writes to `logs\`, and prints the LAN addresses):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1          # start
powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Status  # status
powershell -ExecutionPolicy Bypass -File scripts\start-arbiter.ps1 -Stop    # stop
```

Verify that cross-machine access really works (from another machine):

```bash
curl -s -m 5 http://192.0.2.10:18099/api/health
```

### Linux (systemd)

```bash
sudo cp scripts/arbiter.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now arbiter
journalctl -u arbiter -f
```

### Stacking with Strata native capabilities (recommended)

Also enable the three settings in `strata-<model>.json`, so VRAM is freed automatically even when a request bypasses the gateway and hits Strata directly:

```jsonc
"idle_unload_s": 300,
"min_free_vram_mib": 12000,
"before_load": ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", "C:\\path\\to\\arbiter\\scripts\\free_comfy.ps1"],
"before_load_timeout_s": 180,
"before_load_strict": true
```

`scripts/free_comfy.ps1` checks the ComfyUI queue first and only calls `/api/free` when the queue is empty, so it never interrupts an image generation.

> `before_load` (free VRAM before loading) is a **native hook on the Strata side** (a command in `strata-<model>.json` that calls `scripts/free_comfy.ps1`),
> invoked by Strata itself; arbiter has no implementation of it, **does not manage it and it is not part of `auto_unload`**.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| The console shows "No services yet" and there is no proxy port | 0 services in the config (`backends` / `categories` empty) | Click "＋ Add service" and pick a template (takes effect immediately); or `copy config.example.json config.json` and restart |
| `503 timed out waiting for VRAM: image needs 12000 MiB, 900 MiB free` | The other side did not yield / this category's `need_free_mib` is too high | Check the category card in the console; `POST /api/probe`; lower `categories.image.need_free_mib` |
| `503 audio still has 1 request running` | A long-lived connection (SSE stream) has not finished | Expected behavior; wait for it to finish or raise `drain_timeout_s` |
| `503 ComfyUI queue still has tasks, refusing to unload` | A workflow is still sampling | Wait for the queue to drain; or `POST /interrupt` and retry |
| `503 strata unavailable (Connection refused)` | Wrong port (common: configured 8080, actual 8081) | `Get-NetTCPConnection -State Listen \| ? LocalPort -in 8080,8081` |
| WebUI connects but progress never moves | `websockets` is not installed | `pip install -e ".[ws]"`, or point the UI straight at 8188 |
| `502 xxx connection failed` | The backend process is not running | Start the backend; the gateway never starts the process |
| `429 xxx queue full (64), retry later` | The category's waiter count exceeds `max_queue` | Raise `max_queue`, or make the client serial / lower its concurrency (the gateway's `async:true` exists for exactly this case) |
| `503 audio queued for more than 900s` | The category's head wait exceeded `queue_timeout_s` | Check `/api/queues` for who is holding the GPU; if needed `POST /api/queues/clear?category=audio` |
| `503 audio queue was cleared by the admin` | Someone called `/api/queues/clear` | Expected behavior; just retry |
| TTS requests are classified as `image` | Sniff missed (node name not in `detect.rules`) | Check `source` in the console's "Sniff log": `port` means the sniff did not identify it; add the node name to `detect.rules.audio` |
| `audio` produces nothing for a long time | It is stuck behind image's long queue | `starvation_s` is the safety net; alternatively raise `categories.audio.priority` |
| `image ↔ audio` keep switching back and forth | `cooldown_s` / `batch_min` are too small | Raise `cooldown_s` (default 30s) and `batch_min` (default 3); watch `arbiter_switch_kind_total{kind="same"}` |
| Two backends keep switching back and forth (thrashing) | Alternating traffic + a too-short TTL | Raise `idle_unload_s`, or add caching / batching on the client; alternatively turn off `auto_unload.idle` |

Logs go to stdout; switch to `--log-level debug` to see every VRAM sample.

## Known limitations

1. **Single GPU**: one global mutex (`owner_category`); multi-GPU / MIG needs per-GPU grouping, which is not supported today.
2. **Switching has a cost, and it is asymmetric**: cross-backend 20–90 s (unload the process + reload), same-backend class switch 5–15 s (only `/api/free`).
   Frequent alternating traffic will thrash — `cooldown_s` / `batch_min` batching mitigates it, it does not eliminate it.
3. **Does not start backend processes**: it only unloads and waits, it never `spawn`s. ComfyUI / Strata / MusicGen / Tela must each stay resident (Strata can use `--lazy`).
4. **The proxy does not cache**: pure streaming pass-through, forwarding from the first byte; large bodies such as `/upload/image` are read fully into memory once.
5. **Sniffing is heuristic**: it only looks at `class_type` node name prefixes and does not parse workflow semantics. The rules are configurable, a miss falls back to the default category,
   and `detect.enabled=false` turns it off entirely.
6. **Authentication**: by default it only listens on `127.0.0.1`. Add reverse-proxy authentication before exposing it to the LAN.

## Repository layout

```
arbiter/
├── arbiter/
│   ├── config.py     # config loading / validation / hot-reload whitelist
│   ├── vram.py       # VRAM sampling: pynvml first, nvidia-smi as fallback
│   ├── core.py       # event bus, per-category queues + exclusive owner state machine + scheduling
│   ├── service.py    # Service protocol: probe / busy / drain / unload / free (config-driven, never looks at backend names)
│   ├── services.py   # service templates (7) + service management: create / delete / list / auto port assignment
│   ├── runtime.py    # runtime add/remove: start/stop the per-category uvicorn proxy ports (no restart)
│   ├── detect.py     # 18088 content sniffing (class_type) + prompt_id sticky table
│   ├── stats.py      # cumulative call/switch statistics (per category), flushed every 30s
│   ├── netinfo.py    # reachable address derivation (localhost / LAN URLs)
│   ├── tray.py       # system tray icon (optional pystray)
│   ├── api.py        # transparent proxy + admin API + SSE
│   └── __main__.py   # entry point: Runtime starts the admin port + each category proxy port
├── static/           # console (index.html / style.css / app.js / ui.js / services.js)
├── tests/            # unit tests that need neither a GPU nor real backends
├── scripts/          # free_comfy.ps1 / Task Scheduler / systemd
├── config.example.json  # sanitized example config (copy to config.json on first deploy)
└── config.json          # local deployment config (gitignored, not committed)
```

## Development

```bash
pip install -e ".[dev]"
pytest -q
ruff check .
```

## Design documents

| Document | Contents |
| --- | --- |
| [docs/MULTI_CATEGORY_SCHEDULING.md](docs/MULTI_CATEGORY_SCHEDULING.md) | Multi-category exclusive scheduling (LLM / Image / Video / Audio / Music / Tela): per-category queueing, the six-port topology, the two switch kinds (same-backend and cross-backend), 18088 content sniffing, the tela increment (§17) |

## License

MIT
