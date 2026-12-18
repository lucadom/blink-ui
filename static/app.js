const $ = (sel) => document.querySelector(sel);
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

const state = { view: 'cameras', overview: null, clips: [], selected: new Set(), current: null };

// ---------- utilità ----------

async function api(path, body) {
  const res = await fetch(path, body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  const isAuthCall = ['/api/login', '/api/2fa', '/api/unlock'].includes(path);
  if (res.status === 401 && data.locked) {
    showLogin('unlock');
    throw new Error('Sessione scaduta: inserisci la password dell\'app.');
  }
  if (res.status === 401 && !isAuthCall) {
    showLogin('login');
    throw new Error('Sessione Blink scaduta: accedi di nuovo.');
  }
  if (!res.ok) throw new Error(data.error || `Errore ${res.status}`);
  return data;
}

let toastTimer;
function toast(message, isError = false) {
  const t = $('#toast');
  t.textContent = message;
  t.className = isError ? 'error' : '';
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), isError ? 7000 : 3000);
}

/** Esegue un'azione disabilitando il pulsante e mostrando gli errori. */
async function run(button, action) {
  const label = button?.textContent;
  if (button) { button.disabled = true; button.textContent = '…'; }
  try {
    await action();
  } catch (err) {
    toast(err.message, true);
  } finally {
    if (button) { button.disabled = false; button.textContent = label; }
  }
}

const fmtDate = (iso) => iso
  ? new Date(iso).toLocaleString('it-IT', { dateStyle: 'medium', timeStyle: 'medium' })
  : '';

// ---------- accesso ----------

/** mode: 'unlock' (password dell'app), 'login' (account Blink) o 'twofa' (codice Blink). */
function showLogin(mode = 'login') {
  if (player.open) player.close();
  $('#topbar').hidden = true;
  for (const v of ['cameras', 'clips']) $(`#view-${v}`).hidden = true;
  $('#view-login').hidden = false;
  for (const m of ['unlock', 'login', 'twofa']) $(`#${m}-form`).hidden = m !== mode;
  $(`#${mode}-form input`).focus();
}

async function loadStatus() {
  const status = await api('/api/status');
  $('#demo-badge').hidden = !status.demo;
  $('#lock').hidden = !status.protected;
  afterAuth(status);
}

function showApp() {
  $('#view-login').hidden = true;
  $('#topbar').hidden = false;
  setView(state.view);
}

async function afterAuth(result) {
  if (result.locked) showLogin('unlock');
  else if (result.state === 'ready') showApp();
  else showLogin(result.state === 'need_2fa' ? 'twofa' : 'login');
}

$('#unlock-form').addEventListener('submit', (e) => {
  e.preventDefault();
  run(e.target.querySelector('button'), async () => {
    await api('/api/unlock', { password: e.target.password.value });
    e.target.password.value = '';
    await loadStatus();
  });
});

$('#lock').addEventListener('click', (e) => run(e.target, async () => {
  await api('/api/lock', {});
  showLogin('unlock');
}));

$('#login-form').addEventListener('submit', (e) => {
  e.preventDefault();
  const form = new FormData(e.target);
  run(e.target.querySelector('button'), async () => {
    afterAuth(await api('/api/login', { email: form.get('email'), password: form.get('password') }));
    e.target.password.value = '';
  });
});

$('#twofa-form').addEventListener('submit', (e) => {
  e.preventDefault();
  run(e.target.querySelector('button.primary'), async () => {
    afterAuth(await api('/api/2fa', { code: e.target.code.value }));
    e.target.code.value = '';
  });
});

$('#twofa-back').addEventListener('click', () => showLogin('login'));
$('#logout').addEventListener('click', (e) => run(e.target, async () => {
  if (!confirm('Scollegare l\'account Blink da questo server? Per ricollegarlo serviranno di nuovo password e codice di verifica.')) return;
  await api('/api/logout', {});
  showLogin('login');
}));

// ---------- navigazione ----------

function setView(view) {
  state.view = view;
  for (const tab of document.querySelectorAll('.tab')) tab.classList.toggle('active', tab.dataset.view === view);
  $('#view-cameras').hidden = view !== 'cameras';
  $('#view-clips').hidden = view !== 'clips';
  if (view === 'cameras') loadCameras(false);
  else loadClips();
}
for (const tab of document.querySelectorAll('.tab')) tab.addEventListener('click', () => setView(tab.dataset.view));

// ---------- telecamere ----------

async function loadCameras(refresh) {
  try {
    state.overview = await api(`/api/overview?refresh=${refresh}`);
    renderCameras();
    renderCameraFilter();
  } catch (err) {
    toast(err.message, true);
  }
}

