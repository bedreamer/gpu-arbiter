/* GPU Arbiter 控制台 —— 管理台表格渲染（第五轮：除总览外 5 个视图全部表格化）。
 *
 * 本文件是 app.js 里那四个「卡片 / 网格」渲染函数的表格版，app.js 只保留调用点：
 *   renderBackends(s)            → #backends       后端进程表（10 列 tbody 行）
 *   renderServicesTable(s)       → #svc-rows       服务表（8 列 tbody 行）
 *   renderCategoriesTable(c,s)   → #categories     总览服务表（11 列，整张表含 thead；第八轮新增）
 *   renderCategoryForm(cats)     → #cfg-cats       类别参数表（类别 + 5 个 input）
 *   renderAutoUnloadCats(cats)   → #cfg-au-cats    auto_unload 每类别覆盖表（类别 + 3 个开关）
 *   renderBackendForm(backends)  → #backend-fields 后端地址表（整张表，含 thead）
 *
 * 约定：
 *   - 与 app.js / services.js 共用全局作用域（本文件在 app.js 之后加载，函数被调用时 app.js 已就绪）。
 *     用到的 esc / fmtMiB / fmtClock / catMeta / colorOfCategory / probePill / CATEGORY_ORDER /
 *     BACKEND_FIELD_DEFS / backendKeys / backendInputName / AU_SCENES / state 都是 app.js 的全局。
 *   - 列顺序必须与 index.html 里对应的 <thead> 一一对应（改表头要两边一起改）。
 *   - 结构性重建才动 DOM：类别集合 / 后端集合没变就跳过（避免把正在编辑的输入抹掉），
 *     这条幂等逻辑沿用原来的 box.dataset.key。
 */
'use strict';

/* ------------------------------ 后端进程表 ------------------------------ */

/* 卸载方式只看配置里的路径字段，不按后端名写死：新后端（如 tela 的 unload_path=/free）自动显示。 */
function unloadMode(b) {
  const cfg = (state.config && state.config.backends) || {};
  const item = cfg[b.name] || {};
  const path = item.free_path || item.unload_path;
  return path ? 'POST ' + path : '—';
}

/* loaded 只有会报它的后端才有（strata / tela 的 /health）；ComfyUI 的 /system_stats 不报，显示 — */
function loadedText(probe) {
  if (probe.loaded === true) return probe.model ? '已加载 · ' + probe.model : '已加载';
  if (probe.loaded === false) return '未加载（显存空着）';
  return '—';
}

/* 列：后端 / 地址 / 健康 / 延迟 / 所需空闲 / 在途 / 模型 / 卸载方式 / 最近探活 / 最后使用 */
function renderBackends(s) {
  const box = $('#backends');
  if (!box) return;
  const rows = (s.backends || []).map((b) => {
    const probe = b.last_probe || {};
    const active = s.owner_backend === b.name;
    const health = probe.ok
      ? '<span class="pill pill--on">健康</span>'
      : '<span class="pill pill--off">不可用</span>';
    const latency = probe.latency_ms != null ? esc(probe.latency_ms) + ' ms' : '—';
    return `<tr>
      <th scope="row">${active ? '<span class="badge badge--ok">占用中</span> ' : ''}${esc(b.label || b.name)}</th>
      <td class="mono">${esc(b.base || '—')}</td>
      <td>${health}</td>
      <td class="num">${latency}</td>
      <td class="num">${esc(fmtMiB(b.need_free_mib))}</td>
      <td class="num">${b.inflight == null ? 0 : esc(b.inflight)}</td>
      <td>${esc(loadedText(probe))}</td>
      <td class="mono">${esc(unloadMode(b))}</td>
      <td class="mono">${esc(probe.at ? fmtClock(probe.at) : '—')}</td>
      <td class="mono">${esc(b.last_used ? fmtClock(b.last_used) : '—')}</td>
    </tr>`;
  }).join('');
  box.innerHTML = rows || '<tr><td colspan="10" class="muted">未配置后端</td></tr>';
  const probes = (s.backends || []).filter((b) => b.last_probe);
  const up = probes.filter((b) => b.last_probe.ok).length;
  const hint = $('#backends-hint');
  if (hint) hint.textContent = probes.length ? `${up}/${probes.length} 健康` : '未探活';
}

