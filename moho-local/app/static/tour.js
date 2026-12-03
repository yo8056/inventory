// 驗收導覽引擎：照 /tour/data.json 的情境，在真的網頁上點、填、選、檢查畫面。
// 狀態存在 localStorage，換頁後接著跑下一步；中間下方的彈窗說明現在在做什麼。
(function () {
  if (window.top !== window.self) return;            // 雙視窗裡的 iframe 不跑
  const KEY = 'moho_tour', DKEY = 'moho_tour_data';
  const SPEED = { slow: 1.7, normal: 1, fast: 0.45, test: 0.02 };
  const load = () => { try { return JSON.parse(localStorage.getItem(KEY)); } catch (e) { return null; } };
  const save = s => localStorage.setItem(KEY, JSON.stringify(s));
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  let DATA = null, panel = null, ring = null, cursor = null, target = null, waiter = null, leaving = false, busy = false, cur = null;
  addEventListener('beforeunload', () => { leaving = true; });

  async function data() {
    if (DATA) return DATA;
    const c = sessionStorage.getItem(DKEY);
    if (c) { DATA = JSON.parse(c); return DATA; }
    DATA = await (await fetch('/tour/data.json', { cache: 'no-store' })).json();
    sessionStorage.setItem(DKEY, JSON.stringify(DATA));
    return DATA;
  }
  const scen = (st) => DATA.scenarios.find(s => s.id === st.queue[st.qi]);
  const factor = (st) => SPEED[st.speed] ?? 1;

  // ---------------------------------------------------------------- 開始／結束
  async function prepare(ai) {
    const fd = new FormData(); fd.append('ai', ai || 'mock');
    await fetch('/tour/prepare', { method: 'POST', body: fd });
  }
  window.mohoTour = {
    async start(ids, opts) {
      sessionStorage.removeItem(DKEY);
      const st = { queue: ids, qi: 0, i: 0, playing: opts.auto === true, hist: [], view: null, autoskip: !!opts.autoskip, speed: opts.speed || 'normal', ai: opts.ai || 'mock',
                   res: {}, startedAt: Date.now() };
      await prepare(st.ai);
      save(st);
      await boot();
    },
    async end(toTour) {
      localStorage.removeItem(KEY);
      await fetch('/tour/end', { method: 'POST' });
      location.href = toTour ? '/tour' : '/today';
    },
    state: load,
  };

  // ---------------------------------------------------------------- 彈窗
  function el(tag, cls, html) { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; }
  const hasText = h => Array.isArray(h) ? h.join('」＋「') : h;
  const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  function ensureUi() {
    if (panel) return;
    document.body.classList.add('touring');
    panel = el('div', 'tourpanel'); panel.id = 'tourpanel';
    ring = el('div', 'tourring'); ring.hidden = true;
    cursor = el('div', 'tourcursor', '<svg width="22" height="22" viewBox="0 0 24 24"><path d="M4 2l16 9-7 2-3 7z" fill="#fff" stroke="#1d2b28" stroke-width="1.6" stroke-linejoin="round"/></svg>');
    cursor.style.left = (innerWidth / 2) + 'px'; cursor.style.top = (innerHeight - 260) + 'px';
    document.body.append(ring, cursor, panel);
    const follow = () => {
      if (target && !document.contains(target) && cur) target = find1(cur);
      if (target && document.contains(target)) {
        const r = target.getBoundingClientRect();
        Object.assign(ring.style, { left: (r.left - 6) + 'px', top: (r.top - 6) + 'px', width: (r.width + 12) + 'px', height: (r.height + 12) + 'px' });
        ring.hidden = false;
      } else ring.hidden = true;
      requestAnimationFrame(follow);
    };
    follow();
  }

  function reqHtml(ids) {
    return ids.map((id, k) => {
      const r = DATA.reqs[id]; if (!r) return '';
      return `<div class="tp-req ${k ? 'more' : ''}"><span class="tp-rid">${id}</span><span class="tp-ts">[${r.ts}]</span>
        <span class="tp-need">${esc(r.need)}</span>${k === 0 ? `<div class="tp-quote">「${esc(r.quote)}」</div>` : ''}</div>`;
    }).join('');
  }

  function verb(s) {
    if (s.do === 'go') return `前往 ${s.url}`;
    if (s.do === 'click') return `點「${hasText(s.has) || label(s)}」`;
    if (s.do === 'fill') return s.val ? `填入「${s.val}」` : '填入畫面上的值';
    if (s.do === 'select') return `選「${s.val}」`;
    if (s.do === 'see' || s.do === 'say') return s.has ? `檢查畫面上有「${hasText(s.has)}」` : '檢查畫面';
    return '';
  }
  function label(s) { const t = find1(s); return t ? (t.innerText || t.value || '').trim().slice(0, 18) : '按鈕'; }

  function draw(st, s, status, kind, idx) {
    if (idx == null) idx = st.i;
    ensureUi();
    const sc = scen(st), n = sc.steps.length, q = st.queue.length;
    panel.className = 'tourpanel' + (kind ? ' ' + kind : '');
    panel.innerHTML = `
      <div class="tp-head">
        <span class="tp-sc">情境 ${st.qi + 1}/${q}・${esc(sc.title)}</span>
        <span class="tp-no">第 ${Math.min(idx + 1, n)} / ${n} 步${st.view != null ? '（回顧）' : ''}</span>
        <div class="tp-bar"><i style="width:${(idx / n * 100).toFixed(1)}%"></i></div>
      </div>
      ${s ? `<div class="tp-grid">
        <div class="tp-k">🎯 現在要完成</div><div class="tp-v tp-f">${esc(s.f)}</div>
        <div class="tp-k">📌 滿足的需求</div><div class="tp-v">${reqHtml(s.r)}</div>
        <div class="tp-k">👀 接下來看</div><div class="tp-v">${esc(s.n)}</div>
      </div>` : ''}
      <div class="tp-status">${status || ''}</div>
      <div class="tp-ctl">
        <button data-a="prev" ${prevOk(st) ? '' : 'disabled'} title="鍵盤 ←">← 上一步</button>
        <button data-a="next" class="${st.playing ? '' : 'main'}" title="鍵盤 →">下一步 →</button>
        <button data-a="toggle">${st.playing ? '⏸ 暫停' : '▶ 自動播放'}</button>
        <span class="tp-sp"></span>
        <button data-a="exit">結束導覽</button>
      </div>`;
    panel.querySelectorAll('[data-a]').forEach(b => {
      const a = b.dataset.a;
      b.onclick = () => control(a);
    });
  }

  const here = () => location.pathname + location.search;
  const prevOk = st => (st.view != null ? st.view : (st.hist || []).length - 1) > 0;

  // ---- 上一步：回顧已經做過的步驟（只看、不重做），下一步一路回到目前這一步 ----
  function showReview() {
    const st = load(); const h = st.hist[st.view];
    if (h.url !== here()) { location.href = h.url; return; }
    const s = scen(st).steps[h.i];
    target = s.sel ? find1(s) : null; cur = s;
    if (target) target.scrollIntoView({ block: 'center', behavior: 'smooth' });
    draw(st, s, '<span class="tp-review">↺ 回顧：這一步已經做過，不會再做一次。按「下一步」往前。</span>', 'review', h.i);
  }
  function backToLive(st) {
    st.view = null; save(st);
    const live = st.hist[st.hist.length - 1];
    if (live && live.url !== here()) { location.href = live.url; return; }
    run();
  }

  function control(a) {
    const st = load(); if (!st) return;
    if (a === 'prev') {
      if (!prevOk(st)) return;
      st.playing = false;
      st.view = (st.view != null ? st.view : st.hist.length - 1) - 1; save(st);
      if (waiter) waiter('review');
      showReview(); return;
    }
    if (st.view != null && (a === 'next' || a === 'toggle')) {
      if (a === 'toggle') st.playing = true;
      if (a === 'next' && st.view + 1 < st.hist.length - 1) { st.view++; save(st); showReview(); return; }
      backToLive(st); return;
    }
    if (a === 'toggle') { st.playing = !st.playing; save(st); if (waiter) waiter('go'); else draw(st, scen(st).steps[st.i], '', ''); if (st.playing && !busy) run(); }
    if (a === 'next') { if (waiter) waiter('go'); else if (!busy) run(true); }
    if (a === 'exit') { if (confirm('結束導覽並回到正式資料？（示範資料不會寫入正式資料）')) window.mohoTour.end(true); }
    if (a === 'retry') { if (waiter) waiter('retry'); }
    if (a === 'skip') { if (waiter) waiter('skip'); }
    if (a === 'nextsc') nextScenario();
    if (a === 'tourpage') window.mohoTour.end(true);
    if (a === 'stay') { localStorage.removeItem(KEY); panel.remove(); ring.remove(); cursor.remove(); document.body.classList.remove('touring'); }
  }

  // 等使用者按「下一步」（一步一步模式），或自動播放的停留時間
  function hold(ms, st) {
    return new Promise(res => {
      let t = null;
      waiter = (why) => { clearTimeout(t); waiter = null; res(why || 'go'); };
      if (st.playing) t = setTimeout(() => waiter && waiter('go'), ms);
    });
  }

  // ---------------------------------------------------------------- 找元素
  const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length) && getComputedStyle(e).visibility !== 'hidden';
  const norm = s => (s || '').replace(/\s+/g, '');
  function find1(s) {
    if (!s.sel) return null;
    let list = [];
    try { list = [...document.querySelectorAll(s.sel)]; } catch (e) { return null; }
    const wants = (Array.isArray(s.has) ? s.has : [s.has]).filter(Boolean).map(norm);
    return list.find(e => vis(e) && wants.every(w => norm(e.innerText || e.value || e.textContent).includes(w))) || null;
  }
  async function findWait(s, ms) {
    const end = Date.now() + ms;
    for (;;) {
      const e = find1(s);
      if (e) return e;
      if (Date.now() > end) return null;
      await sleep(250);
    }
  }

  async function point(e, st) {
    target = e;
    e.scrollIntoView({ block: 'center', inline: 'nearest', behavior: st.speed === 'test' ? 'auto' : 'smooth' });
    await sleep(st.speed === 'test' ? 30 : 450);
    const r = e.getBoundingClientRect();
    cursor.style.transitionDuration = (st.speed === 'test' ? 0 : 0.6 * factor(st)) + 's';
    cursor.style.left = (r.left + Math.min(r.width / 2, 40)) + 'px';
    cursor.style.top = (r.top + r.height / 2) + 'px';
    await sleep(st.speed === 'test' ? 10 : 650 * factor(st));
  }

  function isNav(s, e) {
    if (s.nav === true || s.nav === false) return s.nav;
    if (e.matches('[onclick*="location"]')) return true;
    const a = e.closest('a[href]');
    if (a) { const h = a.getAttribute('href'); return !!h && !h.startsWith('#') && !a.hasAttribute('download'); }
    const f = e.closest('form');
    if (f && (e.type === 'submit' || (e.tagName === 'BUTTON' && !e.getAttribute('type')))) return !f.classList.contains('js-post') && f.id !== 'sendform';
    return false;
  }

  function record(st, ok, msg) {
    const sid = st.queue[st.qi];
    st.res[sid] = st.res[sid] || { pass: 0, fail: [] };
    if (ok) st.res[sid].pass++; else st.res[sid].fail.push({ i: st.i, msg });
  }

  // ---------------------------------------------------------------- 執行一步
  async function run(manualNext) {
    if (busy) return;
    busy = true;
    try { await step(manualNext); } finally { busy = false; }
  }

  async function step(manualNext) {
    let st = load(); if (!st) return;
    const sc = scen(st);
    if (!sc) return finishAll(st);
    const s = sc.steps[st.i];
    if (!s) return finishScenario(st);
    st.hist = st.hist || [];
    const lastH = st.hist[st.hist.length - 1];
    if (!lastH || lastH.i !== st.i) { st.hist.push({ i: st.i, url: here() }); save(st); }
    else if (lastH.url !== here()) { lastH.url = here(); save(st); }
    const f = factor(st);
    target = null;
    draw(st, s, `<span class="tp-doing">▶ ${esc(verb(s))}</span>`, '');
    const dwell = Math.min(Math.max(1600 + ((s.f || '').length + (s.n || '').length) * 32, 2200), 6500) * f;

    if (s.do === 'go') {
      if (!manualNext) { const why = await hold(dwell, st); if (why === 'skip' || why === 'review') return; }
      st = load(); st.i++; save(st);
      const u = new URL(s.url, location.href);
      if (u.pathname + u.search === location.pathname + location.search) {
        if (u.hash) { location.hash = u.hash; const h = document.querySelector(u.hash); if (h) h.scrollIntoView({ block: 'start' }); }
        return step();   // 已經在這一頁
      }
      location.href = s.url;
      return;
    }

    cur = s;
    let e = await findWait(s, s.wait ? Math.min(s.wait, 4000) : (s.do === 'see' || s.do === 'say' ? 5000 : 4000));
    if (!e) {
      // 可能是背景工作（AI 整理）還沒好：重新整理頁面再找；有 wait 的步驟多等幾次
      st = load(); st.reload = (st.reload || 0) + 1; save(st);
      if (st.reload <= (s.wait ? Math.ceil(s.wait / 4000) + 2 : 1)) { location.reload(); return; }
    }
    st = load(); if (st.reload) { delete st.reload; save(st); }
    if (!e) {
      const msg = `找不到 ${s.sel}${s.has ? `（含「${hasText(s.has)}」）` : ''}`;
      draw(st, s, `<span class="tp-bad">✗ 驗收未通過：${esc(msg)}</span>
        <button data-a2="retry">重試</button> <button data-a2="skip">跳過這步</button>`, 'fail');
      panel.querySelectorAll('[data-a2]').forEach(b => b.onclick = () => control(b.dataset.a2));
      const was = st.playing;
      const why = await new Promise(res => { waiter = (w) => { waiter = null; res(w); }; if (st.speed === 'test' || st.autoskip) setTimeout(() => waiter && waiter('skip'), 50); });
      st = load();
      if (why === 'review') return;
      if (why === 'retry') { save(st); return step(); }
      record(st, false, msg); st.i++; st.playing = was; save(st);
      return step();
    }

    await point(e, st);
    if (s.do === 'see' || s.do === 'say') {
      draw(st, s, `<span class="tp-ok">✓ 驗收通過：${s.has ? `畫面上看到「${esc(hasText(s.has))}」` : '畫面已顯示'}</span>`, 'pass');
      record(st, true); save(st);
      if (!manualNext) { const why = await hold(dwell, st); if (why === 'skip' || why === 'review') return; }
      st = load(); st.i++; save(st);
      return step();
    }

    if (!manualNext && !st.playing) { draw(st, s, `<span class="tp-doing">▶ 準備${esc(verb(s))}（按「下一步」執行）</span>`, ''); if (await hold(0, st) === 'review') return; }
    else if (!manualNext) await sleep(Math.min(dwell, 3800 * f));

    if (!document.contains(e)) e = find1(s) || e;   // 頁面局部更新後重新找
    if (s.do === 'fill') {
      let v = s.val;
      if ((v == null || v === '') && s.frm) { const src = document.querySelector(s.frm); v = src ? src.innerText.trim() : ''; }
      e.focus();
      if (['date', 'number', 'time'].includes(e.type) || st.speed === 'test') { e.value = v; e.dispatchEvent(new Event('input', { bubbles: true })); }
      else {
        e.value = '';
        for (const ch of String(v)) { e.value += ch; e.dispatchEvent(new Event('input', { bubbles: true })); await sleep(45 * f); }
      }
      e.dispatchEvent(new Event('change', { bubbles: true }));
      st = load(); record(st, true); st.i++; save(st);
      await sleep(250 * f);
      return step();
    }
    if (s.do === 'select') {
      const opt = [...e.options].find(o => o.value === s.val) || [...e.options].find(o => o.text.includes(s.val));
      if (!opt) { st = load(); record(st, false, `下拉選單沒有「${s.val}」`); st.i++; save(st); return step(); }
      const nav = s.nav === true;
      st = load(); record(st, true); st.i++; save(st);
      e.value = opt.value; e.dispatchEvent(new Event('change', { bubbles: true }));
      if (nav) return;
      await sleep(250 * f);
      return step();
    }
    if (s.do === 'click') {
      const nav = isNav(s, e);
      st = load(); record(st, true); st.i++; save(st);
      cursor.classList.add('press'); setTimeout(() => cursor && cursor.classList.remove('press'), 250);
      e.click();
      if (nav) {
        // 換頁中；若表單沒有送出（例如必填沒填），6 秒後在原頁繼續並記錄
        setTimeout(() => { if (!leaving) { const x = load(); if (x) { x.res[x.queue[x.qi]].pass--; record(x, false, '點了沒有換頁'); save(x); run(); } } }, 6000);
        return;
      }
      await sleep(Math.max(700 * f, 120));
      return step();
    }
  }

  // ---------------------------------------------------------------- 情境結束
  function finishScenario(st) {
    const sc = scen(st), r = st.res[sc.id] || { pass: 0, fail: [] };
    const ok = !r.fail.length, more = st.qi + 1 < st.queue.length;
    const last = JSON.parse(localStorage.getItem('moho_tour_last') || '{}');
    last[sc.id] = { pass: r.pass, fail: r.fail.length, at: Date.now() };
    localStorage.setItem('moho_tour_last', JSON.stringify(last));
    target = null;
    draw(st, null, `<div class="tp-done ${ok ? '' : 'bad'}">${ok ? '✓' : '✗'} 情境完成：${r.pass} 項通過${r.fail.length ? `、${r.fail.length} 項未通過` : ''}。
      涵蓋需求 ${sc.reqs.length} 條：${sc.reqs.join('、')}</div>
      ${r.fail.map(x => `<div class="tp-bad small">第 ${x.i + 1} 步：${esc(x.msg)}</div>`).join('')}
      <div class="tp-end">${more ? '<button data-a2="nextsc" class="main">下一個情境 →</button>' : ''}
        <button data-a2="tourpage">回到驗收導覽</button> <button data-a2="stay">留在這裡自己操作</button></div>`, ok ? 'pass' : 'fail');
    panel.querySelectorAll('[data-a2]').forEach(b => b.onclick = () => control(b.dataset.a2));
    const bar = panel.querySelector('.tp-bar i'); if (bar) bar.style.width = '100%';
    if (more && st.playing) setTimeout(() => { const x = load(); if (x && x.qi === st.qi && x.playing) nextScenario(); }, st.speed === 'test' ? 50 : 4000);
    if (!more) { st.done = true; save(st); }
  }
  async function nextScenario() {
    const st = load(); if (!st) return;
    st.qi++; st.i = 0; st.hist = []; st.view = null; save(st);
    draw(st, null, '<span class="tp-doing">準備乾淨的示範資料…</span>', '');
    await prepare(st.ai);
    const first = scen(st).steps[0];
    if (first && first.do === 'go') { location.href = first.url; return; }   // 先離開舊頁面，再在新頁面說明第一步
    run();
  }
  function finishAll(st) { st.done = true; save(st); }

  async function boot() {
    const st = load(); if (!st) return;
    await data();
    ensureUi();
    if (st.done) { finishScenario(st); return; }
    if (st.view != null) { showReview(); return; }
    run();
  }
  addEventListener('keydown', e => {
    if (!load() || ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;
    if (e.key === 'ArrowRight') { e.preventDefault(); control('next'); }
    if (e.key === 'ArrowLeft') { e.preventDefault(); control('prev'); }
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();
