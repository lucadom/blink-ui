const $ = (sel) => document.querySelector(sel);
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

const viewPaths = { cameras: '/cameras', clips: '/clips' };
const lastViewKey = 'blink-web-last-view';

function isStandalone() {
  return navigator.standalone === true
    || (typeof window.matchMedia === 'function' && window.matchMedia('(display-mode: standalone)').matches);
}

function savedView() {
  try {
    return localStorage.getItem(lastViewKey) === 'clips' ? 'clips' : 'cameras';
  } catch (err) {
    console.warn('Ultima pagina non disponibile:', err);
    return 'cameras';
  }
}

function viewFromLocation() {
  const path = window.location.pathname.replace(/\/+$/, '') || '/';
  if (path === viewPaths.clips) return 'clips';
  if (path === viewPaths.cameras) return 'cameras';
  return isStandalone() ? savedView() : 'cameras';
}

const state = {
  view: viewFromLocation(), overview: null, clips: [], selected: new Set(), current: null,
  frames: false, clipStatsReady: false, clipSources: {}, usbManifestErrors: null, passkeys: false, passkeyAvailable: false,
  clipsPageSize: 50, clipsVisible: 50,
};

// ---------- utilità ----------

async function api(path, body) {
  const res = await fetch(path, body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  const isAuthCall = [
    '/api/login', '/api/2fa', '/api/unlock', '/api/passkeys/auth/options',
    '/api/passkeys/auth/verify', '/api/passkeys/register/options', '/api/passkeys/delete',
  ].includes(path);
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
const clipDateFormat = new Intl.DateTimeFormat('it-IT', { dateStyle: 'full' });
const clipTimeFormat = new Intl.DateTimeFormat('it-IT', {
  hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
});

function clipDate(iso) {
  const date = iso ? new Date(iso) : null;
  return date && !Number.isNaN(date.getTime()) ? date : null;
}

function clipDayKey(iso) {
  const date = clipDate(iso);
  return date ? `${date.getFullYear()}-${date.getMonth() + 1}-${date.getDate()}` : '';
}

// ---------- accesso ----------

/** mode: 'unlock' (password dell'app), 'login' (account Blink) o 'twofa' (codice Blink). */
function showLogin(mode = 'login') {
  closeHeaderMenu();
  stopClipPolling();
  if (player.open) player.close();
  if ($('#passkeys-dialog').open) $('#passkeys-dialog').close();
  $('#view-offline').hidden = true;
  $('#topbar').hidden = true;
  for (const v of ['cameras', 'clips']) $(`#view-${v}`).hidden = true;
  $('#view-login').hidden = false;
  for (const m of ['unlock', 'login', 'twofa']) $(`#${m}-form`).hidden = m !== mode;
  $(`#${mode}-form input`).focus();
}

async function loadStatus() {
  const status = await api('/api/status');
  state.frames = status.frames;
  if (status.clips_page_size !== undefined) state.clipsPageSize = status.clips_page_size;
  state.passkeys = !!status.passkeys;
  state.passkeyAvailable = await platformPasskeyAvailable();
  $('#passkey-unlock').hidden = !state.passkeys || !state.passkeyAvailable;
  $('#passkeys-settings').hidden = !state.passkeys;
  $('#passkeys-login').hidden = !state.passkeys || status.locked;
  $('#demo-badge').hidden = !status.demo;
  $('#lock').hidden = !status.protected;
  await afterAuth(status);
}

function showApp() {
  $('#view-offline').hidden = true;
  $('#view-login').hidden = true;
  $('#topbar').hidden = false;
  setView(state.view);
}

async function afterAuth(result) {
  if (result.state === 'ready' && result.frames === undefined) {
    const status = await api('/api/status');
    state.frames = status.frames;
  }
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
    await afterAuth(await api('/api/login', { email: form.get('email'), password: form.get('password') }));
    e.target.password.value = '';
  });
});

$('#twofa-form').addEventListener('submit', (e) => {
  e.preventDefault();
  run(e.target.querySelector('button.primary'), async () => {
    await afterAuth(await api('/api/2fa', { code: e.target.code.value }));
    e.target.code.value = '';
  });
});

$('#twofa-back').addEventListener('click', () => showLogin('login'));
$('#logout').addEventListener('click', (e) => run(e.target, async () => {
  if (!confirm('Scollegare l\'account Blink da questo server? Per ricollegarlo serviranno di nuovo password e codice di verifica.')) return;
  await api('/api/logout', {});
  showLogin('login');
}));

async function platformPasskeyAvailable() {
  if (!state.passkeys || !window.isSecureContext || !window.PublicKeyCredential || !navigator.credentials) return false;
  if (typeof PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable !== 'function') return true;
  try {
    return await PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable();
  } catch (err) {
    console.warn('Verifica disponibilità passkey non riuscita:', err);
    return false;
  }
}