/* ------------------------------ 服务表 ------------------------------ */
/* 一行一个服务：数据来自 /api/status 的 categories + backends，端口/优先级/需显存兜底到 state.config。
 * 操作列优先用 services.js 的 SvcUI.cardActions（编辑 / 删除，走它自己的事件委托），
 * 没加载 services.js 时退化成同样的 data-svc-edit / data-svc-del 按钮。 */
function renderServicesTable(s) {
  const box = $('#svc-rows');
  if (!box) return;
  const cats = s.categories || [];
  const backends = s.backends || [];
  const baseOf = (name) => {
    const hit = backends.find((b) => b.name === name);
    return (hit && hit.base) || '';
  };
  const actionsOf = (name) => {
    const ui = window.SvcUI;
    if (ui && typeof ui.cardActions === 'function') return ui.cardActions(name);
    return '<span class="cat__acts">'
      + `<button class="btn btn--ghost btn--xs" type="button" data-svc-edit="${esc(name)}">编辑</button>`
      + `<button class="btn btn--danger btn--xs" type="button" data-svc-del="${esc(name)}">删除</button>`
      + '</span>';
  };
  const rows = cats.map((c) => {
    const probe = c.last_probe || (backends.find((b) => b.name === c.backend) || {}).last_probe;
    const stateHtml = probePill(probe) + (c.owner ? ' <span class="badge badge--ok">占用中</span>' : '');
    return `<tr>
      <th scope="row"><span class="dot" style="background:${colorOfCategory(c.name)}"></span>${esc(c.name)}</th>
      <td>${esc(c.label || '—')}</td>
      <td class="mono">${esc(baseOf(c.backend) || '—')}</td>
      <td class="num">${c.port == null ? '—' : esc(c.port)}</td>
      <td class="num">${c.priority == null ? '—' : esc(c.priority)}</td>
      <td class="num">${esc(fmtMiB(c.need_free_mib))}</td>
      <td>${stateHtml}</td>
      <td>${actionsOf(c.name)}</td>
    </tr>`;
  }).join('');
  box.innerHTML = rows || '<tr><td colspan="8" class="muted">还没有服务 —— 点右上角「＋ 添加服务」</td></tr>';
  const hint = $('#svc-hint');
  if (hint) {
    hint.textContent = `${cats.length} 个服务`
      + (s.owner_category ? ` · 占用 ${labelOfCategory(s.owner_category)}` : '');
  }
}

/* ------------------------------ 类别参数表 ------------------------------ */
/* 类别参数行的字段定义（顺序即表里的列顺序，必须与 index.html 的 thead 一致）。
 * 渲染哪些行由 /api/config 的 categories 决定：新增类别（如 tela）自动多一行。 */
const CAT_FIELDS = [
  { key: 'need', label: '所需空闲显存 (MiB)', min: 0 },
  { key: 'max_inflight', label: '并发上限', min: 1 },
  { key: 'max_queue', label: '队列上限', min: 1 },
  { key: 'priority', label: '优先级', min: 0 },
  { key: 'idle', label: '空闲卸载 (s)', min: 0 },
];

