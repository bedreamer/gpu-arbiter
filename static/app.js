/* GPU Arbiter 控制台 —— 零依赖前端：轮询 + SSE，canvas 手绘显存曲线。
 * 类别（队列/并发/显存需求/优先级）与后端（物理进程/卸载方式）两层分开显示。
 * 本文件不含写死的类别或后端清单：类别卡片、显存虚线、队列面板、控制按钮、
 * 类别参数列、后端地址表单、访问地址全部由 /api/status + /api/config 渲染，
 * 新增类别/后端只改后端配置，前端零改动；CATEGORY_META 只在后端不报 label/color 时兜底。 */
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = { status: null, config: null, endpoints: null, live: false };

/* 只在老后端（v0.2）完全不报 categories 时兜底；正常情况下顺序来自 /api/status 与 /api/config。
 * 新类别（tela）也补在这里：降级/首屏未拉到 config 时至少能按这个顺序渲染完整一行。 */
const CATEGORY_ORDER = ['llm', 'image', 'video', 'audio', 'music', 'tela'];

/* 兜底展示信息（后端没给 label / color 时才用）。颜色用于类别卡片左边条与显存曲线虚线：
 * llm 蓝 / image 琥珀 / video 紫 / audio 青绿 / music 粉 / tela 青。
 * tela 取 #22d3ee（hue≈187），与 audio 的 #2dd4bf（hue≈172）隔开且更亮，深底可辨。
 * 未登记的新类别由 hashColor 落到 FALLBACK_COLORS，同名颜色稳定，不会撞成一片灰。 */
const CATEGORY_META = {
  llm: { label: 'LLM', backend: 'strata', color: '#60a5fa' },
  image: { label: '图像生成', backend: 'comfy', color: '#fbbf24' },
  video: { label: '视频生成', backend: 'comfy', color: '#a78bfa' },
  audio: { label: '语音合成', backend: 'comfy', color: '#2dd4bf' },
  music: { label: '音乐生成', backend: 'musicgen', color: '#f472b6' },
  tela: { label: 'Tela 视频', backend: 'tela', color: '#22d3ee' },
};
const FALLBACK_COLORS = ['#22d3ee', '#f59e0b', '#818cf8', '#34d399', '#fb7185', '#38bdf8', '#c084fc'];

const DETECT_SOURCE = { port: '端口', sniff: '嗅探', sticky: '粘性' };
/* 后端 history[].kind 的取值是 same / cross / boot（core.SwitchRecord）；
 * *_backend 是早期设计稿的叫法，保留兼容。 */
const SWITCH_KIND = {
  same: '同后端',
  cross: '跨后端',
  boot: '冷启动',
  same_backend: '同后端',
  cross_backend: '跨后端',
  unload: '卸载',
  none: '卸载',
};

/* ------------------------------ 小工具 ------------------------------ */
function esc(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

const fmtGiB = (mib) => (mib == null ? '—' : (mib / 1024).toFixed(1) + ' GiB');
const fmtMiB = (mib) => (mib == null ? '—' : Number(mib).toLocaleString() + ' MiB');
const fmtDur = (s) => {
  if (s == null) return '—';
  s = Math.round(s);
  if (s < 60) return s + 's';
  if (s < 3600) return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
  return Math.floor(s / 3600) + 'h ' + Math.floor((s % 3600) / 60) + 'm';
};
const fmtClock = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString() : '—');
const numOr = (v) => (v == null || Number.isNaN(Number(v)) ? null : Number(v));

function hashColor(name) {
  let h = 0;
  for (let i = 0; i < String(name).length; i++) h = (h * 31 + String(name).charCodeAt(i)) >>> 0;
  return FALLBACK_COLORS[h % FALLBACK_COLORS.length];
}
function catMeta(name) {
  return CATEGORY_META[name] || { label: name, backend: null, color: hashColor(name) };
}
/* 类别集合与顺序 = /api/status.categories（后端按 enabled_categories 顺序给）
 * + /api/config.categories 里有而 status 没给的；只有后端根本没报类别（老 v0.2）时才用
 * CATEGORY_ORDER 兜底 —— 新版空台明确报 0 个类别，不能再兜出 6 张幽灵卡。 */
function categoryOrder(rawList, cfgCats) {
  const names = [];
  const push = (n) => { if (n && names.indexOf(n) < 0) names.push(n); };
  const reported = Array.isArray(rawList) || Object.keys(cfgCats || {}).length > 0;
  (rawList || []).forEach((c) => push(typeof c === 'string' ? c : (c && c.name)));
  Object.keys(cfgCats || {}).forEach(push);
  if (!reported) CATEGORY_ORDER.forEach(push);
  return names;
}
function labelOfCategory(name) {
  const c = (state.status && state.status.categories || []).find((it) => it.name === name);
  return (c && c.label) || catMeta(name).label;
}
function colorOfCategory(name) {
  const fromStatus = ((state.status && state.status.categories) || []).find((c) => c.name === name);
  const fromCfg = ((state.config && state.config.categories) || {})[name];
  // 后端将来若给出 color 字段以它为准，否则用兜底表
  return (fromStatus && fromStatus.color) || (fromCfg && fromCfg.color) || catMeta(name).color;
}
function backendOfCategory(name) {
  const c = (state.status && state.status.categories || []).find((it) => it.name === name);
  return (c && c.backend) || catMeta(name).backend;
}
function portOfCategory(name) {
  const list = (state.endpoints && state.endpoints[name]) || [];
  for (const url of list) {
    const m = /:(\d+)\/?$/.exec(String(url).replace(/\/+$/, ''));
    if (m) return Number(m[1]);
  }
  // 老配置只有 listen.comfy / listen.strata（文档 §9.2 视为 image / llm 的别名）：
  // 用「该类别挂在哪个后端」去 listen 里查同名别名，不再按类别名写死
  const listen = (state.config && state.config.listen) || {};
  const cats = listen.categories || {};
  if (cats[name] != null) return Number(cats[name]);
  const alias = backendOfCategory(name);
  if (alias && listen[alias] != null) return Number(listen[alias]);
  return null;
}

/* ------------------------------ 请求 ------------------------------ */
const TOKEN_KEY = 'arbiter.token';
const getToken = () => localStorage.getItem(TOKEN_KEY) || '';