function fromBase64url(value) {
  const base64 = value.replace(/-/g, '+').replace(/_/g, '/');
  return Uint8Array.from(atob(base64 + '='.repeat((4 - base64.length % 4) % 4)), (c) => c.charCodeAt(0));
}

function toBase64url(value) {
  let binary = '';
  for (const byte of new Uint8Array(value)) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function passkeyOptions(options, registration) {
  options.challenge = fromBase64url(options.challenge);
  if (registration) options.user.id = fromBase64url(options.user.id);
  for (const key of ['allowCredentials', 'excludeCredentials']) {
    if (options[key]) options[key] = options[key].map((item) => ({ ...item, id: fromBase64url(item.id) }));
  }
  return options;
}

function passkeyCredential(credential, registration) {
  const response = { clientDataJSON: toBase64url(credential.response.clientDataJSON) };
  if (registration) {
    response.attestationObject = toBase64url(credential.response.attestationObject);
    if (credential.response.getTransports) response.transports = credential.response.getTransports();
  } else {
    response.authenticatorData = toBase64url(credential.response.authenticatorData);
    response.signature = toBase64url(credential.response.signature);
    response.userHandle = credential.response.userHandle ? toBase64url(credential.response.userHandle) : null;
  }
  return { id: credential.id, rawId: toBase64url(credential.rawId), type: credential.type, response };
}

async function refreshPasskeys() {
  const result = await api('/api/passkeys');
  const root = $('#passkeys-list');
  root.replaceChildren();
  if (!result.credentials.length) {
    root.append(el('span', { className: 'muted', textContent: 'Nessuna passkey registrata.' }));
  }
  for (const credential of result.credentials) {
    const remove = el('button', { type: 'button', className: 'danger', textContent: 'Rimuovi' });
    remove.addEventListener('click', () => run(remove, async () => {
      const password = $('#passkey-password').value;
      if (!password) throw new Error('Inserisci la password dell\'app.');
      if (!confirm(`Rimuovere la passkey "${credential.name}"?`)) return;
      await api('/api/passkeys/delete', { id: credential.id, password });
      $('#passkey-password').value = '';
      await refreshPasskeys();
      toast('Passkey rimossa.');
    }));
    root.append(el('div', { className: 'passkey-row' },
      el('span', { textContent: `${credential.name} · ${fmtDate(credential.created_at)}` }), remove));
  }
}

async function openPasskeys() {
  $('#passkey-password').value = '';
  $('#passkey-register').disabled = !state.passkeyAvailable;
  $('#passkey-unsupported').hidden = state.passkeyAvailable;
  await refreshPasskeys();
  if (!$('#passkeys-dialog').open) $('#passkeys-dialog').showModal();
}

for (const id of ['passkeys-settings', 'passkeys-login']) {
  $(`#${id}`).addEventListener('click', (e) => run(e.target, openPasskeys));
}
$('#passkeys-close').addEventListener('click', () => $('#passkeys-dialog').close());
$('#passkeys-dialog').addEventListener('close', () => { $('#passkey-password').value = ''; });

$('#passkey-register').addEventListener('click', (e) => run(e.target, async () => {
  const password = $('#passkey-password').value;
  const name = $('#passkey-name').value.trim();
  if (!password || !name) throw new Error('Inserisci il nome del dispositivo e la password dell\'app.');
  const options = await api('/api/passkeys/register/options', { password, name });
  $('#passkey-password').value = '';
  const credential = await navigator.credentials.create({ publicKey: passkeyOptions(options, true) });
  if (!credential) throw new Error('Registrazione passkey annullata.');
  await api('/api/passkeys/register/verify', { credential: passkeyCredential(credential, true) });
  await refreshPasskeys();
  toast('Passkey attivata.');
}));

$('#passkey-unlock').addEventListener('click', (e) => run(e.target, async () => {
  const options = await api('/api/passkeys/auth/options', {});
  const credential = await navigator.credentials.get({ publicKey: passkeyOptions(options, false) });
  if (!credential) throw new Error('Sblocco con passkey annullato.');
  await api('/api/passkeys/auth/verify', { credential: passkeyCredential(credential, false) });
  await loadStatus();
}));

function showOffline() {
  closeHeaderMenu();
  stopClipPolling();
  if (player.open) player.close();
  if ($('#passkeys-dialog').open) $('#passkeys-dialog').close();
  $('#topbar').hidden = true;
  for (const id of ['view-login', 'view-cameras', 'view-clips']) $(`#${id}`).hidden = true;
  $('#view-offline').hidden = false;
}

$('#offline-retry').addEventListener('click', (e) => run(e.target, loadStatus));

// ---------- navigazione ----------

function setView(view) {
  state.view = view;
  try {
    localStorage.setItem(lastViewKey, view);
  } catch (err) {
    console.warn('Impossibile salvare l\'ultima pagina:', err);
  }
  for (const tab of document.querySelectorAll('.tab')) {
    const active = tab.dataset.view === view;
    tab.classList.toggle('active', active);
    if (active) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  }
  $('#header-current-view').textContent = view === 'clips' ? 'Clip' : 'Telecamere';
  $('#clip-controls-toggle').hidden = view !== 'clips';
  $('#view-cameras').hidden = view !== 'cameras';
  $('#view-clips').hidden = view !== 'clips';
  if (view === 'cameras') { stopClipPolling(); loadCameras(false); }
  else loadClips();
}
function closeHeaderMenu(restoreFocus = false) {
  const menu = $('#header-menu');
  if (!menu.classList.contains('is-open')) return;
  menu.classList.remove('is-open');
  $('#mobile-menu-toggle').setAttribute('aria-expanded', 'false');
  $('#mobile-menu-icon').textContent = '☰';
  if (restoreFocus) $('#mobile-menu-toggle').focus();
}

$('#mobile-menu-toggle').addEventListener('click', () => {
  if ($('#header-menu').classList.contains('is-open')) {
    closeHeaderMenu();
  } else {
    $('#header-menu').classList.add('is-open');
    $('#mobile-menu-toggle').setAttribute('aria-expanded', 'true');
    $('#mobile-menu-icon').textContent = '✕';
  }
});
$('#header-menu').addEventListener('click', (event) => {
  if (event.target.closest('a, button')) closeHeaderMenu(true);
});
document.addEventListener('click', (event) => {
  if (!$('#topbar').contains(event.target)) closeHeaderMenu();
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && $('#header-menu').classList.contains('is-open')) {
    event.preventDefault();
    closeHeaderMenu(true);
  }
});
window.addEventListener('resize', () => {
  if (window.innerWidth > 600) closeHeaderMenu();
});
$('#clip-controls-toggle').addEventListener('click', () => {
  closeHeaderMenu();
  const controls = $('#clip-controls');
  controls.hidden = !controls.hidden;
  $('#clip-controls-toggle').setAttribute('aria-expanded', String(!controls.hidden));
});
for (const tab of document.querySelectorAll('.tab')) tab.addEventListener('click', (event) => {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const view = tab.dataset.view;
  if (window.location.pathname !== viewPaths[view]) window.history.pushState(null, '', viewPaths[view]);
  setView(view);
});
window.addEventListener('popstate', () => {
  closeHeaderMenu();
  state.view = viewFromLocation();
  if (!$('#topbar').hidden) setView(state.view);
});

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