/* 重建类别参数行。类别集合没变就不动 DOM，避免把正在编辑的输入抹掉。 */
function renderCategoryForm(cats) {
  const box = $('#cfg-cats');
  if (!box) return;
  const names = Object.keys(cats || {});
  const order = cats ? names : CATEGORY_ORDER.slice();   // 空台（明确 0 类）不兜底
  const key = order.join('|');
  if (box.dataset.key === key) return;
  box.dataset.key = key;
  box.innerHTML = order.map((name) => {
    const spec = (cats || {})[name] || {};
    const cells = CAT_FIELDS.map((f) => `<td><input name="cat_${esc(name)}_${f.key}" type="number"`
      + ` min="${f.min}" step="1" aria-label="${esc(f.label)}"></td>`).join('');
    return `<tr><th scope="row">${esc(spec.label || catMeta(name).label)}</th>${cells}</tr>`;
  }).join('');
}

/* ------------------------------ auto_unload 每类别覆盖表 ------------------------------ */
/* 每类别一行、每场景一格：label 上的 au-check / au-check--inherit / data-au-scene / .au-badge
 * 是 app.js 的 syncAuInherited / setAuExplicit 的锚点，不能改名或去掉。 */
function renderAutoUnloadCats(cats) {
  const box = $('#cfg-au-cats');
  if (!box) return;
  const order = Object.keys(cats || {});   // 空台就是 0 行，不兜底
  const key = order.join('|');
  if (box.dataset.key === key) return;
  box.dataset.key = key;
  box.innerHTML = order.map((name) => {
    const spec = (cats || {})[name] || {};
    const cells = AU_SCENES.map((s) => `<td><label class="au-check au-check--inherit" data-au-scene="${esc(s.key)}">`
      + `<input type="checkbox" name="au_cat_${esc(name)}_${esc(s.key)}" data-au="cat">`
      + `<span class="au-check__text">${esc(s.label)}</span><span class="au-badge">继承</span></label></td>`).join('');
    return `<tr><th scope="row">${esc(spec.label || catMeta(name).label)}</th>${cells}</tr>`;
  }).join('');
}

/* ------------------------------ 后端地址表 ------------------------------ */
/* 列 = 所有后端出现过的字段并集（按 BACKEND_FIELD_DEFS 的顺序）；某个后端没有这个键就留 —。
 * 这样新增后端 / 新增字段（如 tela 的 unload_path）都不用改前端，input name 仍是
 * backendInputName(后端, 字段)，app.js 的 loadBackendForm 与提交逻辑按同名的 f.elements 取值。 */
function renderBackendForm(backends) {
  const box = $('#backend-fields');
  if (!box) return;
  const names = Object.keys(backends || {});
  const key = names.map((n) => `${n}[${backendKeys(backends[n]).join(',')}]`).join('|');
  if (box.dataset.key === key) return;   // 结构没变就不重建，避免打断正在编辑的输入
  box.dataset.key = key;
  if (!names.length) {
    box.innerHTML = '<p class="muted small">未配置后端</p>';
    return;
  }
  const cols = BACKEND_FIELD_DEFS.filter((d) => names.some(
    (n) => backendKeys((backends || {})[n] || {}).indexOf(d.key) >= 0));
  const head = cols.map((d) => `<th>${esc(d.label)}</th>`).join('');
  const rows = names.map((name) => {
    const spec = (backends || {})[name] || {};
    const keys = backendKeys(spec);
    const cells = cols.map((d) => {
      if (keys.indexOf(d.key) < 0) return '<td class="muted">—</td>';
      const ph = d.placeholder ? ` placeholder="${esc(d.placeholder)}"` : '';
      const aria = `${(spec.label || name)} ${d.label}`;
      return `<td><input name="${esc(backendInputName(name, d.key))}" type="text"${ph}`
        + ` aria-label="${esc(aria)}"></td>`;
    }).join('');
    const legend = spec.label ? `${spec.label} · ${name}` : name;
    return `<tr><th scope="row">${esc(legend)}</th>${cells}</tr>`;
  }).join('');
  box.innerHTML = '<div class="table-wrap"><table class="tbl cfg-table">'
    + `<thead><tr><th>后端</th>${head}</tr></thead><tbody>${rows}</tbody></table></div>`;
}