function withToken(url) {
  const t = getToken();
  if (!t) return url;
  return url + (url.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(t);
}

async function api(path, opts = {}, allowPrompt = true) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  const auth = getToken();
  if (auth) headers.Authorization = 'Bearer ' + auth;
  const res = await fetch(withToken(path), { ...opts, headers });
  if (res.status === 401 && allowPrompt) {
    const input = prompt('该控制台需要访问令牌（config.json 的 security.token）：');
    if (input && input.trim()) {
      localStorage.setItem(TOKEN_KEY, input.trim());
      return api(path, opts, false);
    }
  }
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch { data = text; }
  return { ok: res.ok, status: res.status, data };
}

/* ------------------------------ 状态归一 ------------------------------ */
/* 后端可能比前端旧（v0.2 只有 owner/backends）：这里把两种形状收敛成同一份视图数据，
 * 避免前端因为少一个字段整块空白。 */
function normalizeStatus(raw) {
  const s = raw || {};
  const cfg = s.config || state.config || {};
  const cfgCats = cfg.categories || {};
  const inflight = s.inflight || {};
  const listed = Array.isArray(s.categories) ? s.categories : [];
  const byName = {};
  listed.forEach((c) => { if (c && c.name) byName[c.name] = c; });

  if (!s.owner_category && s.owner) {
    // v0.2 只有 owner（后端名）：从配置反查「哪个类别挂在这个后端」，查不到才用老的两条映射
    const hit = Object.keys(cfgCats).find((n) => (cfgCats[n] || {}).backend === s.owner);
    s.owner_category = hit || (s.owner === 'comfy' ? 'image' : (s.owner === 'strata' ? 'llm' : s.owner));
    s.owner_backend = s.owner;
  }

  // 类别集合完全来自后端：status.categories → config.categories → CATEGORY_ORDER 兜底
  s.categories = categoryOrder(listed, cfgCats).map((name) => {
    const meta = catMeta(name);
    const c = byName[name] || {};
    const cc = cfgCats[name] || {};
    return {
      name,
      label: c.label || cc.label || meta.label,
      backend: c.backend || cc.backend || meta.backend,
      color: c.color || cc.color || meta.color,
      port: c.port != null ? c.port : portOfCategory(name),
      priority: c.priority != null ? c.priority : cc.priority,
      need_free_mib: c.need_free_mib != null ? c.need_free_mib : cc.need_free_mib,
      max_inflight: c.max_inflight != null ? c.max_inflight : cc.max_inflight,
      max_queue: c.max_queue != null ? c.max_queue : cc.max_queue,
      inflight: c.inflight != null ? c.inflight : (inflight[name] || 0),
      queue_len: c.queue_len || 0,
      head_wait_s: c.head_wait_s,
      served_total: c.served_total,
      recent_batches: Array.isArray(c.recent_batches) ? c.recent_batches : [],
      last_probe: c.last_probe,
      owner: c.owner != null ? !!c.owner : s.owner_category === name,
    };
  });
  if (s.owner_category && !s.owner_backend) {
    const own = s.categories.find((c) => c.name === s.owner_category);
    s.owner_backend = (own && own.backend) || backendOfCategory(s.owner_category);
  }
  // 老后端根本没有 detect 段：标 absent，UI 显示“未上报”而不是误导性的“已关闭”
  s.detect = s.detect || { enabled: null, recent: [], absent: true };
  s.history = Array.isArray(s.history) ? s.history : [];
  s.backends = Array.isArray(s.backends) ? s.backends : [];
  return s;
}

/* ------------------------------ KPI ------------------------------ */
function renderKpis(s) {
  const owner = s.owner_category;
  $('#kpi-owner').textContent = owner ? `${owner} (${s.owner_backend || '—'})` : '空闲';
  $('#kpi-busy').textContent = (s.busy ? '切换进行中… · ' : '仲裁就绪 · ')
    + (owner ? labelOfCategory(owner) : '无类别占用');
  $('#kpi-busy').style.color = s.busy ? 'var(--amber)' : 'var(--muted)';

  const cats = s.categories || [];
  const waiting = cats.reduce((a, c) => a + (c.queue_len || 0), 0);
  const longest = cats.reduce((a, c) => Math.max(a, c.head_wait_s || 0), 0);
  const busyCats = cats.filter((c) => c.queue_len > 0).length;
  $('#kpi-queue').textContent = String(waiting);
  $('#kpi-queue').style.color = waiting ? 'var(--amber)' : 'var(--text)';
  $('#kpi-queue-hint').textContent = waiting
    ? `${busyCats} 类排队 · 最长 ${fmtDur(longest)}`
    : '各类等待之和';

  renderVramKpi(s);

  const inflight = cats.reduce((a, c) => a + (c.inflight || 0), 0);
  $('#kpi-inflight').textContent = String(inflight);
  const ws = Object.values(s.ws_conn || {}).reduce((a, b) => a + (b || 0), 0);
  $('#kpi-ws').textContent = 'ws ' + ws;

  const st = s.stats || {};
  const reqs = st.requests || {};
  const okTotal = Object.values(reqs).reduce((a, b) => a + (b.ok || 0), 0);
  const failTotal = Object.values(reqs).reduce(
    (a, b) => a + (b.server_error || 0) + (b.client_error || 0) + (b.rejected || 0), 0);
  $('#kpi-calls').textContent = Number(st.requests_total || 0).toLocaleString();
  $('#kpi-calls-hint').textContent = `${okTotal} 成功 / ${failTotal} 失败`;
  $('#kpi-calls-hint').style.color = failTotal ? 'var(--red)' : 'var(--muted)';

  const sw = st.switches || {};
  $('#kpi-switch').textContent = `${sw.ok || 0} / ${sw.failed || 0}`;
  $('#kpi-cost').textContent = '平均 ' + (sw.seconds_avg == null ? '—' : sw.seconds_avg + 's');

  $('#uptime').textContent = 'uptime ' + fmtDur(s.uptime_s);
}

function renderVramKpi(s) {
  const vram = s.vram && s.vram.latest;
  const total = vram ? vram.total_mib : 0;
  const free = vram ? vram.free_mib : null;
  $('#kpi-free').textContent = fmtGiB(free);
  const pct = total ? Math.max(0, Math.min(100, (free / total) * 100)) : 0;
  const fill = $('#meter-free');
  fill.style.width = pct.toFixed(1) + '%';
  fill.classList.toggle('meter__fill--low', pct < 15);
  $('#kpi-vram').textContent = vram
    ? `已用 ${fmtGiB(vram.used_mib)} / ${fmtGiB(total)} · ${vram.name || ''}`
    : '显存探测不可用';
}

