/* GPU Arbiter 控制台 —— 服务管理：空状态引导、添加 / 编辑向导、卡片操作（编辑 / 删除）。
 *
 * 本文件在 app.js 之前加载，和 app.js 共用同一个全局作用域：顶层只做定义，
 * 复用 app.js 的 $ / $$ / esc / api / state / logLine / refresh / loadConfig / loadEndpoints
 * 都发生在函数被调用时（那时 app.js 已经解析完），所以这里不碰 app.js 的任何绑定。
 *
 * 后端契约（见 brief 第 2、3 条）：
 *   GET    /api/service-templates → 模板数组（也可能是 {templates:[...]}，两种都吃）
 *   GET    /api/services          → {services:[...]}
 *   POST   /api/services          → {name,label,template?,base,port?,priority?,need_free_mib?,
 *                                     max_inflight?,max_queue?,sniff?,health_path?,unload_path?,
 *                                     busy_path?,busy_fields?,free_path?}
 *   PATCH  /api/services/{name}   → label/priority/need_free_mib/max_inflight/max_queue/base/
 *                                     health_path/unload_path/busy_path/busy_fields/free_path
 *                                   （PATCH 不收 sniff 与 port，编辑时这两项禁用且不提交）
 *   DELETE /api/services/{name}
 */
'use strict';

const SVC_API = '/api/services';
const SVC_TPL_API = '/api/service-templates';
/* 服务名规则与后端一致：小写字母开头，只含 a-z0-9_-，总长 2~32 */
const SVC_NAME_RE = /^[a-z][a-z0-9_-]{1,31}$/;

let svcTemplates = [];      // 模板缓存（一次拉取，整个会话复用）
let svcTplId = '';          // 向导里当前选中的模板 id
let svcEditing = '';        // '' = 新增；非空 = 正在编辑的服务名
let svcAutoName = '';       // 上次由模板自动填的 name（用户改过就不再覆盖）
let svcToastTimer = 0;

/* 高级项（可折叠）。顺序即表单顺序；name 就是提交给后端的字段名。 */
const SVC_ADV_FIELDS = [
  { n: 'priority', label: '优先级 priority', type: 'number', min: 0 },
  { n: 'need_free_mib', label: '所需空闲显存 need_free_mib (MiB)', type: 'number', min: 0 },
  { n: 'max_inflight', label: '并发上限 max_inflight', type: 'number', min: 1 },
  { n: 'max_queue', label: '队列上限 max_queue', type: 'number', min: 1 },
  { n: 'health_path', label: '健康检查 health_path', type: 'text', ph: '/health' },
  { n: 'unload_path', label: '卸载路径 unload_path', type: 'text', ph: '/unload' },
  { n: 'busy_path', label: '判忙路径 busy_path', type: 'text', ph: '/api/queue' },
  { n: 'busy_fields', label: '判忙字段 busy_fields（逗号分隔）', type: 'text', ph: 'queue_running,queue_pending' },
  { n: 'free_path', label: '释放路径 free_path', type: 'text', ph: '/api/free' },
];

/* ------------------------------ 小工具 ------------------------------ */

function svcEl(id) { return document.getElementById(id); }

function svcToast(msg, kind) {
  const el = svcEl('toast');
  if (!el) return;
  el.textContent = msg;
  el.className = 'toast' + (kind === 'err' ? ' toast--err' : '');
  el.hidden = false;
  clearTimeout(svcToastTimer);
  svcToastTimer = setTimeout(() => { el.hidden = true; }, kind === 'err' ? 6000 : 3200);
}

/* 后端错误文案：/api 的失败统一是 {error: "..."}，FastAPI 校验失败是 {detail: ...} */
function svcErrText(r) {
  const d = r && r.data;
  if (d && typeof d === 'object') {
    if (d.error) return String(d.error);
    if (typeof d.detail === 'string') return d.detail;
  }
  return 'HTTP ' + (r ? r.status : '?');
}

/* ------------------------------ 渲染片段（供 app.js 调用） ------------------------------ */

/* 空状态引导卡：/api/status 的 categories 为空（0 个服务）时显示 */
function svcEmptyState() {
  return `<div class="empty">
    <h3>还没有服务</h3>
    <p class="muted small">中台现在是空的：0 个服务、0 个代理端口。点「＋ 添加服务」，选一个模板（文生图 / 文生视频 / LLM / 语音合成 / 音乐生成 / Tela 视频 / 通用服务），填上后端地址就行 —— 端口自动分配，保存后立即生效，不用重启。</p>
    <button class="btn btn--primary" type="button" data-svc-add>＋ 添加服务</button>
  </div>`;
}

