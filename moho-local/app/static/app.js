// Shared helpers: auto-refresh a page when its server state changes (draft pages while AI works).
(function () {
  const el = document.querySelector('[data-watch]');
  if (!el || localStorage.getItem('moho_tour')) return;  // 驗收導覽進行中由導覽自己決定何時重新整理
  const url = el.dataset.watch;
  let base = null;
  async function tick() {
    try {
      const r = await fetch(url, { cache: 'no-store' });
      const s = await r.json();
      const key = JSON.stringify(s);
      if (base === null) base = key;
      else if (key !== base) { location.reload(); return; }
      document.querySelectorAll('.js-busy').forEach(b => b.hidden = !s.busy);
    } catch (e) { /* server restarting */ }
    setTimeout(tick, 1500);
  }
  tick();
})();

// Auto-refresh list pages every few seconds (drafts, notifications) unless the user is typing.
(function () {
  const el = document.querySelector('[data-autorefresh]');
  if (!el || localStorage.getItem('moho_tour')) return;  // 驗收導覽進行中不自動重新整理
  setInterval(() => {
    const a = document.activeElement;
    if (a && ['INPUT', 'SELECT', 'TEXTAREA'].includes(a.tagName)) return;
    location.reload();
  }, parseInt(el.dataset.autorefresh, 10) || 4000);
})();

// ---- 需求出處：把 [04:13]、（規格書 12.3）這類引用變成小標籤，可以整頁隱藏 ----
(function () {
  const RE = /(\[\d{2}:\d{2}(?:[–-]\d{2}:\d{2})?\](?:、\[\d{2}:\d{2}(?:[–-]\d{2}:\d{2})?\])*|[（(]規格書[^）)]{1,24}[）)])/g;
  const root = document.querySelector('main');
  if (root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: n => (n.parentElement.closest('textarea,pre,script,style,option,.cite,input') ? NodeFilter.FILTER_REJECT
        : RE.test(n.nodeValue) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP)
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(n => {
      const frag = document.createDocumentFragment();
      let last = 0; const s = n.nodeValue; RE.lastIndex = 0; let m;
      while ((m = RE.exec(s))) {
        frag.appendChild(document.createTextNode(s.slice(last, m.index)));
        const sp = document.createElement('span'); sp.className = 'cite';
        sp.textContent = m[0].replace(/^[（(]|[）)]$/g, '');
        sp.title = m[0].startsWith('[') ? '訪談逐字稿的時間點' : '規格書章節';
        frag.appendChild(sp); last = m.index + m[0].length;
      }
      frag.appendChild(document.createTextNode(s.slice(last)));
      n.replaceWith(frag);
    });
  }
  const box = document.getElementById('citetoggle');
  const on = localStorage.getItem('moho_cite') !== '0';
  document.documentElement.classList.toggle('nocite', !on);
  if (box) {
    box.checked = on;
    box.addEventListener('change', () => {
      localStorage.setItem('moho_cite', box.checked ? '1' : '0');
      document.documentElement.classList.toggle('nocite', !box.checked);
    });
  }
})();