/* ------------------------------ 探活 pill ------------------------------ */
function probePill(probe) {
  if (!probe) return '<span class="pill">未探活</span>';
  const ok = !!probe.ok;
  const ms = probe.latency_ms != null ? ' · ' + probe.latency_ms + 'ms' : '';
  return `<span class="pill ${ok ? 'pill--on' : 'pill--off'}">${ok ? '健康' : '不可用'}${ms}</span>`;
}

function renderCategories(s) {
  const cats = s.categories || [];
  // 0 个服务 = 空中台：显示引导卡（services.js 的 SvcUI.emptyState）而不是一句「未返回数据」
  // 有服务：整张表交给 tables.js 的 renderCategoriesTable（11 列、一行一个服务，不再画卡片）
  $('#categories').innerHTML = cats.length ? renderCategoriesTable(cats, s)
    : (window.SvcUI ? SvcUI.emptyState() : '<p class="muted">还没有服务</p>');
  const owner = s.owner_category;
  $('#categories-hint').textContent = (owner ? `占用 ${owner}` : '当前无占用')
    + ` · 共 ${cats.length} 个服务`;
}

/* 控制区的「切到 X」按钮由类别列表生成（新增类别自动多一个按钮）。
 * 只有类别集合变了才重建 DOM：每 3s 重渲染会把 doSwitch 置上的 disabled 抹掉，造成重复点击。 */
function renderSwitchActions(s) {
  const box = $('#switch-actions');
  if (!box) return;
  const cats = s.categories || [];
  // 占用者变了也要重渲染（占用中的按钮要置灰）；只按名字+标签判等会漏掉切完类后状态不更新
  const key = cats.map((c) => `${c.name}:${c.label || ''}:${c.owner ? 1 : 0}`).join('|');
  if (box.dataset.key === key) return;
  box.dataset.key = key;
  if (!cats.length) {
    box.innerHTML = '<span class="muted small">还没有服务 —— 到「服务」页添加一个</span>';
    return;
  }
  box.innerHTML = cats.map((c) => {
    const on = !!c.owner;
    return `<button class="ctl-btn${on ? ' is-on' : ''}" data-switch="${esc(c.name)}" type="button"`
      + `${on ? ' disabled title="当前占用中"' : ''}>`
      + `<span class="dot" style="background:${colorOfCategory(c.name)}"></span>`
      + `<span class="ctl-btn__name">${esc(c.label || c.name)}</span>`
      + (on ? '<span class="ctl-btn__tag">占用中</span>' : '')
      + '</button>';
  }).join('');
}

/* 顶栏副标题里的类别摘要也走配置，不再写死「五类别」。 */
function renderBrandSummary() {
  const el = $('#brand-cats');
  if (!el) return;
  const cats = (state.config && state.config.categories) || {};
  const names = Object.keys(cats);
  if (!names.length) { el.textContent = '多类别排队'; return; }
  const labels = names.map((n) => cats[n].label || catMeta(n).label);
  el.textContent = `${names.length} 类别：${labels.join(' / ')}`;
}

/* ------------------------------ 队列面板 ------------------------------ */
function batchBars(list) {
  const recent = (list || []).slice(-10);
  if (!recent.length) return '<span class="muted">—</span>';
  const max = Math.max(1, ...recent);
  const bars = recent.map((v) => {
    const h = Math.max(3, Math.round((Number(v) / max) * 18));
    return `<i style="height:${h}px" title="批大小 ${esc(v)}"></i>`;
  }).join('');
  return `<span class="bars">${bars}</span>`
    + `<span class="bars__nums">${recent.map((v) => esc(v)).join(' · ')}</span>`;
}

function renderQueues(s) {
  const cats = s.categories || [];
  const rows = cats.map((c) => `<tr>
      <td><span class="dot" style="background:${colorOfCategory(c.name)}"></span>${esc(c.label)}</td>
      <td class="${c.queue_len ? 'bad' : ''}">${c.queue_len}${c.max_queue ? ' / ' + c.max_queue : ''}</td>
      <td>${c.head_wait_s == null ? '—' : fmtDur(c.head_wait_s)}</td>
      <td>${batchBars(c.recent_batches)}</td>
    </tr>`).join('');
  $('#queue-rows').innerHTML = rows || '<tr><td colspan="4" class="muted">暂无数据</td></tr>';
  const waiting = cats.reduce((a, c) => a + (c.queue_len || 0), 0);
  $('#queues-hint').textContent = `总等待 ${waiting}`;
}

/* ------------------------------ 嗅探日志 ------------------------------ */
function renderDetect(s) {
  const detect = s.detect || {};
  const recent = Array.isArray(detect.recent) ? detect.recent.slice(-20).reverse() : [];
  if (detect.absent) {
    $('#detect-hint').textContent = '后端未上报';
    $('#detect-rows').innerHTML =
      '<tr><td colspan="4" class="muted">后端未提供嗅探数据（v0.3 功能）</td></tr>';
    return;
  }
  if (detect.enabled === false) {
    $('#detect-hint').textContent = '已关闭（detect.enabled=false）';
    $('#detect-rows').innerHTML =
      '<tr><td colspan="4" class="muted">内容嗅探已关闭，未命中规则的请求按默认类别 '
      + esc(detect.default_category || '—') + ' 归类</td></tr>';
    return;
  }
  $('#detect-hint').textContent = `最近 ${recent.length} 条 · 默认 ${detect.default_category || '—'}`;
  const rows = recent.map((d) => `<tr>
      <td>${esc(d.time || fmtClock(d.ts))}</td>
      <td class="mono" title="${esc(d.prompt_id)}">${esc(String(d.prompt_id || '—').slice(0, 14))}</td>
      <td><span class="dot" style="background:${colorOfCategory(d.category)}"></span>${esc(d.category || '—')}</td>
      <td>${esc(DETECT_SOURCE[d.source] || d.source || '—')}</td>
    </tr>`).join('');
  $('#detect-rows').innerHTML = rows || '<tr><td colspan="4" class="muted">暂无嗅探记录</td></tr>';
}

/* ------------------------------ 统计 ------------------------------ */
/* by_pair 的键是 "image->music" / "idle->video" 这种原始类别名，显示成中文标签 */
function pairLabel(pair) {
  const [src, dst] = String(pair).split('->');
  const name = (v) => (!v || v === 'idle' ? '空闲' : labelOfCategory(v));
  return `${name(src)} → ${name(dst)}`;
}