/* 服务卡底部的「编辑 / 删除」按钮组：删除用 btn--danger（不可撤销的动作，语义上要醒目） */
function svcCardActions(name) {
  return '<span class="cat__acts">'
    + `<button class="btn btn--ghost btn--xs" type="button" data-svc-edit="${esc(name)}">编辑</button>`
    + `<button class="btn btn--danger btn--xs" type="button" data-svc-del="${esc(name)}">删除</button>`
    + '</span>';
}

/* ------------------------------ 模板 ------------------------------ */

async function svcLoadTemplates() {
  if (svcTemplates.length) return svcTemplates;
  const r = await api(SVC_TPL_API);
  if (!r.ok) return svcTemplates;
  const d = r.data;
  svcTemplates = Array.isArray(d) ? d : ((d && (d.templates || d.items)) || []);
  return svcTemplates;
}

function svcTplById(id) {
  return svcTemplates.find((t) => t.id === id) || null;
}

/* 选模板 = 把模板的默认值回填进表单（用户仍可逐项改；提交的是表单里的实际值） */
function svcApplyTemplate(tpl) {
  const form = svcEl('svc-form');
  if (!form || !tpl) return;
  const b = tpl.backend || {};
  const c = tpl.category || {};
  const set = (n, v) => {
    const el = form.elements[n];
    // 模板没给的字段要清空：否则切模板时 busy_path / free_path 会残留上一个模板的值
    if (el && !el.disabled) el.value = v == null ? '' : v;
  };
  const nameEl = form.elements['name'];
  if (nameEl) {
    const cur = nameEl.value.trim();
    if (!cur || cur === svcAutoName) { nameEl.value = tpl.id || ''; svcAutoName = nameEl.value; }
  }
  set('label', tpl.label || '');
  set('priority', c.priority);
  set('need_free_mib', c.need_free_mib);
  set('max_inflight', c.max_inflight);
  set('max_queue', c.max_queue);
  set('health_path', b.health_path);
  set('unload_path', b.unload_path);
  set('busy_path', b.busy_path);
  set('free_path', b.free_path);
  set('busy_fields', Array.isArray(b.busy_fields) ? b.busy_fields.join(',') : '');
  const chk = form.elements['sniff'];
  if (chk && typeof c.sniff === 'boolean') chk.checked = c.sniff;
  const hint = svcEl('svc-tpl-hint');
  if (hint) hint.textContent = tpl.hint || '';
}

/* ------------------------------ 向导 ------------------------------ */

function svcInputHtml(f, v) {
  const val = Array.isArray(v) ? v.join(',') : (v == null ? '' : v);
  const attrs = `name="${esc(f.n)}" type="${f.type}"`
    + (f.min != null ? ` min="${f.min}" step="1"` : '')
    + (f.ph ? ` placeholder="${esc(f.ph)}"` : '')
    + ` value="${esc(val)}"`;
  return `<label>${esc(f.label)}<input ${attrs}></label>`;
}

function svcWizardHtml(mode, svc) {
  const edit = mode === 'edit';
  const s = svc || {};
  const chips = svcTemplates.map((t) => '<button type="button" class="tpl'
    + (t.id === svcTplId ? ' tpl--on' : '') + `" data-tpl="${esc(t.id)}" title="${esc(t.hint || '')}">`
    + `${esc(t.label || t.id)}</button>`).join('');
  const tplBlock = edit ? '' : `<div>
      <span class="field-label">模板 template（选一个再改，字段名与默认值来自 GET ${esc(SVC_TPL_API)}）</span>
      <div class="svc-tpl" id="svc-templates">${chips || '<span class="muted small">模板加载失败：后端没有返回 /api/service-templates</span>'}</div>
      <p class="muted small" id="svc-tpl-hint"></p>
    </div>`;
  const sniff = edit ? '' : '<label class="svc-chk"><input type="checkbox" name="sniff">'
    + 'sniff：按 prompt_id 粘性嗅探类别（仅创建时可设）</label>';
  return `<div class="svc-wizard__head">
      <h3>${edit ? '编辑服务 · ' + esc(s.name) : '添加服务'}</h3>
      <span class="muted small">${edit ? 'PATCH ' + esc(SVC_API) + '/' + esc(s.name) : 'POST ' + esc(SVC_API)}</span>
    </div>
    ${tplBlock}
    <form class="svc-form" id="svc-form" autocomplete="off">
      <div class="cfg-grid cfg-grid--flat">
        <label>服务名 name<input name="name" type="text" value="${esc(s.name || '')}" placeholder="text2image"${edit ? ' disabled' : ''}></label>
        <label>显示名 label<input name="label" type="text" value="${esc(s.label || '')}" placeholder="文生图"></label>
        <label>后端地址 base<input name="base" type="text" value="${esc(s.base || '')}" placeholder="http://127.0.0.1:8188"></label>
        <label>端口 port（留空 = 自动分配）<input name="port" type="number" min="1" max="65535" step="1" value="${s.port == null ? '' : esc(s.port)}" placeholder="自动"${edit ? ' disabled' : ''}></label>
      </div>
      <details class="fold svc-adv"${edit ? ' open' : ''}>
        <summary>高级项（优先级 / 显存 / 并发 / 路径 / 判忙字段）</summary>
        <div class="cfg-grid cfg-grid--flat">${SVC_ADV_FIELDS.map((f) => svcInputHtml(f, s[f.n])).join('')}</div>
        ${sniff}
      </details>
      <div class="cfg__actions">
        <button class="btn btn--primary" type="submit">${edit ? '保存修改' : '创建服务'}</button>
        <button class="btn btn--ghost" type="button" data-svc-cancel>取消</button>
        <span id="svc-out" class="mono small muted"></span>
      </div>
    </form>`;
}