// ---- 找功能：用店裡的說法找到對應的頁面 ----
(function () {
  const input = document.getElementById('finder');
  const list = document.getElementById('finderlist');
  if (!input) return;
  const F = [
    ['/today', '今日待辦', '今天要做的事，依開店前、收貨、打烊排好', '今天 待辦 首頁 開始 要做什麼'],
    ['/morning', '晨報', '每天開店前的 Email 與 LINE 摘要、預警明細', '晨報 早上 8點 信 email 預警 明細 line 何太太 綁定'],
    ['/drafts', '訂單草稿', 'LINE、語音、表單進來的訂單，核准後才成立', '訂單 接單 line 草稿 核准 確認 客戶 下單 錯字 語音'],
    ['/orders', '訂單與改期', '已成立的批發訂單、改交貨日', '訂單 改期 改日期 交貨日 延後 善緣'],
    ['/reschedules', '改期申請', '客戶從表單或 LINE 申請改期，核准才生效', '改期 申請 核准 交期'],
    ['/pickups', '今日取貨', '批發客戶來拿或送貨，只標例外（沒來拿、拿一部分）', '取貨 送貨 沒來拿 未取 部分 寄放'],
    ['/replenish', '補貨建議', '今天該叫什麼、叫幾箱、為什麼；下載 Excel', '叫貨 補貨 訂貨 要叫什麼 幾箱 excel 建議 最晚 下單'],
    ['/purchasing', '採購單・到貨・延誤', '採購單核准寄出、到貨登記、逾期與延誤、前置天數', '採購 採購單 寄信 供應商 到貨 收貨 登記 在途 逾期 延誤 晚到 前置'],
    ['/freezer', '冷凍庫', '未來兩週每天幾箱、會不會超過 90 箱、叫哪家晚點送', '冷凍庫 滿 爆 塞不下 90箱 延後 晚點送 容量'],
    ['/inventory', '每日庫存', '每個品項的期初、進出、期末', '庫存 剩多少 盤點 期末 數量'],
    ['/future', '未來庫存表', '未來每天預計剩多少、哪天會斷貨', '未來 預測 斷貨 賣光 缺貨'],
    ['/expiry', '效期與即期', '快到期、過期的批次；降價、送善緣、報廢', '效期 即期 過期 快壞 報廢 降價 送善緣 到期日 先進先出'],
    ['/consign', '寄售糕粿', '巧洋寄放的糕粿：拜拜日要進多少、退回多少', '糕粿 寄售 巧洋 拜拜 壽桃 發糕 紅龜粿 退回'],
    ['/close', '打烊作業', '上傳 POS、確認取貨、處理即期，一次完成', '打烊 關店 pos 上傳 收銀 結帳'],
    ['/pos', 'POS 匯入紀錄', '重複匯出、退貨、夜市大量採購', 'pos 重複 退貨 大量 夜市 攤販 匯入'],
    ['/reports', '報表', '日報、週報（賣得好／賣不動）、損失、寄售', '報表 週報 日報 賣得好 賣不動 損失 統計'],
    ['/forecast', '需求預估', '28 天日均、剔除哪些日子、節日係數', '日均 一天賣多少 28天 預估 剔除 拜拜 節日'],
    ['/rules', '規則說明', '每條規則的白話說明，可以代入品項試算', '規則 為什麼 說明 算法 怎麼算 安全量'],
    ['/settings', '店家設定', '節日倍數、即期門檻、安全量天數、冷凍庫容量、晨報時間', '設定 倍數 係數 節日 即期門檻 安全量 容量 信箱'],
    ['/pos/imports', 'POS 匯入紀錄', '每天匯入了哪些 POS 檔、成功與否、失敗原因', 'POS CSV 匯入 失敗 資料夾 收銀 銷售'],
    ['/connect', '連線設定（LINE・Email）', 'LINE 官方帳號金鑰、Gmail 寄信、測試信箱', 'LINE key 金鑰 token secret webhook Gmail email 信箱 寄信 綁定'],
    ['/customers', '客戶與 LINE 好友', '批發客戶、慣用供應商、LINE 好友綁定', '客戶 慣用 供應商 送貨 自取 LINE 好友 綁定'],
    ['/typos', '常見錯字', '所有客戶共用的錯字表與修正建議，給 AI 參考', '寫法 錯字 修正 建議 對應'],
    ['/items', '品項主檔', '54 個品項、供應商、箱入數、單價', '品項 主檔 商品 箱入 單價 供應商'],
    ['/notifications', '通知中心', '需要處理的事件，處理完自動結案', '通知 提醒 鈴鐺 事件'],
    ['/outbox', '寄件匣（測試信箱）', '系統寄出的信與 LINE 推播', '寄件 信件 email 附件 測試信箱'],
    ['/sim', 'LINE 模擬器', '扮演批發客戶傳訊息、語音、按確認按鈕', 'line 模擬 客戶 傳訊息 語音 聊天'],
    ['/form', '手機表單', '客戶從圖文選單開的下單表單', '表單 圖文選單 rich menu 手機 下單'],
    ['/tour', '驗收導覽', '自動操作示範：每一步要完成什麼、對應哪段訪談', '驗收 導覽 示範 教學 自動 需求'],
    ['/audit', '操作紀錄', '誰在什麼時候改了什麼', '紀錄 稽核 audit 誰改的'],
    ['/dev', '開發者面板', '系統日期、AI 提供者、備份與還原', '開發 日期 重置 備份 還原 ai'],
  ];
  let sel = 0, shown = [];
  function draw() {
    const t = input.value.trim().toLowerCase().replace(/\s+/g, '');
    shown = F.map(f => {
      const hay = (f[1] + f[2] + ' ' + f[3]).toLowerCase();
      let score = 0;
      if (!t) score = 1;
      else if (f[1].toLowerCase().includes(t)) score = 3;
      else if (f[3].toLowerCase().split(' ').some(k => k && (k.includes(t) || t.includes(k)))) score = 2;
      else if ([...t].filter(ch => hay.includes(ch)).length >= Math.ceil(t.length * 0.75)) score = 1;
      return [score, f];
    }).filter(x => x[0] > 0).sort((a, b) => b[0] - a[0]).map(x => x[1]);
    sel = 0;
    list.innerHTML = shown.length ? shown.map((f, i) => `<a href="${f[0]}" class="${i === sel ? 'sel' : ''}">${f[1]}<small>${f[2]}</small></a>`).join('')
      : '<div class="none">找不到。試試「叫貨」「到貨」「冷凍庫」「過期」。</div>';
    list.hidden = false;
  }
  input.addEventListener('focus', draw);
  input.addEventListener('input', draw);
  input.addEventListener('keydown', e => {
    const as = list.querySelectorAll('a');
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault(); if (!as.length) return;
      as[sel].classList.remove('sel'); sel = (sel + (e.key === 'ArrowDown' ? 1 : as.length - 1)) % as.length; as[sel].classList.add('sel');
    } else if (e.key === 'Enter' && as[sel]) { location.href = as[sel].getAttribute('href'); }
    else if (e.key === 'Escape') { list.hidden = true; input.blur(); }
  });
  document.addEventListener('click', e => { if (!e.target.closest('.finder')) list.hidden = true; });
  document.addEventListener('keydown', e => {
    if (e.key === '/' && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) { e.preventDefault(); input.focus(); }
  });
})();
