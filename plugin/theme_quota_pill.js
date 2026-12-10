// AG_QUOTA_POOL_PILL_MANAGED v1.4.4
// 反重力拼车 · 对话框底部 tok/s ttft 右侧实时共享池水位胶囊 (theme-patch user/custom.js 扩展)
(function initAgQuotaPoolPill(ctx) {
  if (typeof document === 'undefined' || typeof window === 'undefined') return;
  if (window.location && String(window.location.protocol || '').startsWith('plugin:')) return;

  const PILL_ATTR = 'data-ag-quota-pill';
  const PILL_CLS = 'ag-quota-pool-pill';
  const STYLE_ID = 'ag-quota-pool-pill-style';
  const TT_ID = 'ag-quota-pool-tooltip';
  const WS_URL = 'ws://127.0.0.1:58912';

  let destroyed = false;
  let latestData = null;
  let ws = null;
  let wsRetryTimer = null;
  let wsRetryMs = 3000;
  let fallbackTimer = null;
  let syncRaf = 0;
  let hideTtTimer = null;
  let activePill = null;
  let mo = null;

  const esc = (s) =>
    String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');

  function fmtDur(sec) {
    sec = Math.max(0, Math.floor(Number(sec) || 0));
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d > 0) return `${d}d${h}h`;
    if (h > 0) return `${h}h${m}m`;
    return `${Math.max(1, m)}m`;
  }

  function levelColor(level) {
    if (level === 'red') return '#f26d7d';
    if (level === 'yellow') return '#e8b349';
    return '#36c98e';
  }

  function injectStyle() {
    if (document.getElementById(STYLE_ID)) return;
    const st = document.createElement('style');
    st.id = STYLE_ID;
    st.textContent = `
      .${PILL_CLS} {
        display: inline-flex !important;
        align-items: center;
        gap: 4px;
        flex: 0 0 auto !important;
        height: 22px;
        margin-left: 4px;
        padding: 0 6px 0 7px;
        border-left: 1px solid rgba(128, 128, 128, 0.28);
        font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace) !important;
        font-variant-numeric: tabular-nums;
        font-size: 10.5px !important;
        font-weight: 500 !important;
        line-height: 1;
        white-space: nowrap;
        cursor: pointer;
        user-select: none;
        opacity: 0.88;
        transition: opacity .15s ease, background-color .15s ease;
        border-radius: 5px;
      }
      .${PILL_CLS}:hover {
        opacity: 1;
        background-color: rgba(128, 128, 128, 0.12);
      }
      .${PILL_CLS}:first-child {
        margin-left: 0;
        padding-left: 4px;
        border-left: none;
      }
      .${PILL_CLS} .ag-qp-dot {
        width: 6px;
        height: 6px;
        border-radius: 50%;
        flex: none;
        display: inline-block;
      }
      .${PILL_CLS} .ag-qp-txt {
        display: inline-block;
        color: inherit;
      }
      #${TT_ID} {
        position: fixed;
        z-index: 2147483640;
        width: 320px;
        max-width: calc(100vw - 24px);
        padding: 10px 12px;
        border-radius: 12px;
        background: rgba(17, 24, 39, 0.96);
        color: #eef4fa;
        border: 1px solid rgba(207, 232, 247, 0.18);
        box-shadow: 0 12px 32px rgba(0, 0, 0, 0.38);
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
        font-size: 11.5px;
        line-height: 1.45;
        font-variant-numeric: tabular-nums;
        pointer-events: auto;
        opacity: 0;
        visibility: hidden;
        transform: translateY(4px);
        transition: opacity .14s ease, transform .14s ease, visibility .14s ease;
      }
      html:not([data-ag-theme-mode="dark"]) body:not(.dark):not(.theme-dark) #${TT_ID} {
        background: rgba(252, 252, 250, 0.97);
        color: #1f1e1d;
        border-color: rgba(0, 0, 0, 0.12);
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.15);
      }
      #${TT_ID}[data-visible="1"] {
        opacity: 1;
        visibility: visible;
        transform: translateY(0);
      }
      #${TT_ID} .ag-qpt-hd {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 6px;
        font-weight: 700;
        margin-bottom: 6px;
      }
      #${TT_ID} .ag-qpt-badge {
        padding: 1px 7px;
        border-radius: 999px;
        font-size: 10px;
        font-weight: 700;
        border: 1px solid rgba(128,128,128,.3);
      }
      #${TT_ID} .ag-qpt-win {
        padding: 6px 8px;
        border-radius: 8px;
        background: rgba(128, 128, 128, 0.10);
        margin-top: 5px;
      }
      #${TT_ID} .ag-qpt-row {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 6px;
      }
      #${TT_ID} .ag-qpt-sub {
        font-size: 10.5px;
        opacity: 0.78;
        margin-top: 2px;
      }
      #${TT_ID} .ag-qpt-bar {
        position: relative;
        height: 6px;
        border-radius: 999px;
        background: rgba(128, 128, 128, 0.22);
        margin: 5px 0 3px;
      }
      #${TT_ID} .ag-qpt-fill {
        height: 100%;
        border-radius: 999px;
      }
      #${TT_ID} .ag-qpt-tick {
        position: absolute;
        top: -2px;
        bottom: -2px;
        width: 2px;
      }
    `;
    (document.head || document.documentElement).appendChild(st);
  }

  function ensureTooltip() {
    let tt = document.getElementById(TT_ID);
    if (!tt) {
      tt = document.createElement('div');
      tt.id = TT_ID;
      tt.addEventListener('mouseenter', () => {
        if (hideTtTimer) {
          clearTimeout(hideTtTimer);
          hideTtTimer = null;
        }
      });
      tt.addEventListener('mouseleave', () => {
        scheduleHideTooltip();
      });
      document.body.appendChild(tt);
    }
    return tt;
  }

  function scheduleHideTooltip() {
    if (hideTtTimer) clearTimeout(hideTtTimer);
    hideTtTimer = setTimeout(() => {
      hideTtTimer = null;
      const tt = document.getElementById(TT_ID);
      if (tt) tt.removeAttribute('data-visible');
      activePill = null;
    }, 180);
  }

  function renderWindowDetail(title, win) {
    if (!win) return '';
    const pct = Number(win.remaining_pct || 0);
    const lvl = (win.light && win.light.level) || 'green';
    const col = levelColor(lvl);
    const cd = win.mode === 'idle_full'
      ? '满血待机'
      : (win.cycle_active && win.refresh_in_sec > 0 ? `${fmtDur(win.refresh_in_sec)} 后重置 (${win.refresh_at_str || '--'})` : (win.refresh_at_str || '运行中'));
    const br = win.burn_rate;
    let burnLine = '';
    if (win.mode === 'idle_full') {
      burnLine = '用后开始计时';
    } else if (br && br.pct_per_hour >= 0.05 && br.runway_hours != null) {
      const rw = br.runway_hours >= 24 ? `${(br.runway_hours / 24).toFixed(1)}d` : `${br.runway_hours.toFixed(1)}h`;
      burnLine = br.will_exhaust_before_reset
        ? `-${br.pct_per_hour.toFixed(1)}%/h · ⚠️ 预计 ${rw} 耗尽（早于重置）`
        : `-${br.pct_per_hour.toFixed(1)}%/h · 预计可用 ${rw}（可撑到重置）`;
    } else {
      burnLine = '消耗平稳';
    }
    const usdTxt = win.pool_capacity_usd ? ` · 等效 $${Number(win.window_usd || 0).toFixed(2)}/$${Number(win.pool_capacity_usd || 0).toFixed(0)}` : '';
    return `
      <div class="ag-qpt-win">
        <div class="ag-qpt-row">
          <b>${esc(title)}</b>
          <span><b style="color:${col}">${pct.toFixed(1)}%</b> · <span style="opacity:.85">${esc(cd)}</span></span>
        </div>
        <div class="ag-qpt-sub">${esc(burnLine)}${esc(usdTxt)}</div>
      </div>
    `;
  }

  function renderTooltipHtml(d) {
    if (!d || !d.ok) {
      return `<div class="ag-qpt-hd"><span>反重力拼车水位</span><span class="ag-qpt-badge">等待连接</span></div>
        <div class="ag-qpt-sub">${esc((d && d.error) || '正在等待拼车插件同步数据…')}</div>`;
    }
    const ol = d.overall_light || { level: 'green', label: '绿灯充裕', advice: '' };
    const col = levelColor(ol.level);
    const me5 = Number(d.me_5h_pct || 0);
    const warn5 = Number(d.member_5h_warn_pct || 50);
    const lim5 = Number(d.member_5h_limit_pct || 75);
    const meCol = me5 >= lim5 ? '#f26d7d' : (me5 >= warn5 ? '#e8b349' : '#36c98e');

    let memRows = '';
    if (Array.isArray(d.members_5h) && d.members_5h.length > 0) {
      memRows = `<div class="ag-qpt-sub" style="margin-top:6px">5h 活跃：` +
        d.members_5h.slice(0, 4).map((m) => `${esc(m.name)} ${Number(m.pct || 0).toFixed(1)}%`).join(' · ') +
        `</div>`;
    }
    return `
      <div class="ag-qpt-hd">
        <span>拼车池实时水位${d.source === 'mgy_local' ? ' (本机)' : ''}</span>
        <span class="ag-qpt-badge" style="color:${col};border-color:${col}">${esc(ol.label || '正常')}</span>
      </div>
      ${renderWindowDetail('5 小时工作池', d.five_hour)}
      ${renderWindowDetail('7 天周天花板', d.weekly)}
      ${d.source !== 'mgy_local' ? `
        <div class="ag-qpt-win">
          <div class="ag-qpt-row">
            <span>我的近 5h 占用</span>
            <b style="color:${meCol}">${me5.toFixed(1)}% <span style="opacity:.7;font-weight:500">(${warn5}%/${lim5}%线)</span></b>
          </div>
          <div class="ag-qpt-bar">
            <div class="ag-qpt-fill" style="width:${Math.max(0, Math.min(100, me5)).toFixed(1)}%;background:${meCol}"></div>
            <div class="ag-qpt-tick" style="left:${warn5}%;background:#e8b349"></div>
            <div class="ag-qpt-tick" style="left:${lim5}%;background:#f26d7d"></div>
          </div>
          ${memRows}
        </div>
      ` : ''}
      <div class="ag-qpt-sub" style="margin-top:6px;display:flex;justify-content:space-between">
        <span>${esc(ol.advice || '')}</span>
        <span style="opacity:.7">点击刷新</span>
      </div>
    `;
  }

  function showTooltip(pill) {
    if (!pill || !pill.isConnected) return;
    if (hideTtTimer) {
      clearTimeout(hideTtTimer);
      hideTtTimer = null;
    }
    activePill = pill;
    const tt = ensureTooltip();
    tt.innerHTML = renderTooltipHtml(latestData);
    const r = pill.getBoundingClientRect();
    const ttW = Math.min(320, window.innerWidth - 24);
    const left = Math.max(12, Math.min(r.left, window.innerWidth - ttW - 12));
    tt.style.left = left + 'px';
    tt.style.bottom = Math.max(12, window.innerHeight - r.top + 8) + 'px';
    tt.setAttribute('data-visible', '1');
  }

  function updatePillContent(pill) {
    if (!pill) return;
    const dot = pill.querySelector('.ag-qp-dot');
    const txt = pill.querySelector('.ag-qp-txt');
    if (!dot || !txt) return;
    if (!latestData || !latestData.ok) {
      dot.style.background = '#94a6ba';
      txt.textContent = '池 --';
      return;
    }
    const ol = latestData.overall_light || { level: 'green' };
    dot.style.background = levelColor(ol.level);
    const fh = latestData.five_hour || {};
    const wk = latestData.weekly || {};
    const fhTxt = fh.mode === 'idle_full' ? '满' : `${Math.round(Number(fh.remaining_pct || 0))}%`;
    const wkTxt = wk.mode === 'idle_full' ? '满' : `${Math.round(Number(wk.remaining_pct || 0))}%`;
    const me5 = Number(latestData.me_5h_pct || 0);
    const warn5 = Number(latestData.member_5h_warn_pct || 50);
    const meWarn = me5 >= warn5 ? ` · 我${Math.round(me5)}%` : '';
    txt.textContent = `5h ${fhTxt} · 周 ${wkTxt}${meWarn}`;
    if (activePill === pill) {
      const tt = document.getElementById(TT_ID);
      if (tt && tt.getAttribute('data-visible') === '1') {
        tt.innerHTML = renderTooltipHtml(latestData);
      }
    }
  }

  function createQuotaPill() {
    const pill = document.createElement('div');
    pill.className = PILL_CLS;
    pill.setAttribute(PILL_ATTR, '1');
    const dot = document.createElement('span');
    dot.className = 'ag-qp-dot';
    const txt = document.createElement('span');
    txt.className = 'ag-qp-txt';
    pill.appendChild(dot);
    pill.appendChild(txt);
    pill.addEventListener('mouseenter', () => showTooltip(pill));
    pill.addEventListener('mouseleave', () => scheduleHideTooltip());
    pill.addEventListener('click', (e) => {
      e.stopPropagation();
      if (ws && ws.readyState === 1) {
        try { ws.send('refresh'); } catch (err) {}
      } else {
        pollMgyFallback();
      }
      showTooltip(pill);
    });
    updatePillContent(pill);
    return pill;
  }

  function findMetricsAnchors() {
    const anchors = [];
    const pills = document.querySelectorAll('[data-ag-metrics-pill="1"], .ag-live-metrics-pill');
    for (let i = 0; i < pills.length; i++) {
      const p = pills[i];
      if (p && p.isConnected) anchors.push({ type: 'pill', el: p });
    }
    if (anchors.length > 0) return anchors;
    // 若用户未开启 metrics 胶囊，退回到输入框底栏左组末尾
    const boxes = document.querySelectorAll('#antigravity\\.agentSidePanelInputBox, [id="antigravity.agentSidePanelInputBox"], .agy-composer-footer');
    for (let i = 0; i < boxes.length; i++) {
      const box = boxes[i];
      const footer = box.classList && box.classList.contains('agy-composer-footer') ? box : box.querySelector('.agy-composer-footer');
      if (footer && footer.children && footer.children[0]) {
        anchors.push({ type: 'group', el: footer.children[0] });
      }
    }
    return anchors;
  }

  function syncQuotaPills() {
    if (destroyed) return;
    injectStyle();
    const anchors = findMetricsAnchors();
    const activeSet = new Set();

    for (let i = 0; i < anchors.length; i++) {
      const a = anchors[i];
      const parent = a.type === 'pill' ? a.el.parentElement : a.el;
      if (!parent || !parent.isConnected) continue;
      let qPill = null;
      const children = parent.children;
      for (let j = 0; j < children.length; j++) {
        if (children[j].getAttribute && children[j].getAttribute(PILL_ATTR) === '1') {
          qPill = children[j];
          break;
        }
      }
      if (!qPill) {
        qPill = createQuotaPill();
      }
      if (a.type === 'pill') {
        if (qPill.parentElement !== parent || qPill.previousElementSibling !== a.el) {
          a.el.after(qPill);
        }
      } else if (qPill.parentElement !== parent) {
        parent.appendChild(qPill);
      }
      updatePillContent(qPill);
      activeSet.add(qPill);
    }

    document.querySelectorAll(`[${PILL_ATTR}="1"]`).forEach((el) => {
      if (!activeSet.has(el)) el.remove();
    });
  }

  function scheduleSync() {
    if (destroyed || syncRaf) return;
    syncRaf = requestAnimationFrame(() => {
      syncRaf = 0;
      syncQuotaPills();
    });
  }

  async function pollMgyFallback() {
    if (destroyed) return;
    try {
      if (!window.location || !String(window.location.origin || '').includes('127.0.0.1:58900')) return;
      const resp = await fetch('/api/v1/cockpit/quotas', { cache: 'no-store' });
      if (!resp.ok) return;
      const j = await resp.json();
      const cur = j && j.current_account;
      if (!cur) return;
      const p5 = cur.gemini_5h ? Number(cur.gemini_5h.remaining_percent ?? (cur.gemini_5h.remaining_fraction * 100)) : null;
      const pw = cur.gemini_weekly ? Number(cur.gemini_weekly.remaining_percent ?? (cur.gemini_weekly.remaining_fraction * 100)) : null;
      if (p5 == null && pw == null) return;
      const minP = Math.min(p5 == null ? 100 : p5, pw == null ? 100 : pw);
      const lvl = minP <= 20 ? 'red' : (minP <= 50 ? 'yellow' : 'green');
      latestData = {
        ok: true,
        source: 'mgy_local',
        overall_light: { level: lvl, label: lvl === 'red' ? '红灯告急' : (lvl === 'yellow' ? '黄灯注意' : '绿灯充裕'), advice: '本机 mgy 实时水位' },
        five_hour: { remaining_pct: p5 ?? 100, mode: 'anchored', cycle_active: true, refresh_at_str: (cur.gemini_5h && cur.gemini_5h.reset_friendly) || '', light: { level: (p5 ?? 100) <= 20 ? 'red' : ((p5 ?? 100) <= 50 ? 'yellow' : 'green') } },
        weekly: { remaining_pct: pw ?? 100, mode: 'anchored', cycle_active: true, refresh_at_str: (cur.gemini_weekly && cur.gemini_weekly.reset_friendly) || '', light: { level: (pw ?? 100) <= 20 ? 'red' : ((pw ?? 100) <= 50 ? 'yellow' : 'green') } },
      };
      scheduleSync();
    } catch (e) {}
  }

  function connectWs() {
    if (destroyed) return;
    try {
      ws = new WebSocket(WS_URL);
      ws.onopen = () => {
        wsRetryMs = 3000;
      };
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg && typeof msg === 'object') {
            latestData = msg;
            scheduleSync();
          }
        } catch (e) {}
      };
      ws.onclose = () => {
        ws = null;
        if (!destroyed) {
          pollMgyFallback();
          wsRetryTimer = setTimeout(connectWs, wsRetryMs);
          wsRetryMs = Math.min(15000, wsRetryMs * 1.5);
        }
      };
      ws.onerror = () => {
        try { ws && ws.close(); } catch (e) {}
      };
    } catch (e) {
      if (!destroyed) {
        pollMgyFallback();
        wsRetryTimer = setTimeout(connectWs, wsRetryMs);
      }
    }
  }

  injectStyle();
  syncQuotaPills();
  connectWs();
  fallbackTimer = setInterval(() => {
    if (!ws || ws.readyState !== 1) pollMgyFallback();
  }, 30000);

  if (typeof MutationObserver === 'function' && document.body) {
    mo = new MutationObserver(() => scheduleSync());
    mo.observe(document.body, { childList: true, subtree: true });
  }

  const cleanup = () => {
    destroyed = true;
    if (syncRaf) cancelAnimationFrame(syncRaf);
    if (wsRetryTimer) clearTimeout(wsRetryTimer);
    if (fallbackTimer) clearInterval(fallbackTimer);
    if (hideTtTimer) clearTimeout(hideTtTimer);
    if (mo) {
      try { mo.disconnect(); } catch (e) {}
    }
    if (ws) {
      try { ws.close(); } catch (e) {}
    }
    document.querySelectorAll(`[${PILL_ATTR}="1"]`).forEach((el) => el.remove());
    const tt = document.getElementById(TT_ID);
    if (tt) tt.remove();
    const st = document.getElementById(STYLE_ID);
    if (st) st.remove();
  };

  if (ctx && typeof ctx.onCleanup === 'function') {
    ctx.onCleanup(cleanup);
  }
})(typeof ctx !== 'undefined' ? ctx : null);