/* 编辑时的当前值：优先取 /api/config（已在前端，省一次请求），查不到再退到 GET /api/services */
async function svcCurrent(name) {
  const cfg = state.config || {};
  const c = (cfg.categories || {})[name] || {};
  const b = (cfg.backends || {})[name] || {};
  const port = (((cfg.listen || {}).categories) || {})[name];
  const svc = {
    name,
    label: c.label || b.label || name,
    base: b.base || '',
    port: port == null ? '' : port,
    priority: c.priority,
    need_free_mib: c.need_free_mib != null ? c.need_free_mib : b.need_free_mib,
    max_inflight: c.max_inflight,
    max_queue: c.max_queue,
    health_path: b.health_path || '',
    unload_path: b.unload_path || '',
    busy_path: b.busy_path || '',
    busy_fields: Array.isArray(b.busy_fields) ? b.busy_fields : [],
    free_path: b.free_path || '',
  };
  if (!svc.base) {
    const r = await api(SVC_API);
    const hit = r.ok && r.data && (r.data.services || []).find((x) => x.name === name);
    if (hit) Object.assign(svc, hit);
  }
  return svc;
}

/* 向导挂在「服务」视图的 #svc-wizard 里（第五轮：在 #view-services 第一个 panel 内）：
 * 从总览的空状态按钮 / 卡片「编辑」点进来时，必须先把「服务」视图切出来 ——
 * 否则向导在 display:none 里，focus() 与滚动都是空操作。
 * 关键：先同步 applyView（不等 hashchange 那一拍），再让地址栏跟上；
 * 否则编辑分支（svcCurrent 不跑网络）会在视图还隐藏时就去 focus / 滚。 */
function svcGotoServices() {
  const view = svcEl('view-services');
  if (view && view.classList.contains('is-active')) return;
  if (window.UI && typeof window.UI.applyView === 'function') {
    window.UI.applyView('services');    // 同步生效：.view / .nav__item 的 is-active + 顶栏标题
    if (typeof window.UI.go === 'function') window.UI.go('services');   // 地址栏 / 刷新后停在服务页
    return;
  }
  // ui.js 未加载时的兜底：自己切类 + 改 hash（与 ui.js 的结果一致，幂等）
  if (view) {
    document.querySelectorAll('.view').forEach((el) => el.classList.toggle('is-active', el === view));
    document.querySelectorAll('.nav__item').forEach((el) => {
      el.classList.toggle('is-active', el.getAttribute('data-view') === 'services');
    });
  }
  if (location.hash !== '#/services') location.hash = '#/services';
}

/* 把向导带到视野里并聚焦第一个可填字段：
 *   - 滚动留出 sticky 顶栏的高度（否则标题被压在顶栏下面）；
 *   - 编辑模式下 name / port 是 disabled，所以找「第一个没禁用的输入」而不是死盯 name；
 *   - 用即时滚动，不跟 prefers-reduced-motion 对着干。 */