function renderStats(s) {
  const st = s.stats || {};
  const labels = {};
  (s.categories || []).forEach((c) => { labels[c.name] = c.label; });

  const reqRows = Object.entries(st.requests || {}).map(([name, it]) => {
    const bad5 = it.server_error || 0;
    return `<tr>
      <td>${esc(labels[name] || name)}</td>
      <td>${(it.total || 0).toLocaleString()}</td>
      <td class="ok">${(it.ok || 0).toLocaleString()}</td>
      <td>${(it.client_error || 0).toLocaleString()}</td>
      <td class="${bad5 ? 'bad' : ''}">${bad5.toLocaleString()}</td>
      <td class="${it.rejected ? 'bad' : ''}">${(it.rejected || 0).toLocaleString()}</td>
      <td>${it.success_rate == null ? '—' : it.success_rate + '%'}</td>
      <td>${it.latency_ms_avg != null ? it.latency_ms_avg + ' ms' : '—'}</td>
      <td>${it.latency_ms_max != null ? it.latency_ms_max + ' ms' : '—'}</td>
    </tr>`;
  }).join('');
  $('#req-stats').innerHTML = reqRows || '<tr><td colspan="9" class="muted">暂无调用</td></tr>';

  const sw = st.switches || {};
  const pairRows = Object.entries(sw.by_pair || {}).map(([pair, it]) => {
    const avg = it.ok ? (it.seconds_total / it.ok).toFixed(1) + 's' : '—';
    return `<tr><td>${esc(pairLabel(pair))}</td><td class="ok">${it.ok || 0}</td>
      <td class="${it.failed ? 'bad' : ''}">${it.failed || 0}</td><td>${avg}</td></tr>`;
  }).join('');
  $('#switch-stats').innerHTML = pairRows || '<tr><td colspan="4" class="muted">暂无切换</td></tr>';
  $('#switch-summary').textContent =
    `共 ${sw.total || 0} 次 · 成功 ${sw.ok || 0} · 失败 ${sw.failed || 0}`
    + ` · 平均 ${sw.seconds_avg == null ? '—' : sw.seconds_avg + 's'}`
    + ` · 最慢 ${sw.seconds_max == null ? '—' : sw.seconds_max + 's'}`;
  $('#stats-since').textContent = st.since
    ? '统计起点 ' + new Date(st.since * 1000).toLocaleString()
    : '—';
}

/* ------------------------------ 切换历史 ------------------------------ */
function switchKind(r) {
  if (r.kind && SWITCH_KIND[r.kind]) {
    const cross = r.kind === 'cross_backend';
    return { text: SWITCH_KIND[r.kind], cls: cross ? 'badge badge--warn' : 'badge badge--ok' };
  }
  const from = r.from ? backendOfCategory(r.from) : null;
  const to = r.to ? backendOfCategory(r.to) : null;
  if (!to) return { text: '—', cls: 'badge' };
  if (!from) return { text: '冷启动', cls: 'badge badge--warn' };
  return from === to
    ? { text: '同后端', cls: 'badge badge--ok' }
    : { text: '跨后端', cls: 'badge badge--warn' };
}

function renderHistory(items) {
  const body = $('#history');
  if (!items.length) {
    body.innerHTML = '<tr><td colspan="5" class="muted">暂无记录</td></tr>';
    return;
  }
  body.innerHTML = items.map((r) => {
    const kind = switchKind(r);
    const dir = `${r.from ? esc(r.from) : '空闲'} → ${esc(r.to || '无')}`;
    return `<tr>
      <td>${esc(r.time || fmtClock(r.ts))}</td>
      <td>${dir}</td>
      <td><span class="${kind.cls}">${kind.text}</span></td>
      <td>${r.cost_s == null ? '—' : r.cost_s + 's'}</td>
      <td class="${r.ok ? 'ok' : 'bad'}">${r.ok ? '成功' : esc(r.detail || '失败')}</td>
    </tr>`;
  }).join('');
}

/* ------------------------------ 显存曲线 ------------------------------ */
function chartGeom(canvas, height) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 600;
  const h = height;
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const pad = { l: 44, r: 10, t: 10, b: 20 };
  return { ctx, w, h, pad, plotW: w - pad.l - pad.r, plotH: h - pad.t - pad.b };
}

function drawGrid(ctx, g, maxY) {
  ctx.strokeStyle = uiColor('--border', 'rgba(30,41,55,.8)');   // 取色走 ui.js（CSS 变量），深浅主题自动跟随
  ctx.fillStyle = uiColor('--text-faint', '#5c6d84');
  ctx.font = '10px ui-monospace, monospace';
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const val = (maxY * i) / 4;
    const yy = g.pad.t + g.plotH - (g.plotH * val) / maxY;
    ctx.beginPath();
    ctx.moveTo(g.pad.l, yy);
    ctx.lineTo(g.w - g.pad.r, yy);
    ctx.stroke();
    ctx.fillText((val / 1024).toFixed(0) + 'G', 8, yy + 3);
  }
}

function drawSeries(ctx, g, series, maxY) {
  const x = (i) => g.pad.l + (g.plotW * i) / Math.max(1, series.length - 1);
  const y = (v) => g.pad.t + g.plotH - (g.plotH * Math.min(v, maxY)) / maxY;
  const line = (key, color, fillAlpha) => {
    ctx.beginPath();
    series.forEach((p, i) => (i ? ctx.lineTo(x(i), y(p[key])) : ctx.moveTo(x(i), y(p[key]))));
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.8;
    ctx.stroke();
    if (fillAlpha) {
      ctx.lineTo(x(series.length - 1), g.pad.t + g.plotH);
      ctx.lineTo(x(0), g.pad.t + g.plotH);
      ctx.closePath();
      ctx.fillStyle = uiAlpha(color, fillAlpha);
      ctx.fill();
    }
  };
  line('used', uiColor('--warn', 'rgb(251,191,36)'), 0.10);
  line('free', uiColor('--accent', 'rgb(45,212,191)'), 0.12);
}