let clipLoadVersion = 0;
let syncTimer;
let clipObserver;

function stopClipPolling() {
  clipLoadVersion++;
  clearTimeout(syncTimer);
  clipObserver?.disconnect();
}

function renderSyncProgress(sync) {
  const message = $('#sync-message');
  const bar = $('#sync-progress');
  const manifestErrors = typeof sync.usb_manifest_errors === 'number' ? sync.usb_manifest_errors : null;
  if (state.usbManifestErrors !== manifestErrors) {
    state.usbManifestErrors = manifestErrors;
    if (state.clipStatsReady) {
      renderClipStats();
      updateClipDayCounts();
    }
  }
  bar.hidden = !sync.running;
  if (!sync.enabled) {
    message.textContent = 'Sincronizzazione USB automatica disabilitata.';
  } else if (sync.running) {
    if (sync.total == null) {
      message.textContent = 'Sincronizzazione USB: ricerca delle clip…';
      bar.removeAttribute('value');
    } else {
      const current = sync.current?.camera ? ` · ${sync.current.camera}` : '';
      const phase = { download: 'Download', frames: 'Generazione anteprime', checking: 'Verifica' }[sync.phase] || 'Sincronizzazione';
      const errors = sync.failed || sync.manifest_errors
        ? ` · Errori: ${sync.failed + sync.manifest_errors}` : '';
      message.textContent = `${phase}${current} · ${sync.completed}/${sync.total} clip esaminate · ${sync.downloaded} scaricate${errors}`;
      bar.max = Math.max(1, sync.total);
      bar.value = sync.completed;
    }
  } else if (sync.phase === 'error') {
    message.textContent = `Sincronizzazione USB terminata con errori (${sync.failed} clip, ${sync.manifest_errors} Sync Module). Verifica i log.`;
  } else if (sync.phase === 'interrupted') {
    message.textContent = 'Sincronizzazione USB interrotta.';
  } else if (sync.phase === 'done') {
    message.textContent = `Sincronizzazione USB completata: ${sync.completed} clip esaminate, ${sync.downloaded} scaricate.`;
  } else {
    message.textContent = 'Sincronizzazione USB in attesa.';
  }
}