function svcRevealWizard() {
  const box = svcEl('svc-wizard');
  if (!box || box.hidden) return;
  const rect = box.getBoundingClientRect();
  if (rect.top < 72 || rect.bottom > window.innerHeight) {
    window.scrollTo({ top: Math.max(0, window.scrollY + rect.top - 84) });
  }
  const form = svcEl('svc-form');
  const first = form && form.querySelector('input:not([disabled]):not([type="checkbox"]), select:not([disabled])');
  if (first && typeof first.focus === 'function') first.focus();
}

async function svcOpenWizard(name) {
  const box = svcEl('svc-wizard');
  if (!box) return;
  svcGotoServices();
  svcEditing = name || '';
  svcTplId = '';
  if (svcEditing) {
    box.innerHTML = svcWizardHtml('edit', await svcCurrent(svcEditing));
  } else {
    await svcLoadTemplates();
    svcAutoName = '';
    svcTplId = (svcTemplates[0] && svcTemplates[0].id) || '';
    box.innerHTML = svcWizardHtml('create', {});
    if (svcTemplates[0]) svcApplyTemplate(svcTemplates[0]);
  }
  box.hidden = false;
  const form = svcEl('svc-form');
  if (form) form.addEventListener('submit', svcSubmit);
  svcRevealWizard();
}

function svcCloseWizard() {
  const box = svcEl('svc-wizard');
  if (!box) return;
  // 焦点在向导里 → 关闭后还给「＋ 添加服务」按钮（不然焦点掉到 body，键盘用户会迷路）
  const hadFocus = !!(document.activeElement && box.contains(document.activeElement));
  box.hidden = true;
  box.innerHTML = '';
  svcEditing = '';
  svcTplId = '';
  svcAutoName = '';
  if (hadFocus) {
    const btn = svcEl('btn-add-service');
    if (btn && typeof btn.focus === 'function') btn.focus();
  }
}

/* ------------------------------ 提交 ------------------------------ */

function svcStr(form, n) {
  const el = form.elements[n];
  return el ? String(el.value).trim() : '';
}

function svcNum(form, n) {
  const v = svcStr(form, n);
  if (v === '') return undefined;
  const x = Number(v);
  return Number.isFinite(x) ? x : undefined;
}

/* 提交体：字段名严格对齐 brief 契约。新增带 name/template/port/sniff，编辑不带这三项。 */
function svcCollect(form, mode) {
  const body = {};
  if (mode === 'create') {
    body.name = svcStr(form, 'name');
    if (svcTplId) body.template = svcTplId;
    const port = svcNum(form, 'port');
    if (port != null) body.port = port;
  }
  body.label = svcStr(form, 'label');
  body.base = svcStr(form, 'base');
  ['priority', 'need_free_mib', 'max_inflight', 'max_queue'].forEach((k) => {
    const v = svcNum(form, k);
    if (v != null) body[k] = v;
  });
  ['health_path', 'unload_path', 'busy_path', 'free_path'].forEach((k) => {
    const v = svcStr(form, k);
    if (v !== '') body[k] = v;
  });
  const bf = svcStr(form, 'busy_fields');
  body.busy_fields = bf ? bf.split(',').map((x) => x.trim()).filter(Boolean) : [];
  // sniff 只归 POST：PATCH 的字段白名单里没有它（arbiter/services.py 的 PATCH_*_FIELDS）
  const chk = form.elements['sniff'];
  if (mode === 'create' && chk) body.sniff = !!chk.checked;
  return body;
}

/* 本地先拦一遍（后端还会再校验一次；这里只为少一次往返 + 指到具体字段） */
function svcValidate(body, mode) {
  if (mode === 'create' && !SVC_NAME_RE.test(body.name || '')) {
    return '服务名 name 必须小写字母开头、只含 a-z 0-9 _ -，长度 2~32（例：text2image）';
  }
  if (!body.label) return '显示名 label 不能为空';
  if (!/^https?:\/\/\S+$/i.test(body.base || '')) return '后端地址 base 必须以 http:// 或 https:// 开头';
  if (body.port != null && (!Number.isInteger(body.port) || body.port < 1 || body.port > 65535)) {
    return '端口 port 必须是 1~65535 的整数（留空 = 自动分配）';
  }
  return '';
}

