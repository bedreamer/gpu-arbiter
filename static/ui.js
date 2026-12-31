/* GPU Arbiter 控制台 —— 视图路由（hash）+ 主题切换 + 图表取色（与 app.js / services.js 共用全局作用域）。
 *
 * 职责边界（只做这几件事，业务渲染仍由 app.js / tables.js / services.js 按 id 自己干）：
 *   1) hash 路由：8 个视图 overview/services/queues/stats/config/events/docs/about；
 *      无 hash 或未知 hash → overview；切视图只动 .view/.nav__item 的 is-active 与顶栏标题。
 *   2) 主题：body[data-theme="dark|light"]，持久化在 localStorage['arbiter.theme']；
 *      无存储值时参考 prefers-color-scheme（默认 dark）。
 *   3) 图表取色：uiColor() / uiAlpha() 读 body 上的 CSS 变量，供 app.js 的 canvas 绘制调用；
 *      不缓存（每次绘制现读），所以切主题后重绘一次就是新配色。
 *   4) 关于页数据：读 /api/health 把 version / uptime_s 填进 #about-version / #about-uptime。
 *
 * 加载顺序：index.html 里 app.js → ui.js → tables.js → services.js → onboarding.js。
 * app.js 只在运行时（boot 之后）才调 uiColor/uiAlpha，那时本文件已经执行完，不存在未定义。
 */
