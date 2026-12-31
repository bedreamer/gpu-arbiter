/* GPU Arbiter 控制台 —— 「显存」视图：读 /api/vram（nvidia-smi 整卡 + 进程占用）渲染两张表。
 *
 * 与 app.js / services.js 同一全局作用域，复用 app.js 的 api() / esc()（都在调用时解析，
 * 那时 app.js 已加载完）。本文件在 ui.js 之后加载（见 index.html 脚本顺序）：切到「显存」视图时
 * ui.js 的 applyView 会调 window.loadVram()；直接打开 / 刷新 #/vram 时 ui.js 先跑、那时 loadVram
 * 还没定义，所以本文件 init 时自己补一次（仅当 #view-vram 已激活）。
 * 只做一件事：把 /api/vram 的 {ok, gpu, detail, processes, per_process_memory, ts} 填进
 *   #vram-gpu-rows（9 列） / #vram-proc-rows（4 列） / #vram-ts / #vram-proc-hint。
 * 页面里没有这些元素（旧页面）时静默返回，不发请求。
 */
(function vramView() {
  'use strict';

  const REFRESH_MS = 5000;
  const TYPE_LABEL = { 'C': '计算', 'C+G': '图形+计算', 'G': '图形' };
  let timer = null;   // 只这一个定时器：视图激活时每 5s 刷一次

  /* 本地转义兜底：正常走 app.js 的 esc()（同作用域）；app.js 没加载时也不至于注入。 */
  function safe(v) {
    if (typeof esc === 'function') return esc(v);
    return String(v == null ? '' : v).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }

  /* 1024 MiB 以上换 GiB（两位小数），否则整数 MiB。null/undefined → — */
  function fmtMib(mib) {
    if (mib == null || !isFinite(mib)) return '—';
    const n = Number(mib);
    if (Math.abs(n) >= 1024) return (n / 1024).toFixed(2) + ' GiB';
    return Math.round(n) + ' MiB';
  }

  /* 数值 + 单位；null 显示 — */
  function withUnit(v, unit) {
    if (v == null || v === '' || !isFinite(v)) return '—';
    return String(Number(v)) + unit;
  }

  function fmtClock(ts) {
    const d = ts ? new Date(Number(ts) * 1000) : new Date();
    if (isNaN(d.getTime())) return '—';
    const p = (n) => String(n).padStart(2, '0');
    return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }

  /* 一行占位（跨整表） */
  function placeholderRow(cols, text) {
    return '<tr><td colspan="' + cols + '" class="muted">' + safe(text) + '</td></tr>';
  }

  function renderGpu(tbody, detail) {
    if (!tbody) return;
    if (!detail) {
      tbody.innerHTML = placeholderRow(9, 'nvidia-smi 不可用');
      return;
    }
    tbody.innerHTML = '<tr>'
      + '<td>' + safe(detail.name || '—') + '</td>'
      + '<td>' + safe(detail.driver || '—') + '</td>'
      + '<td class="num">' + safe(fmtMib(detail.used_mib)) + '</td>'
      + '<td class="num">' + safe(fmtMib(detail.free_mib)) + '</td>'
      + '<td class="num">' + safe(fmtMib(detail.total_mib)) + '</td>'
      + '<td class="num">' + safe(withUnit(detail.util_pct, '%')) + '</td>'
      + '<td class="num">' + safe(withUnit(detail.temp_c, '°C')) + '</td>'
      + '<td class="num">' + safe(withUnit(detail.fan_pct, '%')) + '</td>'
      + '<td class="num">' + safe(withUnit(detail.power_w, ' W')) + '</td>'
      + '</tr>';
  }

  /* 显存占用降序（拿不到单进程显存的排最后），再按 pid 升序 */
  function sortProcs(list) {
    return list.slice().sort((a, b) => {
      const au = a && a.used_mib != null ? Number(a.used_mib) : null;
      const bu = b && b.used_mib != null ? Number(b.used_mib) : null;
      if (au == null && bu != null) return 1;
      if (au != null && bu == null) return -1;
      if (au != null && bu != null && au !== bu) return bu - au;
      return (Number(a && a.pid) || 0) - (Number(b && b.pid) || 0);
    });
  }

  function renderProcs(tbody, processes) {
    if (!tbody) return;
    if (processes == null) {
      tbody.innerHTML = placeholderRow(4, '读不到进程清单');
      return;
    }
    if (!processes.length) {
      tbody.innerHTML = placeholderRow(4, '没有进程持有 GPU');
      return;
    }
    tbody.innerHTML = sortProcs(processes).map((p) => {
      const full = (p && (p.name || p.short)) || '';
      const short = (p && (p.short || p.name)) || '—';
      const type = (p && p.type) || '';
      const mem = p && p.used_mib != null ? fmtMib(p.used_mib) : 'N/A';
      return '<tr>'
        + '<td class="num">' + safe(p && p.pid != null ? p.pid : '—') + '</td>'
        + '<td>' + safe(TYPE_LABEL[type] || type || '—') + '</td>'
        + '<td><span title="' + safe(full) + '">' + safe(short) + '</span></td>'
        + '<td class="num">' + safe(mem) + '</td>'
        + '</tr>';
    }).join('');
  }

  async function loadVram() {
    const gpuRows = document.getElementById('vram-gpu-rows');
    const procRows = document.getElementById('vram-proc-rows');
    if (!gpuRows && !procRows) return;   // 旧页面没有这个视图

    let r = null;
    try {
      if (typeof api === 'function') {
        r = await api('/api/vram');            // app.js 的 api() 会带上访问令牌
      } else {
        const res = await fetch('/api/vram');
        r = { ok: res.ok, status: res.status, data: await res.json() };
      }
    } catch (err) {
      console.warn('[vram] 读取 /api/vram 失败：', err);
      r = null;
    }

    if (!r || !r.ok || !r.data || typeof r.data !== 'object') {
      const msg = r && r.status ? '读取失败（HTTP ' + r.status + '）' : '读取失败';
      if (gpuRows) gpuRows.innerHTML = placeholderRow(9, msg);
      if (procRows) procRows.innerHTML = placeholderRow(4, msg);
      return;
    }

    const d = r.data;
    renderGpu(gpuRows, d.detail || null);
    renderProcs(procRows, d.processes === undefined ? null : d.processes);

    const tsEl = document.getElementById('vram-ts');
    if (tsEl) tsEl.textContent = '更新于 ' + fmtClock(d.ts);

    const hintEl = document.getElementById('vram-proc-hint');
    if (hintEl) {
      if (d.per_process_memory === false) {
        hintEl.textContent = 'Windows WDDM 下 nvidia-smi 拿不到单进程显存（显示 N/A）';
      } else {
        const n = Array.isArray(d.processes) ? d.processes.length : 0;
        hintEl.textContent = '共 ' + n + ' 个进程';
      }
    }
  }

  function bindRefresh() {
    const btn = document.getElementById('btn-vram-refresh');
    if (btn && !btn.dataset.vramBound) {
      btn.dataset.vramBound = '1';
      btn.addEventListener('click', () => { loadVram(); });
    }
  }

  /* 只在「显存」视图激活时刷新，避免在别的页签上空跑 nvidia-smi */
  function startTimer() {
    if (timer) return;
    timer = setInterval(() => {
      const v = document.getElementById('view-vram');
      if (v && v.classList.contains('is-active')) loadVram();
    }, REFRESH_MS);
  }

  window.loadVram = loadVram;

  /* 首屏补拉：直接打开 / 刷新 #/vram 时 ui.js 的 applyView 早于本文件执行（loadVram 那时还没定义），
   * 不补这一下两张表会空到 5s 定时器首 tick。只在视图已激活时拉，不在别的页签空跑 nvidia-smi。 */
  function firstPaint() {
    const v = document.getElementById('view-vram');
    if (v && v.classList.contains('is-active')) loadVram();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { bindRefresh(); startTimer(); firstPaint(); });
  } else {
    bindRefresh();
    startTimer();
    firstPaint();
  }
})();