async function svcSubmit(ev) {
  ev.preventDefault();
  const form = ev.target;
  const mode = svcEditing ? 'edit' : 'create';
  const body = svcCollect(form, mode);
  const out = svcEl('svc-out');
  const bad = svcValidate(body, mode);
  if (bad) {
    if (out) { out.textContent = bad; out.style.color = 'var(--red)'; }
    return;
  }
  const btn = form.querySelector('button[type="submit"]');
  if (btn) btn.disabled = true;
  if (out) { out.textContent = '提交中…'; out.style.color = 'var(--muted)'; }
  const r = mode === 'edit'
    ? await api(`${SVC_API}/${encodeURIComponent(svcEditing)}`, { method: 'PATCH', body: JSON.stringify(body) })
    : await api(SVC_API, { method: 'POST', body: JSON.stringify(body) });
  if (btn) btn.disabled = false;
  if (!r.ok) {
    const msg = svcErrText(r);
    if (out) { out.textContent = '失败：' + msg; out.style.color = 'var(--red)'; }
    svcToast('保存失败：' + msg, 'err');
    return;
  }
  const name = body.name || svcEditing;
  svcCloseWizard();
  svcToast(mode === 'edit' ? `已保存 ${name}` : `已添加服务 ${name}，端口与队列已热生效`);
  logLine('服务', mode === 'edit' ? `已更新服务 ${name}` : `已添加服务 ${name}`, 'log__kind--ok');
  await svcReloadAll();
}

async function svcDelete(name) {
  const label = (typeof labelOfCategory === 'function' && labelOfCategory(name)) || name;
  const ok = window.confirm(`删除服务「${label}」（${name}）？\n\n`
    + '· 如果它正占用显存，会先卸载再放开占用\n'
    + '· 它的代理端口会被停掉，对应队列与统计一起消失\n'
    + '· config.json 里 backends / categories / listen.categories 三处一起删\n\n'
    + '此操作不可撤销。');
  if (!ok) return;
  const r = await api(`${SVC_API}/${encodeURIComponent(name)}`, { method: 'DELETE' });
  if (!r.ok) {
    const msg = svcErrText(r);
    svcToast('删除失败：' + msg, 'err');
    logLine('服务', `删除 ${name} 失败：${msg}`, 'log__kind--err');
    return;
  }
  if (svcEditing === name) svcCloseWizard();
  svcToast(`已删除 ${name}`);
  logLine('服务', `已删除服务 ${name}`, 'log__kind--warn');
  await svcReloadAll();
}

/* SSE 事件（app.js 的 eventHandlers() 会把这些合并进去）：别人（包括脚本）改了服务也能跟上 */
function svcHandlers() {
  return {
    service_added: (e) => { logLine('服务', `已添加 ${e.name}`, 'log__kind--ok'); svcReloadAll(); },
    service_updated: (e) => { logLine('服务', `已更新 ${e.name}`, 'log__kind--ok'); svcReloadAll(); },
    service_removed: (e) => { logLine('服务', `已删除 ${e.name}`, 'log__kind--warn'); svcReloadAll(); },
  };
}

/* 增删改之后：配置（类别/后端/端口）、访问地址、状态三份一起刷新 */
async function svcReloadAll() {
  await loadConfig();
  await loadEndpoints();
  await refresh();
}

/* ------------------------------ 事件绑定 ------------------------------ */

document.addEventListener('click', (ev) => {
  const t = ev.target && ev.target.closest
    ? ev.target.closest('[data-tpl],[data-svc-add],[data-svc-edit],[data-svc-del],[data-svc-cancel]')
    : null;
  if (!t) return;
  if (t.hasAttribute('data-tpl')) {
    const id = t.getAttribute('data-tpl');
    svcTplId = id;
    const chips = document.querySelectorAll('#svc-templates .tpl');
    chips.forEach((b) => b.classList.toggle('tpl--on', b === t));
    svcApplyTemplate(svcTplById(id));
  } else if (t.hasAttribute('data-svc-add')) {
    svcOpenWizard('');
  } else if (t.hasAttribute('data-svc-edit')) {
    svcOpenWizard(t.getAttribute('data-svc-edit'));
  } else if (t.hasAttribute('data-svc-del')) {
    svcDelete(t.getAttribute('data-svc-del'));
  } else {
    svcCloseWizard();
  }
});

document.addEventListener('keydown', (ev) => {
  const box = svcEl('svc-wizard');
  if (ev.key === 'Escape' && box && !box.hidden) svcCloseWizard();
});

(function svcBindAddButton() {
  const btn = svcEl('btn-add-service');
  if (btn) btn.addEventListener('click', () => svcOpenWizard(''));
})();

/* app.js 通过 window.SvcUI 调空状态与卡片操作（它在 app.js 之前加载，届时已就绪） */
window.SvcUI = {
  emptyState: svcEmptyState,
  cardActions: svcCardActions,
  openWizard: svcOpenWizard,
  closeWizard: svcCloseWizard,
  collect: svcCollect,
  validate: svcValidate,
  handlers: svcHandlers,
};