/* 每个类别一条 need_free_mib 虚线（有多少类画多少条）：切到该类别前必须腾出的显存。 */
function drawNeedLines(ctx, g, cats, maxY) {
  const legend = [];
  cats.forEach((c) => {
    if (c.need_free_mib == null || !maxY) return;
    const color = colorOfCategory(c.name);
    const yy = g.pad.t + g.plotH - (g.plotH * Math.min(c.need_free_mib, maxY)) / maxY;
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = color;
    ctx.globalAlpha = 0.75;
    ctx.beginPath();
    ctx.moveTo(g.pad.l, yy);
    ctx.lineTo(g.w - g.pad.r, yy);
    ctx.stroke();
    ctx.globalAlpha = 1;
    ctx.setLineDash([]);
    legend.push(`<span style="color:${color}">┄ ${esc(c.label || c.name)} ${fmtGiB(c.need_free_mib)}</span>`);
  });
  return legend;
}

function drawChart(series, s) {
  const canvas = $('#chart');
  const g = chartGeom(canvas, 190);
  const { ctx } = g;
  if (!series.length) {
    ctx.fillStyle = uiColor('--text-dim', '#7d8da3');
    ctx.font = '12px ui-monospace, monospace';
    ctx.fillText('等待采样…', g.pad.l, g.pad.t + 16);
    return;
  }
  const maxY = (s.vram && s.vram.latest && s.vram.latest.total_mib) || 16384;
  drawGrid(ctx, g, maxY);
  drawSeries(ctx, g, series, maxY);
  const legend = drawNeedLines(ctx, g, s.categories || [], maxY);
  $('#chart-legend').innerHTML =
    `<span style="color:${uiColor('--warn', '#fbbf24')}">■ 已用</span> · <span style="color:${uiColor('--accent', '#2dd4bf')}">■ 空闲</span>`
    + (legend.length ? ' · ' + legend.join(' · ') : '')
    + ` · 最近 ${Math.round(series.length * ((s.vram && s.vram.interval_s) || 1))}s`;
}

/* ------------------------------ 渲染入口 ------------------------------ */
function renderStatus(raw) {
  const s = normalizeStatus(raw);
  state.status = s;
  renderKpis(s);
  renderCategories(s);
  renderSwitchActions(s);
  renderBrandSummary();
  renderQueues(s);
  renderDetect(s);
  renderBackends(s);
  if (typeof renderServicesTable === 'function') renderServicesTable(s);   // 表格版服务表（tables.js）
  renderHistory(s.history || []);
  renderStats(s);
  drawChart(s.vram ? (s.vram.series || []) : [], s);
}

