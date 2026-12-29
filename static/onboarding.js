/* GPU Arbiter 控制台 —— 首启引导层（一个服务都没有时弹出，帮用户创建第一个服务）。
 *
 * 行为（DOM 在 index.html 的 #onboarding，样式在 style.css 的 .onboarding*）：
 *   1) 启动后读 /api/status：categories 是空数组 且 localStorage['arbiter.onboarding.dismissed'] !== '1'
 *      → 去掉 #onboarding 的 hidden（显示全屏遮罩）；否则保持隐藏。
 *   2) 点 #onboarding-add：隐藏引导 + 调 window.SvcUI.openWizard('')（services.js 会顺带切到 #/services）。
 *   3) 点 #onboarding-skip 或按 ESC：隐藏 + 写 localStorage['arbiter.onboarding.dismissed']='1'（以后不再自动弹）。
 *   4) 每 5 秒复查一次 /api/status：服务出现（或后端恢复上报）→ 自动隐藏；服务被删光 → 再弹（没被 dismissed 的话）。
 *      正在编辑向导（#svc-wizard 未隐藏）时不弹，免得遮罩盖住表单。
 *   5) 页面里没有 #onboarding（旧版 index.html）→ 整个脚本静默退出，不报错、不发请求。
 *
 * 取数优先用 app.js 的 api()（会带访问令牌）；拿不到就退回裸 fetch；都失败当「没数据」静默跳过。
 */
(function onboarding() {
  'use strict';

  const BOX_ID = 'onboarding';
  const DISMISS_KEY = 'arbiter.onboarding.dismissed';
  const POLL_MS = 5000;

  function box() {
    return document.getElementById(BOX_ID);
  }

  function isDismissed() {
    try {
      return localStorage.getItem(DISMISS_KEY) === '1';
    } catch (err) {
      /* 隐私模式 / 禁用存储：当没记住过（本次会话里点「稍后再说」仍然生效） */
      return false;
    }
  }

  function rememberDismissed() {
    try {
      localStorage.setItem(DISMISS_KEY, '1');
    } catch (err) {
      console.warn('[onboarding] 无法记住「已关闭」：', err);
    }
  }

  function hide() {
    const el = box();
    if (el) el.hidden = true;
    // 把焦点还给页面（aria-modal 的对话框关掉后不该把焦点留在不可见的元素上）
    if (lastFocus && typeof lastFocus.focus === 'function') {
      try { lastFocus.focus(); } catch (err) { /* 元素已移除：忽略 */ }
    }
    lastFocus = null;
  }

  let lastFocus = null;

  function show() {
    const el = box();
    if (!el || !el.hidden) return;
    lastFocus = document.activeElement;
    el.hidden = false;
    // aria-modal 的对话框打开后把焦点移到主按钮（Tab 不会先跑到遮罩后的页面）
    const add = document.getElementById('onboarding-add');
    if (add && typeof add.focus === 'function') add.focus();
  }

  /* 向导开着就别弹遮罩（用户正在填表单） */
  function wizardOpen() {
    const w = document.getElementById('svc-wizard');
    return !!(w && !w.hidden);
  }

  /* 取 JSON：优先 app.js 的 api()（带令牌），其次裸 fetch；失败返回 null（调用方静默跳过） */
  async function getJson(path) {
    try {
      if (typeof api === 'function') {
        const r = await api(path, {}, false);
        return r && r.ok ? r.data : null;
      }
      const res = await fetch(path);
      return res.ok ? await res.json() : null;
    } catch (err) {
      return null;
    }
  }

  /* 只有后端明确上报「categories 是空数组」才算 0 服务；字段缺失（老后端）不当作空 */
  function hasNoServices(data) {
    return !!(data && Array.isArray(data.categories) && data.categories.length === 0);
  }

  /* 根据 /api/status 决定显不显示引导 */
  async function sync() {
    if (!box()) return;
    const data = await getJson('/api/status');
    if (!data) return;                       // 拿不到状态：保持现状，不贸然弹
    if (!hasNoServices(data)) {
      hide();                                // 有服务了 → 收起
      return;
    }
    if (isDismissed() || wizardOpen()) return;
    show();
  }

  function onAdd() {
    hide();
    const ui = window.SvcUI;
    if (ui && typeof ui.openWizard === 'function') ui.openWizard('');
  }

  function onSkip() {
    hide();
    rememberDismissed();
  }

  function onKeydown(ev) {
    const el = box();
    if (!el || el.hidden) return;
    if (ev.key === 'Escape') {
      ev.preventDefault();
      onSkip();
    }
  }

  function bind() {
    const el = box();
    if (!el) return;                         // 旧页面：没有引导层，静默退出
    const add = document.getElementById('onboarding-add');
    if (add) add.addEventListener('click', onAdd);
    const skip = document.getElementById('onboarding-skip');
    if (skip) skip.addEventListener('click', onSkip);
    document.addEventListener('keydown', onKeydown);
    sync();
    setInterval(sync, POLL_MS);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();

  window.Onboarding = { sync: sync, hide: hide, show: show };
})();