function applyClipChanges(changes) {
  const clips = new Map(state.clips.map((clip) => [clip.id, clip]));
  const changed = new Set();
  let structureChanged = false;
  const days = Number($('#clip-days').value);
  for (const change of changes) {
    const previous = clips.get(change.id);
    if (change.kind === 'remove') {
      if (previous) {
        clips.delete(change.id);
        state.selected.delete(change.id);
        structureChanged = true;
      }
      continue;
    }
    if (change.kind === 'patch' && !previous) continue;
    const next = change.kind === 'upsert'
      ? { ...previous, ...change.clip }
      : { ...previous, ...change.fields };
    const timestamp = Date.parse(next.created_at);
    if (days && Number.isFinite(timestamp) && timestamp < Date.now() - days * 86400000) {
      if (previous) {
        clips.delete(change.id);
        state.selected.delete(change.id);
        structureChanged = true;
      }
      continue;
    }
    if (!previous || JSON.stringify(previous) !== JSON.stringify(next)) {
      clips.set(change.id, next);
      changed.add(change.id);
      if (!previous || previous.camera !== next.camera || previous.created_at !== next.created_at) structureChanged = true;
    }
  }
  if (!changed.size && !structureChanged) return;
  state.clips = [...clips.values()].sort((a, b) => {
    const first = clipDate(a.created_at)?.getTime() ?? -Infinity;
    const second = clipDate(b.created_at)?.getTime() ?? -Infinity;
    return second === first ? 0 : second > first ? 1 : -1;
  });
  if (structureChanged) {
    renderCameraFilter();
    renderClips();
  } else {
    const cards = new Map([...$('#clip-grid').querySelectorAll('.clip')].map((card) => [card.dataset.clipId, card]));
    for (const id of changed) {
      const card = cards.get(id);
      if (card) {
        const scrollLeft = card.querySelector('.clip-frames').scrollLeft;
        const replacement = clipCard(clips.get(id));
        card.replaceWith(replacement);
        replacement.querySelector('.clip-frames').scrollLeft = scrollLeft;
      }
    }
    updateSelection();
    renderClipStats();
  }
}

async function pollSync(version, cursor, instance, pending) {
  if (version !== clipLoadVersion || state.view !== 'clips') return;
  try {
    const sync = await api(`/api/sync-progress?after=${cursor}&instance=${encodeURIComponent(instance)}`);
    if (version !== clipLoadVersion || state.view !== 'clips') return;
    if (sync.reset) {
      await loadClips();
      return;
    }
    renderSyncProgress(sync);
    if (pending.buffering) {
      pending.changes.push(...sync.changes);
      if (pending.changes.length > 4096) {
        await loadClips();
        return;
      }
    }
    applyClipChanges(sync.changes);
    cursor = sync.revision;
    instance = sync.instance;
  } catch (err) {
    if (version !== clipLoadVersion || state.view !== 'clips') return;
    $('#sync-message').textContent = `Aggiornamento sincronizzazione non disponibile: ${err.message}`;
    $('#sync-progress').hidden = true;
  }
  if (version === clipLoadVersion && state.view === 'clips') {
    syncTimer = setTimeout(() => pollSync(version, cursor, instance, pending), 2000);
  }
}

function renderCameraFilter() {
  const select = $('#clip-camera');
  const current = select.value;
  const names = new Set([...(state.overview?.cameras ?? []).map((c) => c.name), ...state.clips.map((c) => c.camera)]);
  select.replaceChildren(el('option', { value: '', textContent: 'Tutte le telecamere' }),
    ...[...names].sort().map((n) => el('option', { value: n, textContent: n })));
  select.value = names.has(current) ? current : '';
}