/* ------------------------------ 事件流 ------------------------------ */
function logLine(kind, msg, cls) {
  const box = $('#log');
  const line = document.createElement('div');
  line.className = 'log__line';
  line.innerHTML = `<span class="log__time">${new Date().toLocaleTimeString()}</span>
    <span class="log__kind ${cls || ''}">${esc(kind)}</span>
    <span class="log__msg">${esc(msg)}</span>`;
  box.appendChild(line);
  while (box.children.length > 300) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

function eventDirection(e) {
  const from = e.from || e.src || '';
  const to = e.to || e.dst || e.target || '';
  return `${from ? labelOfCategory(from) : '空闲'} → ${to ? labelOfCategory(to) : '无'}`;
}

function batchSize(e) {
  return e.size != null ? e.size : (e.n != null ? e.n : (e.count != null ? e.count : '—'));
}

function eventHandlers() {
  return {
    hello: () => logLine('SSE', '事件流已连接', 'log__kind--ok'),
    boot: (e) => logLine('启动',
      `初始占用者：${e.owner_category || e.owner || '无'}`, 'log__kind--ok'),
    owner_adopt: (e) => {
      logLine('认领', `${labelOfCategory(e.category)} 自报已加载，接管占用者`, 'log__kind--warn');
      refresh();
    },
    switch_start: (e) => { logLine('切换', eventDirection(e)); refresh(); },
    switch_done: (e) => {
      logLine('切换完成', `${eventDirection(e)} · ${e.cost_s}s`, 'log__kind--ok');
      refresh();
    },
    switch_failed: (e) => {
      logLine('切换失败', `${eventDirection(e)}：${e.detail || ''}`, 'log__kind--err');
      refresh();
    },
    queue_enqueue: (e) => {
      const cat = e.category || e.cat || '—';
      const pos = e.queue_len != null ? `，第 ${e.queue_len} 位` : '';
      logLine('入队', `${labelOfCategory(cat)} 入队${pos}`, 'log__kind--warn');
    },
    queue_dequeue: (e) => {
      const cat = e.category || e.cat || '—';
      logLine('出队', `${labelOfCategory(cat)} 被放行`, 'log__kind--ok');
    },
    batch_start: (e) => {
      const cat = e.category || e.cat || '—';
      logLine('批次开始', `${labelOfCategory(cat)} 本次服务 ${batchSize(e)} 个请求`, '');
      refresh();
    },
    batch_done: (e) => {
      const cat = e.category || e.cat || '—';
      const cost = e.cost_s != null ? ` · ${e.cost_s}s` : '';
      logLine('批次结束', `${labelOfCategory(cat)} ${batchSize(e)} 个请求${cost}`, 'log__kind--ok');
      refresh();
    },
    detect: (e) => {
      const cat = e.category || e.cat || '—';
      const src = DETECT_SOURCE[e.source] || e.source || '—';
      logLine('嗅探', `${e.prompt_id || '—'} → ${cat}（${src}）`, '');
    },
    idle_unload: (e) => {
      logLine('空闲卸载', `${e.backend || e.category || '—'} 空闲 ${e.after_s}s 已卸载`,
        'log__kind--warn');
      refresh();
    },
    unload_all: () => { logLine('卸载', '全部后端已卸载', 'log__kind--warn'); refresh(); },
    config: (e) => { logLine('配置', e.detail || '已更新', 'log__kind--ok'); loadConfig(); },
    stats_reset: (e) => { logLine('统计', e.detail || '已清零', 'log__kind--warn'); refresh(); },
    ...(window.SvcUI && SvcUI.handlers ? SvcUI.handlers() : {}),   // services.js 的 service_* 事件
  };
}

function connectSSE() {
  const es = new EventSource(withToken('/api/events'));
  const handlers = eventHandlers();
  es.onopen = () => {
    state.live = true;
    $('#live').textContent = '实时连接';
    $('#live').className = 'pill pill--on';
  };
  es.onerror = () => {
    state.live = false;
    $('#live').textContent = '连接中断，重试中';
    $('#live').className = 'pill pill--off';
  };
  es.onmessage = (ev) => {
    let e;
    try { e = JSON.parse(ev.data); } catch { return; }
    const fn = handlers[e.kind];
    if (fn) fn(e);
    else logLine(e.kind, JSON.stringify(e).slice(0, 200));
  };
}

/* ------------------------------ 数据加载 ------------------------------ */
async function refresh() {
  const r = await api('/api/status');
  if (r.ok) {
    if (!state.live) { $('#live').textContent = '轮询模式'; $('#live').className = 'pill'; }
    renderStatus(r.data);
  } else {
    $('#live').textContent = '后端无响应';
    $('#live').className = 'pill pill--off';
  }
}

function setVal(form, name, value) {
  const el = form.elements[name];
  if (el && value != null) el.value = value;
}

function numOf(form, name) {
  const el = form.elements[name];
  if (!el || el.value === '') return undefined;
  return numOr(el.value);
}

/* ---------------------------- 自动卸载显存 auto_unload ---------------------------- */
/* 结构同 arbiter/config.py 的 SCENES：全局 4 开关 + 每类别覆盖（只写要覆盖的场景，缺省继承全局）。
 * 全局开关的 label / 说明写在 index.html 的 #cfg-au-set 里，这里只管字段名与顺序。 */
const AU_GLOBAL_KEYS = ['enabled', 'switch_cross', 'switch_same', 'idle'];
const AU_SCENES = [{ key: 'switch_cross', label: '跨后端切换' }, { key: 'switch_same', label: '同后端换类' },
  { key: 'idle', label: '空闲卸载' }];
const AU_NOTE = '带「继承」的格子跟随上方全局开关；改动任一格即写入该类别覆盖（覆盖落盘后页面删不掉，只能改回与全局相同的值）。';

function auGlobalState(f) {
  const g = {};
  AU_GLOBAL_KEYS.forEach((k) => { const el = f.elements[`au_${k}`]; g[k] = !!(el && el.checked); });
  return g;
}
/* 继承格子的显示值 = 总闸 && 该场景全局开关（同 config.scene_enabled）。 */
const auEffective = (g, scene) => !!(g.enabled && g[scene]);

function setAuExplicit(input, explicit) {
  const cell = input.closest('.au-check');
  if (!cell) return;
  cell.dataset.explicit = explicit ? '1' : '0';
  cell.classList.toggle('au-check--inherit', !explicit);
  const badge = cell.querySelector('.au-badge'); if (badge) badge.hidden = explicit;
  cell.title = explicit ? '本类别已覆盖全局（已写入 config.json，页面无法撤销）' : '继承全局：跟随上方同名开关';
}

/* 改全局开关时，未覆盖的格子跟着变；已覆盖的格子不动。 */
function syncAuInherited() {
  const f = $('#cfg-form');
  if (!f) return;
  const g = auGlobalState(f);
  AU_SCENES.forEach((s) => {
    const eff = auEffective(g, s.key);
    $$(`.au-check[data-au-scene="${s.key}"]`, f).forEach((cell) => {
      const input = cell.querySelector('input');
      if (input && cell.dataset.explicit !== '1') input.checked = eff;
    });
  });
}

/* 从 /api/config 回填：全局 4 开关 + 每类别覆盖（缺省显示继承值）。 */
function loadAutoUnloadForm(cfg) {
  const f = $('#cfg-form');
  if (!f) return;
  const au = cfg && cfg.auto_unload && typeof cfg.auto_unload === 'object' ? cfg.auto_unload : null;
  const g = {};
  AU_GLOBAL_KEYS.forEach((k) => {
    const el = f.elements[`au_${k}`];
    g[k] = au && typeof au[k] === 'boolean' ? au[k] : true;
    if (el) el.checked = g[k];
  });
  const known = (cfg && cfg.categories) || {};
  renderAutoUnloadCats(known);
  const overrides = au && au.categories && typeof au.categories === 'object' ? au.categories : {};
  Object.keys(known).forEach((name) => {
    const ov = overrides[name] && typeof overrides[name] === 'object' ? overrides[name] : {};
    AU_SCENES.forEach((s) => {
      const input = f.elements[`au_cat_${name}_${s.key}`];
      if (!input) return;
      const explicit = typeof ov[s.key] === 'boolean';
      input.checked = explicit ? ov[s.key] : auEffective(g, s.key);
      setAuExplicit(input, explicit);
    });
  });
  const note = $('#au-note'); if (note) note.textContent = au ? AU_NOTE : '后端未返回 auto_unload，按默认值（全开）显示。';
}

/* 提交用：categories 只带已覆盖场景的类别（继承的不写，保持「缺省继承全局」）。 */
function collectAutoUnload(f, known) {
  const g = auGlobalState(f);
  const categories = {};
  Object.keys(known || {}).forEach((name) => {
    const ov = {};
    AU_SCENES.forEach((s) => {
      const input = f.elements[`au_cat_${name}_${s.key}`];
      const cell = input ? input.closest('.au-check') : null;
      if (input && cell && cell.dataset.explicit === '1') ov[s.key] = !!input.checked;
    });
    if (Object.keys(ov).length) categories[name] = ov;
  });
  return { enabled: g.enabled, switch_cross: g.switch_cross, switch_same: g.switch_same, idle: g.idle, categories };
}

async function loadConfig() {
  const r = await api('/api/config');
  if (!r.ok) return;
  state.config = r.data;
  const f = $('#cfg-form');
  const cats = r.data.categories || {};
  const idle = r.data.idle_unload_s || {};
  renderCategoryForm(r.data.categories);   // 传原值：undefined = 老后端（才兜底）
  Object.keys(cats).forEach((name) => {
    const c = cats[name] || {};
    setVal(f, `cat_${name}_need`, c.need_free_mib);
    setVal(f, `cat_${name}_max_inflight`, c.max_inflight);
    setVal(f, `cat_${name}_max_queue`, c.max_queue);
    setVal(f, `cat_${name}_priority`, c.priority);
    // idle_unload_s 类别键优先、backend 键兼容（core._idle_seconds 同规则）
    const idleVal = idle[name] != null ? idle[name] : idle[c.backend];
    setVal(f, `cat_${name}_idle`, idleVal == null ? 0 : idleVal);
  });
  const sw = r.data.switch || {};
  setVal(f, 'batch_min', sw.batch_min);
  setVal(f, 'batch_window_s', sw.batch_window_s);
  setVal(f, 'cooldown_s', sw.cooldown_s);
  setVal(f, 'starvation_s', sw.starvation_s);
  setVal(f, 'queue', sw.queue_timeout_s);
  setVal(f, 'drain', sw.drain_timeout_s);
  setVal(f, 'vram', sw.vram_timeout_s);
  setVal(f, 'probe', sw.probe_timeout_s);
  loadAutoUnloadForm(r.data);
  loadBackendForm(r.data);
  renderBrandSummary();
}

/* ------------------------------ 后端地址表单 ------------------------------ */
/* 后端可编辑字段的展示定义。渲染哪些后端、每个后端显示哪些字段，全由 /api/config 的
 * backends 决定：配置里有这个后端就多一组，有这个键就多一个输入框（新增 tela 无需改前端）。 */
const BACKEND_FIELD_DEFS = [
  { key: 'label', label: '显示名', placeholder: '' },
  { key: 'base', label: '服务地址 base', placeholder: 'http://127.0.0.1:8000' },
  { key: 'ws', label: 'WebSocket', placeholder: 'ws://127.0.0.1:8000' },
  { key: 'health_path', label: '健康检查路径', placeholder: '/health' },
  { key: 'busy_path', label: '判忙路径', placeholder: '/api/queue' },
  { key: 'free_path', label: '卸载路径 free', placeholder: '/api/free' },
  { key: 'unload_path', label: '卸载路径 unload', placeholder: '/free' },
];
/* 这三个键任何后端都显示；其余路径字段只在配置里确实存在时才渲染，
 * 不给没有 busy_path 的后端（strata/tela）造一个空输入框。 */
const BACKEND_CORE_KEYS = ['label', 'base', 'health_path'];

function backendInputName(backend, key) {
  return `${backend}_${key.replace('_path', '')}`;
}

/* 该后端在表单里显示哪些字段：核心键 + 配置里实际存在的键。 */
function backendKeys(spec) {
  return BACKEND_FIELD_DEFS
    .filter((d) => BACKEND_CORE_KEYS.indexOf(d.key) >= 0
      || Object.prototype.hasOwnProperty.call(spec || {}, d.key))
    .map((d) => d.key);
}

function loadBackendForm(cfg) {
  const f = $('#backend-form');
  if (!f || !cfg) return;
  const b = cfg.backends || {};
  renderBackendForm(b);
  Object.keys(b).forEach((name) => {
    backendKeys(b[name]).forEach((k) => {
      const el = f.elements[backendInputName(name, k)];
      if (el) el.value = b[name][k] == null ? '' : b[name][k];
    });
  });
}

async function reloadBackendForm() {
  const r = await api('/api/config');
  if (r.ok) loadBackendForm(r.data);
  $('#backend-out').textContent = r.ok ? '已重新载入' : '载入失败：' + r.status;
}

/* ------------------------------ 访问地址 ------------------------------ */
function copyText(text) {
  // 局域网是 http 非安全上下文，navigator.clipboard 不可用，回退 execCommand
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text);
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.top = '-1000px';
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  ta.remove();
  return ok ? Promise.resolve() : Promise.reject(new Error('copy failed'));
}