(function uiShell() {
  'use strict';

  /* ------------------------------ 视图表 ------------------------------ */
  /* title → #page-title；sub → #page-sub（顶栏副标题，一句话说清这个视图看什么） */
  const VIEWS = {
    overview: { title: '总览', sub: '占用者 · 显存曲线 · 切换控制' },
    services: { title: '服务', sub: '服务卡片 · 后端进程 · 访问地址' },
    queues: { title: '队列', sub: '各类别排队情况 · 嗅探日志' },
    stats: { title: '统计', sub: '调用统计 · 切换统计 · 切换历史' },
    vram: { title: '显存', sub: 'nvidia-smi：整卡显存与进程占用' },
    config: { title: '配置', sub: '类别参数 · 调度超时 · 自动卸载显存' },
    events: { title: '事件', sub: '实时事件流（SSE）' },
    docs: { title: '文档', sub: '接入指南：把客户端 base_url 指向对应类别的代理口' },
    about: { title: '关于', sub: '版本信息与联系方式' },
  };
  const DEFAULT_VIEW = 'overview';
  const THEME_KEY = 'arbiter.theme';

  function hasView(name) {
    return Object.prototype.hasOwnProperty.call(VIEWS, name);
  }

  /* ------------------------------ hash 路由 ------------------------------ */
  /* '#/stats' / '#stats' / '' → 'stats' / 'stats' / 'overview'；未知名字一律回落 overview */
  function viewFromHash(hash) {
    const name = String(hash || '')
      .replace(/^#\/?/, '')
      .split(/[?#]/)[0]
      .trim()
      .toLowerCase();
    return hasView(name) ? name : DEFAULT_VIEW;
  }

  function applyView(name) {
    const view = hasView(name) ? name : DEFAULT_VIEW;
    document.querySelectorAll('.view').forEach((el) => {
      el.classList.toggle('is-active', el.dataset.view === view);
    });
    document.querySelectorAll('.nav__item').forEach((el) => {
      el.classList.toggle('is-active', el.dataset.view === view);
    });
    const meta = VIEWS[view];
    const title = document.getElementById('page-title');
    if (title) title.textContent = meta.title;
    const sub = document.getElementById('page-sub');
    if (sub) sub.textContent = meta.sub;
    document.title = 'GPU Arbiter · ' + meta.title;
    if (view === 'overview') redrawChart();
    if (view === 'about') loadAbout();   // 每次进关于页都现拉一次版本/运行时长
    if (view === 'vram' && typeof loadVram === 'function') loadVram();   // 显存视图（static/vram.js）
  }

  /* 读 location.hash 并应用；地址不是规范形式（空 / 未知 / 少了斜杠）时用 replaceState 归一，
   * 这样刷新与分享都稳定（replaceState 不触发 hashchange，也不会多一条历史记录）。 */
  function syncRoute() {
    const view = viewFromHash(location.hash);
    const canonical = '#/' + view;
    if (location.hash !== canonical) {
      try {
        history.replaceState(null, '', canonical);
      } catch (err) {
        /* 少数环境（file:// / 沙箱）禁用 history：忽略，只渲染视图即可 */
        console.warn('[ui] 无法规范化地址栏 hash：', err);
      }
    }
    applyView(view);
  }

  /* 跳到某个视图（给 services.js 之类用：UI.go('services')） */
  function go(name) {
    const target = hasView(name) ? name : DEFAULT_VIEW;
    const want = '#/' + target;
    if (location.hash === want) syncRoute(); // 已经是这个 hash：不会触发 hashchange，手动应用
    else location.hash = want;
  }

  /* 视图切回总览时补一次重绘：canvas 在 display:none 期间 clientWidth 为 0，
   * 尺寸会算成兜底值，不重绘就会「曲线只剩半张图」直到下一次 3s 轮询。 */
  function redrawChart() {
    if (typeof drawChart !== 'function' || typeof state === 'undefined' || !state) return;
    const s = state.status;
    if (!s) return;
    try {
      drawChart((s.vram && s.vram.series) || [], s);
    } catch (err) {
      console.warn('[ui] 图表重绘失败：', err);
    }
  }

  /* ------------------------------ 关于页（版本 / 运行时长） ------------------------------ */
  /* uptime_s → 'Xh Ym' / 'Xm Ys' / 'Xs'（与 app.js 的 fmtDur 同一套格式，这里自己算，
   * 不依赖 app.js 的全局，方便单独加载/测试） */
  function fmtUptime(sec) {
    if (sec == null || Number.isNaN(Number(sec))) return '—';
    const s = Math.max(0, Math.round(Number(sec)));
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
    return Math.floor(s / 3600) + 'h ' + Math.floor((s % 3600) / 60) + 'm';
  }

  /* 读 /api/health 填 #about-version / #about-uptime。
   * 元素不存在（旧页面）就直接返回，不发请求；拿不到数据则保留初始的「—」。 */
  async function loadAbout() {
    const verEl = document.getElementById('about-version');
    const upEl = document.getElementById('about-uptime');
    if (!verEl && !upEl) return;
    let data = null;
    try {
      if (typeof api === 'function') {          // app.js 的 api() 会带访问令牌
        const r = await api('/api/health', {}, false);
        data = r && r.ok ? r.data : null;
      } else {
        const res = await fetch('/api/health');
        data = res.ok ? await res.json() : null;
      }
    } catch (err) {
      console.warn('[ui] 读取 /api/health 失败：', err);
    }
    if (!data) return;
    if (verEl) verEl.textContent = data.version ? String(data.version) : '—';
    if (upEl) upEl.textContent = fmtUptime(data.uptime_s);
  }

  /* ------------------------------ 主题 ------------------------------ */
  function storedTheme() {
    try {
      const v = localStorage.getItem(THEME_KEY);
      return v === 'light' || v === 'dark' ? v : '';
    } catch (err) {
      /* 隐私模式 / 禁用存储：当没有存过，退回系统偏好 */
      console.warn('[ui] 读取主题设置失败：', err);
      return '';
    }
  }

  function systemTheme() {
    const mq = window.matchMedia && window.matchMedia('(prefers-color-scheme: light)');
    return mq && mq.matches ? 'light' : 'dark';
  }

  function applyTheme(theme) {
    const next = theme === 'light' ? 'light' : 'dark';
    document.body.dataset.theme = next;
    const btn = document.getElementById('btn-theme');
    if (btn) {
      const tip = next === 'dark' ? '当前深色主题，点击切换到浅色' : '当前浅色主题，点击切换到深色';
      btn.title = tip;
      btn.setAttribute('aria-label', tip);
      btn.setAttribute('aria-pressed', next === 'light' ? 'true' : 'false');
    }
    redrawChart(); // canvas 颜色是画上去的，切主题要重绘一次才换色
  }

  function toggleTheme() {
    const next = document.body.dataset.theme === 'light' ? 'dark' : 'light';
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch (err) {
      /* 存不了就只在本次会话生效，不打断切换 */
      console.warn('[ui] 保存主题设置失败：', err);
    }
    applyTheme(next);
  }

  /* --------------------- 供 app.js 的 canvas 绘制取色 --------------------- */
  /* 读 body 上的 CSS 变量（主题变量定义在 :root 与 body[data-theme="light"]）；
   * 拿不到就退回 app.js 传进来的硬编码色，保证图表永远画得出来。 */
  function uiColor(name, fallback) {
    try {
      const v = getComputedStyle(document.body).getPropertyValue(name).trim();
      return v || fallback;
    } catch (err) {
      return fallback;
    }
  }

  /* 给颜色加透明度：吃 #rgb / #rrggbb / rgb(...)；认不出的形式原样返回（顶多不透明，不报错） */
  function uiAlpha(color, alpha) {
    const c = String(color == null ? '' : color).trim();
    const hex6 = /^#([0-9a-f]{6})$/i.exec(c);
    if (hex6) {
      const n = parseInt(hex6[1], 16);
      return 'rgba(' + ((n >> 16) & 255) + ',' + ((n >> 8) & 255) + ',' + (n & 255) + ',' + alpha + ')';
    }
    const hex3 = /^#([0-9a-f]{3})$/i.exec(c);
    if (hex3) {
      const h = hex3[1];
      const r = parseInt(h[0] + h[0], 16);
      const g = parseInt(h[1] + h[1], 16);
      const b = parseInt(h[2] + h[2], 16);
      return 'rgba(' + r + ',' + g + ',' + b + ',' + alpha + ')';
    }
    if (c.indexOf('rgb(') === 0) return c.replace('rgb(', 'rgba(').replace(')', ',' + alpha + ')');
    return c;
  }

  /* ------------------------------ 启动 ------------------------------ */
  function init() {
    applyTheme(storedTheme() || systemTheme());
    const btn = document.getElementById('btn-theme');
    if (btn) btn.addEventListener('click', toggleTheme);
    window.addEventListener('hashchange', syncRoute);
    syncRoute();
    loadAbout();   // 启动时拉一次版本/运行时长（不在关于页也不亏：一个 /api/health）
  }

  /* 本文件在 body 末尾加载：正常情况 readyState 已是 interactive/complete，直接 init；
   * 若被改成 defer/提前加载，则等 DOMContentLoaded。 */
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();

  window.uiColor = uiColor;
  window.uiAlpha = uiAlpha;
  window.UI = { go: go, view: () => viewFromHash(location.hash), applyView: applyView, applyTheme: applyTheme };
})();