async function loadClips() {
  stopClipPolling();
  const version = clipLoadVersion;
  const grid = $('#clip-grid');
  const days = $('#clip-days').value;
  state.clips = [];
  state.selected.clear();
  state.clipsVisible = state.clipsPageSize;
  state.clipStatsReady = false;
  state.clipSources = { local: 'loading', cloud: 'loading', usb: 'loading' };
  renderClipSourceStatus();
  $('#clip-stats').textContent = 'Caricamento statistiche…';
  $('#clip-more').hidden = true;
  grid.replaceChildren(el('div', { className: 'empty', textContent: 'Caricamento clip…' }));
  updateSelection();
  const pending = { buffering: true, changes: [] };
  let localBaseline = null;
  let expectedInstance = null;
  const loadSource = async (source) => {
    try {
      const result = await api(`/api/clips/${source}?days=${days}`);
      if (version !== clipLoadVersion || state.view !== 'clips') return;
      if (expectedInstance && result.instance !== expectedInstance) {
        await loadClips();
        return;
      }
      const clips = result.clips;
      if (source === 'local') localBaseline = result;
      const existing = new Map(state.clips.map((clip) => [clip.id, clip]));
      const changes = clips.map((clip) => {
        const previous = existing.get(clip.id);
        if (source === 'local' && previous) {
          clip = { ...clip, remote: previous.remote, camera: previous.camera, created_at: previous.created_at };
        }
        return { kind: 'upsert', id: clip.id, clip };
      });
      state.clipSources[source] = 'done';
      state.clipStatsReady = true;
      applyClipChanges(changes);
      applyClipChanges(pending.changes.filter((change) => change.revision > result.revision));
      renderCameraFilter();
      renderClips();
    } catch (err) {
      if (version !== clipLoadVersion || state.view !== 'clips') return;
      state.clipSources[source] = `error:${err.message}`;
      state.clipStatsReady = true;
      renderClips();
    }
    renderClipSourceStatus();
  };
  const syncRequest = api('/api/sync-progress');
  const localRequest = loadSource('local');
  try {
    let sync;
    try {
      sync = await syncRequest;
    } catch (err) {
      if (version !== clipLoadVersion || state.view !== 'clips') return;
      $('#sync-message').textContent = `Aggiornamento sincronizzazione non disponibile: ${err.message}`;
      $('#sync-progress').hidden = true;
      syncTimer = setTimeout(() => {
        if (state.view === 'clips' && !$('#view-clips').hidden) loadClips();
      }, 5000);
    }
    if (version !== clipLoadVersion || state.view !== 'clips') return;
    if (sync) {
      expectedInstance = sync.instance;
      renderSyncProgress(sync);
      const baseline = localBaseline || sync;
      pollSync(version, baseline.revision, baseline.instance, pending);
    }
    await Promise.all([localRequest, loadSource('cloud'), loadSource('usb')]);
    pending.buffering = false;
    pending.changes = [];
  } catch (err) {
    if (version !== clipLoadVersion || state.view !== 'clips') return;
    stopClipPolling();
    grid.replaceChildren(el('div', { className: 'empty', textContent: err.message }));
    $('#clip-stats').textContent = 'Statistiche non disponibili.';
    $('#sync-message').textContent = `Aggiornamento sincronizzazione non disponibile: ${err.message}`;
    $('#sync-progress').hidden = true;
    syncTimer = setTimeout(() => {
      if (state.view === 'clips' && !$('#view-clips').hidden) loadClips();
    }, 5000);
  }
}

function renderClipSourceStatus() {
  const labels = { local: 'archivio locale', cloud: 'cloud', usb: 'Sync Module' };
  const loading = Object.entries(state.clipSources)
    .filter(([, value]) => value === 'loading').map(([source]) => labels[source]);
  const errors = Object.entries(state.clipSources)
    .filter(([, value]) => value.startsWith('error:'))
    .map(([source, value]) => `${labels[source]}: ${value.slice(6)}`);
  $('#clip-source-status').textContent = [
    loading.length ? `Aggiornamento: ${loading.join(', ')}…` : '',
    errors.length ? `Aggiornamento non riuscito (${errors.join('; ')}). Usa Aggiorna per riprovare.` : '',
  ].filter(Boolean).join(' ');
}

const visibleClips = () => {
  const cam = $('#clip-camera').value;
  return state.clips.filter((c) => !cam || c.camera === cam);
};
function formatBytes(bytes) {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return `${new Intl.NumberFormat('it-IT', { maximumFractionDigits: unit ? 1 : 0 }).format(bytes)} ${units[unit]}`;
}