/* 访问地址行的显示名：admin 固定「控制台」，类别行用后端给的 label，其次配置/状态里的 label，
 * 最后退回类别名本身——不按类别名写死一张映射表。 */
function endpointLabel(name) {
  if (name === 'admin') return '控制台';
  const cc = ((state.config && state.config.categories) || {})[name];
  const sc = ((state.status && state.status.categories) || []).find((c) => c.name === name);
  return (sc && sc.label) || (cc && cc.label) || catMeta(name).label || name;
}

/* 老后端的 /api/endpoints 只有顶层 key（llm / image / …），没有 categories；
 * 新后端多带一份 categories（label / backend / port / urls）。有它就按它渲染，
 * 这样以后再添类别（如 tela）也不会漏一行。 */
function endpointGroups(data) {
  const cats = data.categories && typeof data.categories === 'object' ? data.categories : null;
  if (cats) {
    return Object.keys(cats).map((name) => ({
      key: name,
      label: cats[name].label || endpointLabel(name),
      urls: Array.isArray(cats[name].urls) ? cats[name].urls : (data[name] || []),
    }));
  }
  // 老后端：除 admin / categories 外，所有数组型顶层键都当一个类别
  return Object.keys(data)
    .filter((k) => k !== 'admin' && k !== 'categories' && Array.isArray(data[k]))
    .map((k) => ({ key: k, label: endpointLabel(k), urls: data[k] }));
}

async function loadEndpoints() {
  const r = await api('/api/endpoints');
  if (!r.ok) return;
  const data = r.data || {};
  state.endpoints = data;
  const rows = [];
  const addRows = (label, urls) => (urls || []).forEach((url) => {
    const isLocal = String(url).includes('127.0.0.1');
    rows.push(`<tr>
      <td>${esc(label)}${isLocal ? ' <span class="muted">本机</span>' : ''}</td>
      <td class="mono"><a href="${esc(url)}" target="_blank" rel="noreferrer">${esc(url)}</a></td>
      <td><button class="btn btn--ghost btn--xs" data-copy="${esc(url)}" type="button">复制</button></td>
    </tr>`);
  });
  addRows(endpointLabel('admin'), data.admin);
  endpointGroups(data).forEach((g) => addRows(g.label, g.urls));
  $('#endpoint-rows').innerHTML = rows.join('')
    || '<tr><td colspan="3" class="muted">无</td></tr>';

  const lan = (data.admin || []).find((u) => !String(u).includes('127.0.0.1'));
  const primary = lan || (data.admin || [])[0] || '';
  const pill = $('#access-url');
  pill.textContent = primary || '—';
  if (primary) pill.dataset.copy = primary;
  $('#endpoint-hint').textContent = lan
    ? '局域网地址可直接给其他 PC 使用'
    : '当前仅监听本机（listen.host=127.0.0.1）';
}

/* ------------------------------ 交互 ------------------------------ */
async function doSwitch(target) {
  const out = $('#action-out');
  out.textContent = '执行中…';
  // 先记下原本就 disabled 的按钮（占用中），结束后按原状恢复；否则失败时它们会被一起放开
  const btns = $$('[data-switch]');
  const wasDisabled = btns.map((b) => b.disabled);
  btns.forEach((b) => { b.disabled = true; });
  try {
    const r = await api('/api/switch?target=' + encodeURIComponent(target), { method: 'POST' });
    out.textContent = typeof r.data === 'string' ? r.data : JSON.stringify(r.data, null, 2);
    const owner = (r.data && (r.data.owner_category || r.data.owner)) || '无';
    logLine(target === 'none' ? '卸载' : '切换',
      r.ok ? `请求成功，owner=${owner}` : `失败(${r.status})：${(r.data && r.data.error) || ''}`,
      r.ok ? 'log__kind--ok' : 'log__kind--err');
  } catch (err) {
    out.textContent = String(err);
    logLine('错误', String(err), 'log__kind--err');
  } finally {
    btns.forEach((b, i) => { b.disabled = wasDisabled[i]; });
    refresh();
  }
}