/* ------------------------------ 总览服务表 ------------------------------ */
/* 总览页的服务表（11 列，一行一个服务）：与 renderServicesTable 的 8 列不是一回事 ——
 * 那个是「服务管理」视角（标签 / 地址 / 端口），这个是「运行态」视角（在途·上限 / 队列 /
 * 队头等待 / 已服务），并且把 data-switch 直接放进行里，省得为了切一次类别跳去别的页。
 * 返回**整张表**（含 thead）：调用方把它整体塞进 #categories 容器（app.js 的 renderCategories）。 */

/* 操作列：切到该类别（已是占用者就禁用，避免点了个寂寞）+ 服务管理按钮。
 * 服务管理按钮优先用 services.js 的 SvcUI.cardActions（走它自己的事件委托）；
 * 没加载 services.js 时退化成同样的 data-svc-edit / data-svc-del 按钮。 */
function catRowActions(c) {
  const name = c.name;
  const sw = `<button class="btn btn--ghost btn--xs" data-switch="${esc(name)}" type="button"`
    + `${c.owner ? ' disabled' : ''}>${c.owner ? '当前占用' : '切到此类别'}</button>`;
  const ui = window.SvcUI;
  if (ui && typeof ui.cardActions === 'function') return sw + ui.cardActions(name);
  return sw + '<span class="cat__acts">'
    + `<button class="btn btn--ghost btn--xs" type="button" data-svc-edit="${esc(name)}">编辑</button>`
    + `<button class="btn btn--danger btn--xs" type="button" data-svc-del="${esc(name)}">删除</button>`
    + '</span>';
}

function renderCategoriesTable(cats, s) {
  const backends = (s && s.backends) || [];
  const head = '<thead><tr>'
    + '<th>服务</th><th>后端</th><th class="num">端口</th><th>状态</th>'
    + '<th class="num">在途 / 上限</th><th class="num">队列</th><th class="num">队头等待</th>'
    + '<th class="num">需显存</th><th class="num">优先级</th><th class="num">已服务</th>'
    + '<th>操作</th></tr></thead>';
  const rows = (cats || []).map((c) => {
    // 类别自己的 last_probe 优先；没有就退回它所属后端的探活结果（与总览旧卡片同一套兜底）
    const probe = c.last_probe || backends
      .filter((b) => b.name === c.backend)
      .map((b) => b.last_probe)[0];
    const stateHtml = probePill(probe) + (c.owner ? ' <span class="badge badge--ok">占用中</span>' : '');
    const headWait = c.head_wait_s == null ? '—' : fmtDur(c.head_wait_s);
    return `<tr>`
      + `<th scope="row"><span class="dot" style="background:${colorOfCategory(c.name)}"></span>`
      + `${esc(c.label || c.name)}<div class="ov-tbl__sub">${esc(c.name)}</div></th>`
      + `<td>${esc(c.backend || '—')}</td>`
      + `<td class="num">${c.port == null ? '—' : esc(c.port)}</td>`
      + `<td>${stateHtml}</td>`
      + `<td class="num">${c.inflight == null ? 0 : esc(c.inflight)} / `
      + `${c.max_inflight == null ? '—' : esc(c.max_inflight)}</td>`
      + `<td class="num${c.queue_len ? ' bad' : ''}">${c.queue_len == null ? 0 : esc(c.queue_len)}</td>`
      + `<td class="num">${headWait}</td>`
      + `<td class="num">${esc(fmtMiB(c.need_free_mib))}</td>`
      + `<td class="num">${c.priority == null ? '—' : esc(c.priority)}</td>`
      + `<td class="num">${c.served_total == null ? '—' : esc(c.served_total)}</td>`
      + `<td>${catRowActions(c)}</td>`
      + `</tr>`;
  }).join('');
  const body = rows || '<tr><td colspan="11" class="muted">还没有服务</td></tr>';
  return '<div class="table-wrap"><table class="tbl ov-tbl">'
    + head + `<tbody>${body}</tbody></table></div>`;
}