function renderClipStats() {
  const clips = visibleClips();
  const cloud = clips.filter((c) => c.source === 'cloud');
  const usb = clips.filter((c) => c.source === 'local');
  const onlineUsb = usb.filter((c) => c.remote === true).length;
  const unknownUsb = usb.filter((c) => c.remote !== true && c.remote !== false).length;
  const cloudDownloaded = cloud.filter((c) => c.downloaded === true).length;
  const usbDownloaded = usb.filter((c) => c.downloaded === true).length;
  const incomplete = Object.values(state.clipSources).some((status) => status !== 'done');
  const partial = incomplete || clips.some((c) => typeof c.downloaded !== 'boolean' || !Number.isFinite(c.local_bytes));
  const onlinePartial = state.clipSources.cloud !== 'done' || state.clipSources.usb !== 'done'
    || unknownUsb > 0 || state.usbManifestErrors > 0;
  const bytes = clips.reduce((sum, c) => sum + (Number.isFinite(c.local_bytes) ? c.local_bytes : 0), 0);
  const root = $('#clip-stats');
  root.replaceChildren(
    el('span', { textContent: 'Totale clip (filtri attivi):' }),
    el('span', {}, `Online: ${onlinePartial ? 'almeno ' : ''}`, el('strong', { textContent: String(cloud.length + onlineUsb) }),
      ` (cloud ${cloud.length}, USB ${onlineUsb})${onlinePartial ? ` · USB non verificabili${unknownUsb ? `: ${unknownUsb}` : ''}` : ''}`),
    el('span', {}, 'Scaricate: ', el('strong', { textContent: String(cloudDownloaded + usbDownloaded) }),
      ` (cloud ${cloudDownloaded}, USB ${usbDownloaded})${partial ? ' · dati parziali' : ''}`),
    el('span', { title: 'Dimensione dei file completati: video, anteprime e metadati delle clip filtrate.' },
      'Spazio locale: ', el('strong', { textContent: formatBytes(bytes) }), partial ? ' (parziale)' : ''),
    el('span', { textContent: 'Cloud: fino a 19 pagine Blink.' }),
  );
}

function renderClips() {
  const grid = $('#clip-grid');
  const filtered = visibleClips();
  const clips = filtered.slice(0, state.clipsVisible);
  const counts = clipDayCounts(filtered);
  const positions = new Map([...grid.querySelectorAll('.clip')].map((card) =>
    [card.dataset.clipId, card.querySelector('.clip-frames').scrollLeft]));
  grid.replaceChildren(...clipNodes(clips, counts));
  for (const card of grid.querySelectorAll('.clip')) {
    card.querySelector('.clip-frames').scrollLeft = positions.get(card.dataset.clipId) || 0;
  }
  if (!clips.length) {
    const statuses = Object.values(state.clipSources);
    grid.append(el('div', { className: 'empty', textContent: statuses.includes('loading')
      ? 'Ricerca delle clip in corso…' : statuses.some((status) => status.startsWith('error:'))
        ? 'Nessuna clip disponibile tra le fonti caricate.' : 'Nessuna clip nel periodo selezionato.' }));
  }
  updateSelection();
  renderClipStats();
  updateClipMore();
}

function clipDayCounts(clips) {
  const counts = new Map();
  for (const clip of clips) {
    const key = clipDayKey(clip.created_at);
    counts.set(key, (counts.get(key) || 0) + 1);
  }
  return counts;
}

function dayCountText(count) {
  const partial = Object.values(state.clipSources).some((status) => status !== 'done')
    || state.usbManifestErrors > 0;
  return `${partial ? 'almeno ' : ''}${count} clip`;
}

function updateClipDayCounts() {
  const counts = clipDayCounts(visibleClips());
  for (const heading of $('#clip-grid').querySelectorAll('.clip-day')) {
    heading.querySelector('.clip-day-count').textContent = dayCountText(counts.get(heading.dataset.day) || 0);
  }
}

function clipNodes(clips, counts, previousDay = null) {
  const nodes = [];
  for (const clip of clips) {
    const key = clipDayKey(clip.created_at);
    if (key !== previousDay) {
      const date = clipDate(clip.created_at);
      const heading = el('div', { className: 'clip-day' },
        el('h3', { textContent: date ? clipDateFormat.format(date) : 'Data non disponibile' }),
        el('span', { className: 'clip-day-count muted', textContent: dayCountText(counts.get(key)) }));
      heading.dataset.day = key;
      nodes.push(heading);
      previousDay = key;
    }
    nodes.push(clipCard(clip));
  }
  return nodes;
}

function updateClipMore() {
  const count = visibleClips().length;
  const shown = Math.min(state.clipsVisible, count);
  const more = $('#clip-more');
  more.hidden = shown >= count;
  $('#clip-more-count').textContent = `Mostrate ${shown} di ${count} clip`;
  if (!clipObserver && 'IntersectionObserver' in window) {
    clipObserver = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting) && state.view === 'clips' && !more.hidden) {
        loadMoreClips();
      }
    }, { rootMargin: '200px' });
  }
  if (clipObserver) {
    clipObserver.disconnect();
    if (!more.hidden && state.view === 'clips') clipObserver.observe(more);
  }
}

function loadMoreClips() {
  const clips = visibleClips();
  const shown = Math.min(state.clipsVisible, clips.length);
  if (shown >= clips.length) return;
  state.clipsVisible = Math.min(shown + state.clipsPageSize, clips.length);
  const previousDay = shown ? clipDayKey(clips[shown - 1].created_at) : null;
  $('#clip-grid').append(...clipNodes(clips.slice(shown, state.clipsVisible), clipDayCounts(clips), previousDay));
  updateSelection();
  updateClipMore();
}

