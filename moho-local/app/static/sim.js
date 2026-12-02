// LINE simulator: polling chat, sending text/sticker/voice, pressing postback buttons.
(function () {
  const phone = document.querySelector('.phone');
  const cid = phone.dataset.cid;
  const chat = document.getElementById('chat');
  const statusEl = document.getElementById('simstatus');
  let lastHtml = '';

  async function refresh(scroll) {
    const r = await fetch(chat.dataset.src, { cache: 'no-store' });
    const html = await r.text();
    if (html !== lastHtml) {
      const atBottom = chat.scrollTop + chat.clientHeight >= chat.scrollHeight - 40;
      chat.innerHTML = html;
      lastHtml = html;
      if (scroll || atBottom) chat.scrollTop = chat.scrollHeight;
    }
    const inner = chat.querySelector('.chat-inner');
    const st = inner ? inner.dataset.status : '';
    statusEl.textContent = st;
    statusEl.classList.toggle('on', !!st);
  }
  window.simRefresh = refresh;

  async function post(url, data) {
    const fd = new FormData();
    Object.entries(data).forEach(([k, v]) => fd.append(k, v));
    const r = await fetch(url, { method: 'POST', body: fd });
    return r.json().catch(() => ({}));
  }

  document.getElementById('sendform').addEventListener('submit', async (e) => {
    e.preventDefault();
    const input = document.getElementById('textinput');
    const text = input.value.trim();
    if (!text) return;
    input.value = '';
    await post('/sim/send', { c: cid, text });
    refresh(true);
  });

  document.getElementById('stickerbtn').addEventListener('click', async () => {
    await post('/sim/send', { c: cid, text: '[貼圖]' });
    refresh(true);
  });

  chat.addEventListener('click', async (e) => {
    const b = e.target.closest('button.pb');
    if (!b) return;
    b.disabled = true;
    await post('/sim/postback', { c: cid, token: b.dataset.token });
    refresh(true);
  });

  // ---- voice ----
  const box = document.getElementById('voicebox');
  const recBtn = document.getElementById('recbtn');
  const recState = document.getElementById('recstate');
  let recorder = null, chunks = [], blob = null;
  document.getElementById('voicebtn').addEventListener('click', () => { box.hidden = !box.hidden; });
  document.getElementById('voicecancel').addEventListener('click', () => { box.hidden = true; blob = null; recState.textContent = ''; });
  document.getElementById('audiofile').addEventListener('change', (e) => {
    blob = e.target.files[0] || null;
    recState.textContent = blob ? `已選擇：${blob.name}` : '';
  });
  recBtn.addEventListener('click', async () => {
    if (recorder && recorder.state === 'recording') { recorder.stop(); return; }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      recorder = new MediaRecorder(stream);
      chunks = [];
      recorder.ondataavailable = (ev) => chunks.push(ev.data);
      recorder.onstop = () => {
        blob = new Blob(chunks, { type: recorder.mimeType || 'audio/webm' });
        stream.getTracks().forEach(t => t.stop());
        recBtn.textContent = '● 重新錄音';
        recState.textContent = `已錄好 ${(blob.size / 1024).toFixed(0)} KB`;
      };
      recorder.start();
      recBtn.textContent = '■ 停止';
      recState.textContent = '錄音中…';
    } catch (err) {
      recState.textContent = '無法使用麥克風：' + err.message;
    }
  });
  document.getElementById('voicesend').addEventListener('click', async () => {
    const manual = document.getElementById('manualtext').value.trim();
    const fd = new FormData();
    fd.append('c', cid);
    fd.append('manual', manual);
    if (blob) fd.append('audio', blob, blob.name || 'voice.webm');
    const r = await fetch('/sim/voice', { method: 'POST', body: fd });
    if (!r.ok) { const j = await r.json(); recState.textContent = j.error || '送出失敗'; return; }
    box.hidden = true; blob = null; recState.textContent = '';
    document.getElementById('manualtext').value = '';
    refresh(true);
  });

  document.querySelectorAll('form.js-post').forEach(f => f.addEventListener('submit', async (e) => {
    e.preventDefault();
    await fetch(f.action, { method: 'POST', body: new FormData(f) });
    refresh(true);
  }));

  refresh(true);
  setInterval(() => refresh(false), 1500);
})();