async function doProbe() {
  const r = await api('/api/probe', { method: 'POST' });
  const data = r.data && typeof r.data === 'object' ? r.data : {};
  const text = Object.entries(data)
    .map(([k, v]) => `${k}: ${v && v.ok ? 'OK' : 'FAIL'} ${(v && v.detail) || ''}`
      + `${v && v.latency_ms != null ? ' (' + v.latency_ms + 'ms)' : ''}`)
    .join(' · ');
  $('#probe-out').textContent = text || '—';
  refresh();
}

document.addEventListener('click', async (ev) => {
  const el = ev.target.closest('[data-copy]');
  if (!el) return;
  ev.preventDefault();
  const text = el.dataset.copy;
  try {
    await copyText(text);
    logLine('复制', text, 'log__kind--ok');
    const old = el.textContent;
    el.textContent = '已复制';
    setTimeout(() => { el.textContent = old; }, 1200);
  } catch (e) {
    logLine('复制失败', String(e), 'log__kind--err');
  }
});

/* 类别卡片是动态渲染的，切换按钮必须走事件委托，否则重渲染后失效。 */
document.addEventListener('click', (ev) => {
  const btn = ev.target.closest('[data-switch]');
  if (!btn || btn.disabled) return;
  doSwitch(btn.dataset.switch);
});

$('#btn-backend-reload').addEventListener('click', reloadBackendForm);

$('#backend-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const g = (n) => (f.elements[n] ? f.elements[n].value.trim() : '');
  const backends = {};
  // 只提交配置里存在的后端与其字段：表单是配置驱动的，提交也必须同源，
  // 否则新增的后端（如 tela）会漏存或凭空造出半个后端。
  const cfgBackends = (state.config && state.config.backends) || {};
  Object.keys(cfgBackends).forEach((name) => {
    const spec = {};
    backendKeys(cfgBackends[name]).forEach((k) => {
      const input = backendInputName(name, k);
      if (f.elements[input]) spec[k] = g(input);
    });
    if (Object.keys(spec).length) backends[name] = spec;
  });
  const patch = { backends };
  const out = $('#backend-out');
  out.textContent = '保存中…';
  const r = await api('/api/config', { method: 'PUT', body: JSON.stringify(patch) });
  out.textContent = r.ok ? '已保存并生效' : '失败：' + ((r.data && r.data.error) || r.status);
  out.style.color = r.ok ? 'var(--teal)' : 'var(--red)';
  if (r.ok) {
    logLine('配置', '后端地址已更新', 'log__kind--ok');
    await loadConfig();   // 卸载方式/占位符跟着新配置走
    refresh();
  }
});

$('#btn-reset-stats').addEventListener('click', async () => {
  if (!confirm('清零所有累计统计（调用/切换）？此操作不可撤销。')) return;
  const r = await api('/api/stats/reset', { method: 'POST' });
  $('#reset-out').textContent = r.ok ? '已清零' : '失败：' + r.status;
  if (r.ok) refresh();
});

$('#btn-refresh').addEventListener('click', () => {
  refresh(); loadConfig(); loadEndpoints();
  if (typeof loadVram === 'function') loadVram();   // 显存视图（static/vram.js）也一起刷
});
$('#btn-probe').addEventListener('click', doProbe);
$('#btn-clear').addEventListener('click', () => { $('#log').innerHTML = ''; });

/* auto_unload 联动：改类别格子即标记为已覆盖；改全局开关则刷新未覆盖的格子。 */
$('#cfg-form').addEventListener('change', (ev) => {
  const el = ev.target;
  if (!el || !el.matches) return;
  if (el.matches('[data-au="cat"]')) setAuExplicit(el, true);
  else if (el.matches('[data-au="global"]')) syncAuInherited();
});

$('#cfg-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const categories = {};
  const idle = {};
  const known = (state.config && state.config.categories) || {};
  // 以配置里的类别集合为准（含新增的 tela）；不遍历写死清单，
  // 否则新类别根本不会被提交，老类别也可能造出缺 backend/label 的半个类别
  Object.keys(known).forEach((name) => {
    categories[name] = {
      need_free_mib: numOf(f, `cat_${name}_need`),
      max_inflight: numOf(f, `cat_${name}_max_inflight`),
      max_queue: numOf(f, `cat_${name}_max_queue`),
      priority: numOf(f, `cat_${name}_priority`),
    };
    const idleVal = numOf(f, `cat_${name}_idle`);
    if (idleVal != null) idle[name] = idleVal;   // 留空 = 不改这一项
  });
  const patch = {
    categories,
    idle_unload_s: idle,
    auto_unload: collectAutoUnload(f, known),
    switch: {
      batch_min: numOf(f, 'batch_min'),
      batch_window_s: numOf(f, 'batch_window_s'),
      cooldown_s: numOf(f, 'cooldown_s'),
      starvation_s: numOf(f, 'starvation_s'),
      queue_timeout_s: numOf(f, 'queue'),
      drain_timeout_s: numOf(f, 'drain'),
      vram_timeout_s: numOf(f, 'vram'),
      probe_timeout_s: numOf(f, 'probe'),
    },
  };
  const out = $('#cfg-out');
  out.textContent = '保存中…';
  const r = await api('/api/config', { method: 'PUT', body: JSON.stringify(patch) });
  out.textContent = r.ok ? '已保存' : '失败：' + ((r.data && r.data.error) || r.status);
  out.style.color = r.ok ? 'var(--teal)' : 'var(--red)';
  if (r.ok) {
    logLine('配置', '类别 / 调度 / 自动卸载参数已更新', 'log__kind--ok');
    await loadConfig();
    refresh();
  }
});

/* ------------------------------ 启动 ------------------------------ */
(async function boot() {
  await loadConfig();
  await loadEndpoints();
  await refresh();
  connectSSE();
  setInterval(refresh, 3000);
  setInterval(loadEndpoints, 60000);   // IP 变了（换网/漫游）也能跟上
  window.addEventListener('resize', () => {
    if (state.status) drawChart(state.status.vram ? (state.status.vram.series || []) : [], state.status);
  });
})();