function clipCard(clip) {
  const check = el('input', { type: 'checkbox', checked: state.selected.has(clip.id), ariaLabel: 'Seleziona clip' });
  const thumb = el('button', { className: 'clip-frames', title: 'Riproduci', ariaLabel: `Riproduci ${clip.camera}` },
    el('span', { className: 'play', textContent: '▶ Riproduci' }));
  if (state.frames && clip.source === 'local' && clip.synced && clip.frame_error && !clip.frames_ready) {
    thumb.append(el('span', { className: 'frame-placeholder', textContent: 'Anteprime non disponibili; riprova più tardi.' }));
  } else if (state.frames && (clip.source !== 'local' || clip.synced)) {
    thumb.classList.add('has-frames');
    for (let i = 0; i < 4; i++) {
      const img = el('img', { alt: '', loading: 'lazy', src: `/api/clips/${clip.id}/frames/${i}` });
      img.addEventListener('error', () => {
        const loading = thumb.querySelector('.frame-loading');
        if (loading) loading.textContent = 'Anteprime non disponibili; riprova più tardi.';
      });
      thumb.append(img);
    }
    if (clip.source === 'local' && !clip.frames_ready) {
      thumb.append(el('span', { className: 'frame-loading', textContent: 'Generazione anteprime…' }));
    }
  } else {
    thumb.append(el('span', { className: 'frame-placeholder', textContent: !state.frames
      ? 'Anteprime non disponibili: installa ffmpeg e ffprobe'
      : 'Anteprime disponibili dopo la sincronizzazione' }));
  }
  thumb.addEventListener('click', () => openClip(clip));

  const date = clipDate(clip.created_at);
  const name = date ? `${clip.camera} - ${clipTimeFormat.format(date)}` : clip.camera;
  const card = el('div', { className: 'card clip' }, check,
    el('div', { className: 'clip-body' },
      el('strong', { className: 'clip-name', textContent: name }),
      el('span', { className: 'pill clip-origin', textContent: clip.source === 'local'
        ? (clip.remote === false ? 'Solo copia locale' : clip.remote === null
          ? (state.clipSources.usb === 'loading' ? 'USB · Verifica in corso' : 'USB non verificabile')
          : clip.synced ? 'USB · Copia locale' : 'USB · Da sincronizzare')
        : 'Cloud' })), thumb);
  card.dataset.clipId = clip.id;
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
  $('#clip-selected-count').hidden = n === 0;
  $('#clip-selected-count').textContent = String(n);
  $('#clip-controls-toggle').setAttribute('aria-label', n
    ? `Filtri, azioni e stato delle clip: ${n} selezionate`
    : 'Filtri, azioni e stato delle clip');
  const selected = state.clips.filter((c) => state.selected.has(c.id));
  const btn = $('#delete-selected');
  btn.disabled = n === 0 || selected.some((c) => c.source === 'local' && c.remote !== true);
  btn.textContent = n ? `Elimina da Blink (${n})` : 'Elimina da Blink';
  const usbBtn = $('#delete-usb-selected');
  usbBtn.disabled = n === 0 || selected.some((c) => c.source !== 'local');
  usbBtn.textContent = n ? `Elimina USB e copie locali (${n})` : 'Elimina USB e copie locali';
  const visible = visibleClips();
  const displayed = visible.slice(0, state.clipsVisible);
  const allDisplayed = displayed.length && displayed.every((c) => state.selected.has(c.id));
  const allFiltered = visible.length && visible.every((c) => state.selected.has(c.id));
  $('#select-all').disabled = !displayed.length;
  $('#select-all').textContent = allDisplayed
    ? (allFiltered ? 'Deseleziona tutte' : 'Deseleziona clip mostrate') : 'Seleziona clip mostrate';
  const selectFiltered = $('#select-all-filtered');
  selectFiltered.hidden = !allDisplayed || allFiltered || visible.length <= displayed.length
    || Object.values(state.clipSources).includes('loading');
  selectFiltered.textContent = `Seleziona tutte le ${visible.length} clip filtrate disponibili`;
}

async function deleteUsbCopies(ids) {
  const msg = ids.length === 1
    ? 'Eliminare definitivamente questa clip dal Sync Module e la sua copia locale, incluse le anteprime?'
    : `Eliminare definitivamente ${ids.length} clip dal Sync Module e le relative copie locali, incluse le anteprime?`;
  if (!confirm(msg)) return false;
  const result = await api('/api/clips/delete-usb', { ids });
  await loadClips();
  if (result.failed.length) {
    const detail = Object.values(result.errors || {})[0] || 'Verifica i log del server.';
    toast(`${result.failed.length} clip non eliminate completamente. ${detail}`, true);
  } else {
    toast(result.deleted.length === 1 ? 'Clip e copia locale eliminate.' : `${result.deleted.length} clip e copie locali eliminate.`);
  }
  return result.failed.length === 0;
}