function renderCameras() {
  const { networks, cameras } = state.overview;
  const root = $('#networks');
  root.replaceChildren();
  if (!cameras.length) root.append(el('div', { className: 'empty', textContent: 'Nessuna telecamera trovata.' }));

  for (const net of networks) {
    const cams = cameras.filter((c) => c.network_id === net.id);
    if (!cams.length) continue;
    const armBtn = el('button', { textContent: net.armed ? 'Disattiva' : 'Attiva' });
    armBtn.addEventListener('click', () => run(armBtn, async () => {
      await api(`/api/networks/${net.id}/arm`, { enabled: !net.armed });
      await loadCameras(false);
    }));
    root.append(el('div', { className: 'network' },
      el('div', { className: 'network-head' },
        el('h3', { textContent: net.name }),
        el('span', { className: `pill ${net.armed ? 'on' : ''}`, textContent: net.armed ? 'Attivato' : 'Disattivato' }),
        armBtn),
      el('div', { className: 'grid' }, ...cams.map(cameraCard))));
  }
}

function cameraCard(cam) {
  const img = el('img', { alt: `Anteprima ${cam.name}`, src: `/api/cameras/${cam.id}/thumbnail?k=${cam.thumb_key}` });
  const thumb = el('button', { className: 'thumb', title: 'Guarda in diretta' }, img,
    el('span', { className: 'play', textContent: '▶ Diretta' }));
  thumb.addEventListener('click', () => openLive(cam));

  const snap = el('button', { textContent: 'Aggiorna foto' });
  snap.addEventListener('click', () => run(snap, async () => {
    await api(`/api/cameras/${cam.id}/snapshot`, {});
    await loadCameras(false);
    toast('Foto aggiornata.');
  }));

  const motion = el('button', { textContent: cam.motion_enabled ? 'Disattiva movimento' : 'Attiva movimento' });
  motion.addEventListener('click', () => run(motion, async () => {
    await api(`/api/cameras/${cam.id}/motion`, { enabled: !cam.motion_enabled });
    await loadCameras(false);
  }));

  const liveBtn = el('button', { className: 'primary', textContent: 'Diretta' });
  liveBtn.addEventListener('click', () => openLive(cam));

  const meta = [];
  if (cam.battery) meta.push(`Batteria: ${cam.battery}`);
  if (cam.temperature_c != null) meta.push(`${cam.temperature_c} °C`);
  if (cam.wifi != null) meta.push(`Wi‑Fi: ${cam.wifi}/5`);

  return el('div', { className: 'card cam' }, thumb,
    el('div', { className: 'cam-body' },
      el('div', { className: 'cam-title' },
        el('h3', { textContent: cam.name }),
        el('span', { className: `pill ${cam.motion_enabled ? 'on' : ''}`, textContent: cam.motion_enabled ? 'Movimento attivo' : 'Movimento spento' })),
      el('div', { className: 'cam-meta' }, ...meta.map((m) => el('span', { textContent: m }))),
      el('div', { className: 'cam-actions' }, liveBtn, snap, motion)));
}

$('#refresh-cams').addEventListener('click', (e) => run(e.target, () => loadCameras(true)));

// ---------- clip ----------

function renderCameraFilter() {
  const select = $('#clip-camera');
  const current = select.value;
  const names = new Set([...(state.overview?.cameras ?? []).map((c) => c.name), ...state.clips.map((c) => c.camera)]);
  select.replaceChildren(el('option', { value: '', textContent: 'Tutte le telecamere' }),
    ...[...names].sort().map((n) => el('option', { value: n, textContent: n })));
  select.value = names.has(current) ? current : '';
}

async function loadClips() {
  const grid = $('#clip-grid');
  grid.replaceChildren(el('div', { className: 'empty', textContent: 'Caricamento clip…' }));
  try {
    state.clips = await api(`/api/clips?days=${$('#clip-days').value}`);
    state.selected.clear();
    renderCameraFilter();
    renderClips();
  } catch (err) {
    grid.replaceChildren(el('div', { className: 'empty', textContent: err.message }));
  }
}

const visibleClips = () => {
  const cam = $('#clip-camera').value;
  return state.clips.filter((c) => !cam || c.camera === cam);
};

function renderClips() {
  const grid = $('#clip-grid');
  const clips = visibleClips();
  grid.replaceChildren(...clips.map(clipCard));
  if (!clips.length) grid.append(el('div', { className: 'empty', textContent: 'Nessuna clip nel periodo selezionato.' }));
  updateSelection();
}

function clipCard(clip) {
  const check = el('input', { type: 'checkbox', checked: state.selected.has(clip.id), ariaLabel: 'Seleziona clip' });
  const thumb = el('button', { className: 'thumb', title: 'Riproduci' },
    el('span', { className: 'play', textContent: '▶ Riproduci' }));
  if (clip.has_thumb) thumb.prepend(el('img', { alt: '', loading: 'lazy', src: `/api/clips/${clip.id}/thumbnail` }));
  thumb.addEventListener('click', () => openClip(clip));

  const card = el('div', { className: 'card clip' }, check, thumb,
    el('div', { className: 'clip-body' },
      el('strong', { textContent: clip.camera }),
      el('span', { className: 'muted', textContent: fmtDate(clip.created_at) })));
  if (clip.source === 'local') card.append(el('span', { className: 'pill src', textContent: 'USB' }));
  card.classList.toggle('selected', check.checked);
  check.addEventListener('change', () => {
    if (check.checked) state.selected.add(clip.id); else state.selected.delete(clip.id);
    card.classList.toggle('selected', check.checked);
    updateSelection();
  });
  return card;
}