async function deleteClips(ids) {
  const msg = ids.length === 1
    ? 'Eliminare questa clip da Blink? Le copie USB locali già sincronizzate saranno conservate.'
    : `Eliminare ${ids.length} clip da Blink? Le copie USB locali già sincronizzate saranno conservate.`;
  if (!confirm(msg)) return false;
  const result = await api('/api/clips/delete', { ids });
  for (const id of result.deleted) state.selected.delete(id);
  await loadClips();
  if (result.failed.length) toast(`${result.failed.length} clip non eliminate: Blink ha rifiutato la richiesta.`, true);
  else if (Object.keys(result.warnings || {}).length) toast(Object.values(result.warnings)[0], true);
  else toast(result.deleted.length === 1 ? 'Clip eliminata.' : `${result.deleted.length} clip eliminate.`);
  return result.failed.length === 0;
}

$('#clip-camera').addEventListener('change', () => {
  state.selected.clear();
  state.clipsVisible = state.clipsPageSize;
  renderClips();
});
$('#clip-days').addEventListener('change', loadClips);
$('#refresh-clips').addEventListener('click', loadClips);
$('#select-all').addEventListener('click', () => {
  const visible = visibleClips();
  const displayed = visible.slice(0, state.clipsVisible);
  const all = displayed.length && displayed.every((c) => state.selected.has(c.id));
  const targets = all && visible.every((c) => state.selected.has(c.id)) ? visible : displayed;
  for (const c of targets) all ? state.selected.delete(c.id) : state.selected.add(c.id);
  renderClips();
});
$('#select-all-filtered').addEventListener('click', () => {
  for (const clip of visibleClips()) state.selected.add(clip.id);
  renderClips();
});
$('#load-more-clips').addEventListener('click', loadMoreClips);
$('#delete-selected').addEventListener('click', async (e) => {
  await run(e.target, () => deleteClips([...state.selected]));
  updateSelection();
});
$('#delete-usb-selected').addEventListener('click', async (e) => {
  await run(e.target, () => deleteUsbCopies([...state.selected]));
  updateSelection();
});

// ---------- riproduzione ----------

const player = $('#player');
const video = $('#video');

function openPlayer(title, current) {
  state.current = current;
  $('#player-title').textContent = title;
  $('#player-status').textContent = '';
  $('#player-restart').hidden = true;
  $('#player-download').hidden = current.kind !== 'clip';
  $('#player-delete').hidden = current.kind !== 'clip'
    || (current.clip.source === 'local' && current.clip.remote !== true);
  $('#player-delete-usb').hidden = current.kind !== 'clip' || current.clip.source !== 'local';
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
  $('#player-status').textContent = clip.source === 'local' && !clip.synced ? 'Recupero dal Sync Module, può richiedere qualche secondo…' : '';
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
$('#player-delete-usb').addEventListener('click', (e) => run(e.target, async () => {
  const { clip } = state.current;
  stopVideo();
  if (await deleteUsbCopies([clip.id])) player.close();
  else if (state.clips.some((c) => c.id === clip.id)) openClip(clip);
}));
$('#player-close').addEventListener('click', () => player.close());
player.addEventListener('close', () => { stopVideo(); state.current = null; });
player.addEventListener('click', (e) => { if (e.target === player) player.close(); });

// ---------- avvio ----------

const initialPath = window.location.pathname;
const canonicalPath = initialPath.replace(/\/+$/, '') || '/';
if (initialPath !== canonicalPath && Object.values(viewPaths).includes(canonicalPath)) {
  window.history.replaceState(null, '', `${canonicalPath}${window.location.search}${window.location.hash}`);
} else if (isStandalone() && ['/', '/index.html'].includes(initialPath)) {
  window.history.replaceState(null, '', `${viewPaths[state.view]}${window.location.search}${window.location.hash}`);
}

let installPrompt;
window.addEventListener('beforeinstallprompt', (event) => {
  event.preventDefault();
  installPrompt = event;
  $('#install-app').hidden = false;
});
window.addEventListener('appinstalled', () => {
  installPrompt = null;
  $('#install-app').hidden = true;
});
$('#install-app').addEventListener('click', (e) => run(e.target, async () => {
  if (!installPrompt) return;
  await installPrompt.prompt();
  installPrompt = null;
  $('#install-app').hidden = true;
}));
if ('serviceWorker' in navigator && window.isSecureContext) {
  navigator.serviceWorker.register('/service-worker.js').catch((err) => console.error('Service worker non disponibile:', err));
}
loadStatus().catch((err) => { showOffline(); toast(err.message, true); });