function updateSelection() {
  const n = state.selected.size;
  const btn = $('#delete-selected');
  btn.disabled = n === 0;
  btn.textContent = n ? `Elimina selezionate (${n})` : 'Elimina selezionate';
  const visible = visibleClips();
  $('#select-all').textContent = visible.length && visible.every((c) => state.selected.has(c.id))
    ? 'Deseleziona tutte' : 'Seleziona tutte';
}

async function deleteClips(ids) {
  const msg = ids.length === 1
    ? 'Eliminare definitivamente questa clip dal tuo account Blink?'
    : `Eliminare definitivamente ${ids.length} clip dal tuo account Blink?`;
  if (!confirm(msg)) return false;
  const result = await api('/api/clips/delete', { ids });
  state.clips = state.clips.filter((c) => !result.deleted.includes(c.id));
  for (const id of result.deleted) state.selected.delete(id);
  renderClips();
  if (result.failed.length) toast(`${result.failed.length} clip non eliminate: Blink ha rifiutato la richiesta.`, true);
  else toast(result.deleted.length === 1 ? 'Clip eliminata.' : `${result.deleted.length} clip eliminate.`);
  return result.failed.length === 0;
}

$('#clip-camera').addEventListener('change', () => { state.selected.clear(); renderClips(); });
$('#clip-days').addEventListener('change', loadClips);
$('#refresh-clips').addEventListener('click', loadClips);
$('#select-all').addEventListener('click', () => {
  const visible = visibleClips();
  const all = visible.every((c) => state.selected.has(c.id));
  for (const c of visible) all ? state.selected.delete(c.id) : state.selected.add(c.id);
  renderClips();
});
$('#delete-selected').addEventListener('click', (e) => run(e.target, async () => {
  await deleteClips([...state.selected]);
  updateSelection();
}));

// ---------- riproduzione ----------

const player = $('#player');
const video = $('#video');

function openPlayer(title, current) {
  state.current = current;
  $('#player-title').textContent = title;
  $('#player-status').textContent = '';
  $('#player-restart').hidden = true;
  $('#player-download').hidden = current.kind !== 'clip';
  $('#player-delete').hidden = current.kind !== 'clip';
  if (!player.open) player.showModal();
}

function stopVideo() {
  video.pause();
  video.removeAttribute('src');
  video.load(); // interrompe la richiesta: il server chiude la sessione live
}

function openClip(clip) {
  const name = `${clip.camera} ${fmtDate(clip.created_at)}`;
  openPlayer(name, { kind: 'clip', clip });
  $('#player-status').textContent = clip.source === 'local' ? 'Recupero dal Sync Module, può richiedere qualche secondo…' : '';
  const link = $('#player-download');
  link.href = `/api/clips/${clip.id}/video?name=${encodeURIComponent(`${clip.camera}_${(clip.created_at || '').slice(0, 19)}`)}`;
  video.src = `/api/clips/${clip.id}/video`;
  video.play().catch(() => {});
}

function openLive(cam) {
  openPlayer(`${cam.name} — diretta`, { kind: 'live', cam });
  $('#player-status').textContent = 'Connessione alla telecamera…';
  video.src = `/api/cameras/${cam.id}/live?t=${Date.now()}`;
  video.play().catch(() => {});
}

video.addEventListener('playing', () => {
  $('#player-status').textContent = state.current?.kind === 'live' ? 'In diretta' : '';
});
video.addEventListener('ended', () => {
  if (state.current?.kind !== 'live') return;
  $('#player-status').textContent = 'Diretta terminata (Blink limita la durata delle sessioni).';
  $('#player-restart').hidden = false;
});
video.addEventListener('error', async () => {
  if (!video.getAttribute('src') || !state.current) return;
  // il tag <video> non espone il messaggio del server: lo recuperiamo a parte per le clip
  let message = state.current.kind === 'live'
    ? 'Impossibile avviare la diretta: telecamera occupata, offline o sessione rifiutata da Blink.'
    : 'Impossibile riprodurre la clip.';
  if (state.current.kind === 'clip') {
    try { await api(`/api/clips/${state.current.clip.id}/video`); } catch (err) { message = err.message; }
  } else {
    try { message = (await api(`/api/cameras/${state.current.cam.id}/live-error`)).error || message; } catch { /* resta il messaggio generico */ }
  }
  $('#player-status').textContent = message;
  $('#player-restart').hidden = state.current.kind !== 'live';
});

$('#player-restart').addEventListener('click', () => openLive(state.current.cam));
$('#player-delete').addEventListener('click', (e) => run(e.target, async () => {
  const { clip } = state.current;
  stopVideo();
  if (await deleteClips([clip.id])) player.close();
  else if (state.clips.some((c) => c.id === clip.id)) openClip(clip);
}));
$('#player-close').addEventListener('click', () => player.close());
player.addEventListener('close', () => { stopVideo(); state.current = null; });
player.addEventListener('click', (e) => { if (e.target === player) player.close(); });

// ---------- avvio ----------

loadStatus().catch((err) => toast(err.message, true));
