/* SafeNet caregiver dashboard: polls GET state every 0.7 s and renders the
   Residents, Setup and System views, the resident drawer and the fall / SOS
   takeover. Plain browser JavaScript, no build step. */
'use strict';

const $ = id => document.getElementById(id);
const POLL_MS = 700;
const OFFLINE_S = 60;          // a wearable not heard for this long is OFFLINE
const NO_VOICE_SHOW_S = 600;   // show NO VOICE LINK this long after the call gave up
const LIVE_CALL = ['GRACE', 'LIVE', 'REPAIRING'];
const FINAL_CALL = ['ENDED', 'CANCELLED', 'NO_CALL', 'NO_VOICE'];
const REMIND = {
  1: {label: 'Medication', sub: 'Time to take medicine'},
  2: {label: 'Check phone', sub: 'Family is calling'},
  3: {label: 'Nurse station', sub: 'Please come over'},
  4: {label: 'Drink water', sub: 'Time for some water'},
};
const remindLabel = id => (REMIND[id] || {}).label || `Reminder ${id}`;
const SITE_LIST = {
  if_empty: 'Site numbers only if no family numbers',
  also: 'Family, then the site numbers',
  never: 'Family only',
};
const CALL_TEXT = {
  GRACE: 'Connecting the call…', LIVE: 'Call live', REPAIRING: 'Reconnecting…',
  ENDED: 'Call ended', CANCELLED: 'Cancelled by the wearer', NO_CALL: 'Call could not connect',
  NO_VOICE: 'No voice link: help was told, but no call is possible here',
};

let S = null;                // last /state
let sound = false, actx = null, lastBad = new Set();
let drawerId = null;         // resident shown in the drawer
let drawerFilled = false;    // the drawer's forms were built from real state
let pendingRemind = {};      // wid -> {id, t} until the server knows
let ackBusy = false;
try { sound = localStorage.getItem('snd') === '1'; } catch (e) { /* private mode */ }

/* ------------------------------------------------------------ helpers */
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
}
function ago(sec) {
  if (sec === null || sec === undefined) return '—';
  sec = Math.max(0, sec);
  if (sec < 5) return 'just now';
  if (sec < 60) return `${Math.floor(sec)} s ago`;
  if (sec < 3600) return `${Math.floor(sec / 60)} min ago`;
  return `${Math.floor(sec / 3600)} h ${Math.floor(sec % 3600 / 60)} min ago`;
}
function dur(sec) {
  sec = Math.max(0, Math.floor(sec));
  const m = Math.floor(sec / 60), s = sec % 60;
  return m ? `${m} min ${String(s).padStart(2, '0')} s` : `${s} s`;
}
function mmss(sec) { sec = Math.max(0, Math.floor(sec)); return Math.floor(sec / 60) + ':' + String(sec % 60).padStart(2, '0'); }
function clock(wall) { return new Date(wall * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}); }
function clockSec(wall) { return new Date(wall * 1000).toLocaleTimeString(); }
function initials(name) {
  const p = String(name).replace(/[^\p{L}\p{N} ]/gu, '').trim().split(/\s+/).filter(Boolean);
  if (!p.length) return '?';
  return (p.length > 1 ? p[0][0] + p[p.length - 1][0] : p[0].slice(0, 2)).toUpperCase();
}
async function post(path, body) {
  const opt = {method: 'POST'};
  if (body !== undefined) { opt.headers = {'Content-Type': 'application/json'}; opt.body = JSON.stringify(body); }
  return fetch(path, opt);
}
const ICON = {
  pin: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s-6.5-5.6-6.5-11a6.5 6.5 0 0 1 13 0c0 5.4-6.5 11-6.5 11Z"/><circle cx="12" cy="10" r="2.3"/></svg>',
  phone: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 4h3.5l1.7 4.3-2.2 1.4a11 11 0 0 0 6.3 6.3l1.4-2.2L20 15.5V19a1.5 1.5 0 0 1-1.6 1.5A16.5 16.5 0 0 1 3.5 5.6 1.5 1.5 0 0 1 5 4Z"/></svg>',
  end: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3.5 13.5c4.7-4 12.3-4 17 0l-1.8 2.6-3.4-1.3v-2.4a10 10 0 0 0-6.6 0v2.4l-3.4 1.3Z"/></svg>',
};

/* ------------------------------------------------------------ sound */
function sndLabel() {
  $('snd').setAttribute('aria-pressed', sound ? 'true' : 'false');
  $('sndtext').textContent = sound ? 'Sound on' : 'Sound off';
}
$('snd').onclick = () => {
  sound = !sound;
  try { localStorage.setItem('snd', sound ? '1' : '0'); } catch (e) { /* ignore */ }
  if (sound && !actx) actx = new (window.AudioContext || window.webkitAudioContext)();
  sndLabel();
};
function beep(f) {
  if (!sound || !actx) return;
  const o = actx.createOscillator(), g = actx.createGain();
  o.frequency.value = f; o.connect(g); g.connect(actx.destination); g.gain.value = .15;
  o.start(); o.stop(actx.currentTime + .25);
}
sndLabel();

/* ------------------------------------------------------------ model */
function anchorMac(s, aid) { return (s.anchors.find(a => a.id === aid) || {}).mac; }
function place(s, aid) {
  // {room, anchor}: the room name typed under Setup, else "Anchor N".
  if (aid === null || aid === undefined) return null;
  const room = (s.rooms || {})[anchorMac(s, aid)];
  return room ? {room, anchor: `Anchor ${aid}`} : {room: `Anchor ${aid}`, anchor: ''};
}
function wname(s, id) { return (s.wnames || {})[id] || `Wearable ${id}`; }
function anchorHealth(a) {
  const age = a.hello_age;
  if (!a.connected && (age === null || age > 10)) return ['alert', 'Lost'];
  if (age === null) return ['warn', 'No hello yet'];
  if (age > 10) return ['alert', 'Lost'];
  if (age > 5) return ['warn', 'Late'];
  if (a.rssi !== null && a.rssi < -80) return ['alert', 'Weak link'];
  if (a.rssi !== null && a.rssi < -70) return ['warn', 'Fair link'];
  if (a.q > 0) return ['warn', 'Backlog'];
  return ['ok', 'Healthy'];
}
function rootOk(s) { return s.serial_ok && s.line_age !== null && s.line_age <= 12; }
function systemHealth(s) {
  const hs = s.anchors.map(a => [a, anchorHealth(a)]);
  const bad = hs.filter(x => x[1][0] === 'alert'), warn = hs.filter(x => x[1][0] === 'warn');
  if (!rootOk(s)) return {cls: 'alert', text: 'Hub offline', hs, bad};
  if (!hs.length) return {cls: 'warn', text: 'No anchors yet', hs, bad};
  if (bad.length) return {cls: 'alert', text: `${bad.length} anchor${bad.length > 1 ? 's' : ''} down`, hs, bad};
  if (warn.length) return {cls: 'warn', text: 'Weak signal', hs, bad};
  return {cls: 'ok', text: 'All systems normal', hs, bad};
}

// One resident per wearable the hub knows: heard on the mesh, named, or with contacts.
function residents(s) {
  const byId = {};
  for (const w of s.wearables) byId[String(w.id)] = w;
  const ids = new Set([...Object.keys(byId), ...Object.keys(s.wnames || {}),
    ...Object.keys((s.contacts || {}).wearables || {}), ...s.alerts.map(x => String(x.w)), ...(s.known || []).map(String)]);
  const gone = new Set((s.removed || []).map(String)); // removed from the system, not heard since
  return [...ids].filter(id => /^\d+$/.test(id) && (byId[id] || !gone.has(id))).map(id => {
    const w = byId[id] || null;
    const open = s.alerts.filter(x => String(x.w) === id && !x.acked);
    const r = {id, w, name: wname(s, id), open: open[open.length - 1] || null,
      alerts: s.alerts.filter(x => String(x.w) === id).reverse()};
    Object.assign(r, residentStatus(s, r));
    return r;
  }).sort((a, b) => GROUP[a.cls] - GROUP[b.cls] || a.id - b.id);
}
// Card order: alerts and calls first, then needs attention (yellow), then OK
// (green), offline last; within a group by wearable number, so a card keeps
// its place while its status holds.
const GROUP = {alert: 0, info: 1, warn: 2, ok: 3, off: 4};

function inCall(w) { return !!(w && w.call && !w.call.final && LIVE_CALL.includes(w.call.phase)); }
function noVoice(s, w) { return !!(w && w.call && w.call.phase === 'NO_VOICE' && s.now - w.call.wall < NO_VOICE_SHOW_S); }
function residentStatus(s, r) {
  const w = r.w;
  if (r.open) return {chip: r.open.kind === 'SOS' ? 'SOS' : r.open.kind === 'REMINDER' ? 'PLEASE CALL' : 'FALL', cls: 'alert', rank: 0};
  if (inCall(w)) return {chip: 'CALL IN PROGRESS', cls: 'info', rank: 1};
  if (noVoice(s, w)) return {chip: 'NO VOICE LINK', cls: 'warn', rank: 2};
  if (!w || w.state !== 'attached' || w.seen_age > OFFLINE_S) return {chip: 'OFFLINE', cls: 'off', rank: 5};
  if (w.worn === false && w.worn_fresh && w.worn_for >= s.not_worn_s) return {chip: 'NOT WORN', cls: 'warn', rank: 3};
  const b = w.batt;
  if (b && w.batt_fresh && (b.chg === 'fault' || (b.chg === 'discharging' && b.pct <= s.low_batt_pct)))
    return {chip: 'LOW BATTERY', cls: 'warn', rank: 4};
  return {chip: 'OK', cls: 'ok', rank: 6};
}

function whereOf(s, r) {
  // [main line, small line] for a resident's location.
  const w = r.w, x = r.open;
  if (x && x.located) { const p = place(s, x.anchor); return [p.room, p.anchor]; }
  if (x && x.anchor === null && x.sources.includes('phone')) return ['Away from the building', 'heard by the relay phone'];
  if (!w) return ['Not seen yet', ''];
  if (w.state === 'attached') {
    const p = place(s, w.anchor);
    return p ? [p.room, [p.anchor, inCall(w) ? 'in a call' : ''].filter(Boolean).join(' · ')] : ['Unknown', ''];
  }
  if (w.state === 'lost') return ['Out of range', 'no anchor hears it'];
  return ['Not connected', ''];
}

function battFact(s, w) {
  const b = w && w.batt;
  if (!b) return {v: '—', cls: 'mutedv'};
  // A battery icon (vendor/battery-icons.js), not a percentage: the ADC and the
  // cell curve are too rough for one. The % and voltage are in the tooltip (and
  // the System tab).
  const pct = Math.max(0, Math.min(100, b.pct));
  const n = battLevel(pct);
  const chg = b.chg === 'charging' || b.chg === 'full';
  const tip = `${chg ? (b.chg === 'full' ? 'Charged · ' : 'Charging · ') : ''}${pct}% · ${(b.mv / 1000).toFixed(2)} V`;
  const bar = `<span class="batt${chg ? ' chg' : ''}" title="${tip}" aria-label="battery ${
    b.chg === 'charging' ? 'charging' : `${n} of 4 bars`}">${battIcon(b.chg === 'charging' ? 'charging' : b.chg === 'full' ? 4 : n)}</span>`;
  if (!w.batt_fresh) return {v: `${bar} (old)`, cls: 'mutedv'};
  if (b.chg === 'fault') return {v: `<span class="batt" title="Charger fault · ${tip}">${battIcon('warning')}Fault</span>`, cls: 'alert'};
  if (chg) return {v: bar, cls: ''};
  return {v: bar, cls: b.chg === 'discharging' && pct <= s.low_batt_pct ? 'warn' : ''};
}
function wornFact(s, w) {
  if (!w || w.worn === undefined || w.worn === null) return {v: '—', cls: 'mutedv'};
  if (!w.worn_fresh) return {v: w.worn ? 'Yes (old)' : 'No (old)', cls: 'mutedv'};
  if (w.worn) return {v: 'Yes', cls: ''};
  return {v: `No · ${mmss(w.worn_for)}`, cls: w.worn_for >= s.not_worn_s ? 'warn' : ''};
}
function seenFact(s, w) {
  if (!w) return {v: 'Never', cls: 'mutedv'};
  if (inCall(w)) return {v: 'In a call', cls: ''};
  return {v: ago(w.seen_age), cls: w.seen_age > OFFLINE_S ? 'warn' : ''};
}

/* ------------------------------------------------------------ residents view */
function renderResidents(s, rs) {
  const need = rs.filter(r => r.rank < 6).length, alerts = rs.filter(r => r.cls === 'alert').length;
  let h = `<span class="title">Residents</span>`;
  if (rs.length) {
    h += `<span class="count"><b>${rs.length}</b> wearing SafeNet</span>`;
    if (alerts) h += `<span class="count"><span class="dot alert"></span><b>${alerts}</b> active alert${alerts > 1 ? 's' : ''}</span>`;
    if (need - alerts) h += `<span class="count"><span class="dot warn"></span><b>${need - alerts}</b> need${need - alerts > 1 ? '' : 's'} attention</span>`;
    if (!need) h += `<span class="count"><span class="dot ok"></span>Everyone is OK</span>`;
  }
  $('summary').innerHTML = h;
  if (!rs.length) {
    $('grid').innerHTML = `<div class="empty"><strong>No residents yet</strong>Turn a wearable on near an anchor, or set one up under Setup.</div>`;
    return;
  }
  $('grid').innerHTML = rs.map(r => {
    const [where, sub] = whereOf(s, r), w = r.w;
    const batt = battFact(s, w), worn = wornFact(s, w), seen = seenFact(s, w);
    let note = '';
    if (r.open && r.open.kind === 'REMINDER') note = `<div class="card-note">${esc(remindLabel(r.open.rid))} reminder ${esc(r.open.why)}: call them</div>`;
    else if (r.open) note = `<div class="card-note">${esc(r.open.kind === 'SOS' ? 'Help button pressed' : 'Fall detected')} ${esc(ago(r.open.age))}</div>`;
    else {
      const rm = w && w.remind;
      if (rm && (rm.status === 'played' || s.now - rm.t < 300)) {
        const what = remindLabel(rm.id);
        note = rm.status === 'played' ? `<div class="card-note">${esc(what)} reminder playing · waiting for green</div>`
          : rm.status === 'confirmed' ? `<div class="card-note okv">${esc(what)} confirmed by the resident ✓</div>`
          : rm.status === 'failed' ? `<div class="card-note warnv">${esc(what)} reminder not delivered</div>`
          : rm.status === 'missed' ? '' : `<div class="card-note">${esc(what)} reminder sending…</div>`;
      }
    }
    return `<button class="card s-${r.cls}" data-open="${esc(r.id)}" aria-label="${esc(r.name)}: ${esc(r.chip)}">
      <div class="card-head"><div class="avatar" aria-hidden="true">${esc(initials(r.name))}</div>
        <div class="who"><div class="name">${esc(r.name)}</div><div class="sub">Wearable ${esc(r.id)}</div></div></div>
      <span class="chip big ${r.cls}"><span class="dot"></span>${esc(r.chip)}</span>
      <div class="loc">${ICON.pin}<span>${esc(where)}</span>${sub ? `<span class="anchor">${esc(sub)}</span>` : ''}</div>
      ${note}
      <dl class="facts">
        <div><dt>Battery</dt><dd class="${batt.cls}">${batt.v}</dd></div>
        <div><dt>Worn</dt><dd class="${worn.cls}">${esc(worn.v)}</dd></div>
        <div><dt>Last seen</dt><dd class="${seen.cls}">${esc(seen.v)}</dd></div>
      </dl></button>`;
  }).join('');
}
$('grid').onclick = e => { const b = e.target.closest('[data-open]'); if (b) openDrawer(b.dataset.open); };

/* ------------------------------------------------------------ takeover */
function renderTakeover(s, rs) {
  const open = s.alerts.filter(x => !x.acked);
  const cur = open[open.length - 1];
  if (!cur) { $('takeover').hidden = true; return; }
  $('takeover').hidden = false;
  $('tokind').textContent = cur.kind === 'SOS' ? 'SOS — help button pressed'
    : cur.kind === 'REMINDER' ? `${remindLabel(cur.rid)} reminder ${cur.why}` : 'Fall detected';
  $('towho').textContent = wname(s, cur.w);
  let where;
  if (cur.located) { const p = place(s, cur.anchor); where = `${esc(p.room)}${p.anchor ? ` <span class="anchor">${esc(p.anchor)}</span>` : ''}`; }
  else if (cur.anchor === null && cur.sources.includes('phone')) where = `Away from the building <span class="anchor">heard by the relay phone${phoneWhere(cur)}</span>`;
  else where = 'Locating…';
  $('towhere').innerHTML = where;
  $('towhen').textContent = `${dur(cur.age)} ago · at ${clock(cur.wall)} · Wearable ${cur.w}`;
  const w = s.wearables.find(x => String(x.id) === String(cur.w));
  const note = $('tonote');
  if (cur.kind === 'REMINDER') { note.className = 'to-note'; note.textContent = `They did not press green. Please call them (Call in their panel), or check on them in person.`; note.hidden = false; }
  else if (noVoice(s, w)) { note.className = 'to-note'; note.textContent = 'No voice link: the wearable cannot take a call here. Go in person.'; note.hidden = false; }
  else if (inCall(w)) { note.className = 'to-note info'; note.textContent = `Voice call: ${CALL_TEXT[w.call.phase] || w.call.phase}`; note.hidden = false; }
  else note.hidden = true;
  $('tomore').textContent = open.length > 1 ? `${open.length - 1} more unacknowledged alert${open.length > 2 ? 's' : ''} after this one` : '';
  $('toack').dataset.n = cur.n;
  $('toack').disabled = ackBusy;
  if (Math.floor(cur.age) % 3 === 0) beep(988);
}
$('toack').onclick = async () => {
  const n = $('toack').dataset.n; if (!n) return;
  ackBusy = true; $('toack').disabled = true;
  try { await fetch('ack/' + n, {method: 'POST'}); } catch (e) { /* next tick shows it */ }
  ackBusy = false; tick();
};
// Phone relay alerts carry the phone's last known position (it may be missing or old).
function phoneWhere(x) {
  if (x.lat == null || x.lon == null) return '';
  const q = (+x.lat).toFixed(6) + ',' + (+x.lon).toFixed(6);
  return ` · <a href="https://maps.google.com/?q=${q}" target="_blank" rel="noopener">map ±${+x.accuracy_m || '?'} m</a>`;
}
function alertState(x) { return x.cancelled ? 'cancelled by the wearer' : x.acked ? 'acknowledged' : 'OPEN'; }

/* ------------------------------------------------------------ top bar */
function renderTop(s) {
  const site = s.site && s.site.name;
  $('site').textContent = site || '';
  const h = systemHealth(s);
  $('healthdot').className = 'dot ' + h.cls;
  $('healthtext').textContent = h.text;
  const nowBad = new Set(h.bad.map(x => x[0].mac));
  for (const m of nowBad) if (!lastBad.has(m)) beep(330);
  lastBad = nowBad;
  if (!$('healthpop').hidden) renderHealthPop(s, h);
}
function renderHealthPop(s, h) {
  h = h || systemHealth(s);
  let p = `<h3>System health</h3>
    <div class="kv"><span>Hub (root)</span><span>${rootOk(s) ? '<span class="pill ok">Connected</span>' : '<span class="pill alert">Silent</span>'}</span></div>
    <div class="kv"><span>Last message</span><span>${esc(ago(s.line_age))}</span></div>`;
  p += h.hs.map(([a, [c, t]]) => `<div class="kv"><span>${esc(a.id ? 'Anchor ' + a.id : a.mac)}${s.rooms[a.mac] ? ' · ' + esc(s.rooms[a.mac]) : ''}</span><span class="pill ${c}">${esc(t)}</span></div>`).join('')
    || '<div class="kv"><span>Anchors</span><span>none heard yet</span></div>';
  p += `<div class="kv"><span>Alerts out</span><span>${esc(s.notify || 'off')}</span></div>`;
  p += `<a class="more" href="#system">Open System →</a>`;
  $('healthpop').innerHTML = p;
}
$('health').onclick = e => {
  e.stopPropagation();
  const pop = $('healthpop'); pop.hidden = !pop.hidden;
  $('health').setAttribute('aria-expanded', String(!pop.hidden));
  if (!pop.hidden && S) renderHealthPop(S);
};
document.addEventListener('click', e => {
  if (!$('healthpop').hidden && !e.target.closest('.health-wrap')) { $('healthpop').hidden = true; $('health').setAttribute('aria-expanded', 'false'); }
});

/* ------------------------------------------------------------ drawer */
function openDrawer(id) {
  drawerId = String(id);
  if (location.hash !== '#r/' + drawerId) history.replaceState(null, '', '#r/' + drawerId);
  $('drawer').hidden = $('scrim').hidden = false;
  buildDrawer();
  if (S) updateDrawer(S);
}
function closeDrawer() {
  drawerId = null;
  $('drawer').hidden = $('scrim').hidden = true;
  if (location.hash.startsWith('#r/')) history.replaceState(null, '', '#residents');
}
$('dclose').onclick = closeDrawer;
$('scrim').onclick = closeDrawer;
document.addEventListener('keydown', e => { if (e.key === 'Escape' && drawerId) closeDrawer(); });

// The drawer's forms are built once per opening; only the live parts are redrawn
// each poll, so typing is never interrupted.
function buildDrawer() {
  const id = drawerId, s = S || {wnames: {}};
  drawerFilled = !!S;
  $('dbody').innerHTML = `
    <section class="sect"><div class="status-line"><span id="dchip"></span><span class="muted" id="dwhere"></span></div>
      <dl class="facts" style="margin-top:16px" id="dfacts"></dl></section>
    <section class="sect"><h3>Voice call</h3>
      <div class="btn-row"><button class="btn primary" id="dcall">${ICON.phone}Call ${esc(wname(s, id))}</button>
        <button class="btn danger" id="dend">${ICON.end}End call</button></div>
      <div class="call-state" id="dcallst"></div><div class="msg" id="dcallmsg"></div></section>
    <section class="sect"><h3>Send reminder</h3>
      <div class="remind-btns">${Object.entries(REMIND).map(([k, v]) =>
        `<button class="btn" data-remind="${k}">${esc(v.label)}<small>${esc(v.sub)}</small></button>`).join('')}</div>
      <div class="remind-state" id="dremind" role="status"></div></section>
    <section class="sect"><h3>Reminder schedule</h3>
      <div class="muted" style="font-size:14px" id="dschednow"></div>
      <form class="stack" id="dsched" autocomplete="off">
        <div id="dslots"></div>
        <div class="btn-row"><button class="btn" type="button" id="dslotadd">Add a time</button></div>
        <div class="row-form"><label class="field"><span>Setup PIN</span><input id="dspin" type="password" inputmode="numeric" autocomplete="off"></label>
          <button class="btn primary" type="submit">Save schedule</button></div>
        <div class="muted" style="font-size:14px">Sent every day at these times. The wearable repeats it until the resident presses green.</div>
      </form>
      <div class="msg" id="dsmsg"></div></section>
    <section class="sect"><h3>Recent alerts</h3><div class="alist" id="dalerts"></div></section>
    <section class="sect"><h3>Name</h3>
      <form class="row-form" id="dnameform" autocomplete="off">
        <label class="field"><span>Resident's name</span><input id="dnamein" maxlength="40" placeholder="e.g. Margaret Lee" value="${esc((s.wnames || {})[id] || '')}"></label>
        <button class="btn" type="submit">Save</button></form>
      <div class="msg" id="dnamemsg"></div></section>
    <section class="sect"><h3>Family contacts</h3>
      <div class="calls-to" id="dcallsto"></div>
      <form class="stack" id="dcontacts" autocomplete="off">
        <label class="field"><span>Phone numbers, in calling order (one per line)</span>
          <textarea id="dnums" placeholder="+17345550101&#10;+17345550102"></textarea></label>
        <label class="field"><span>Site numbers</span><select id="dsite">${Object.entries(SITE_LIST).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join('')}</select></label>
        <div class="row-form"><label class="field"><span>Setup PIN</span><input id="dpin" type="password" inputmode="numeric" autocomplete="off"></label>
          <button class="btn primary" type="submit">Save numbers</button></div>
        <div class="muted" style="font-size:14px">Saving replaces all of this resident's numbers. Numbers are never shown in full.</div>
      </form>
      <div class="msg" id="dcmsg"></div></section>
    <section class="sect"><h3>Remove from the system</h3>
      <div class="muted" style="font-size:14px">For a wearable that was erased or set up again somewhere else. The hub forgets its name, family numbers, reminders and call key, and the phone app stops watching it. If it is heard again it comes back as an unnamed wearable.</div>
      <form class="row-form" id="dremove" autocomplete="off">
        <label class="field"><span>Setup PIN</span><input id="drpin" type="password" inputmode="numeric" autocomplete="off"></label>
        <button class="btn danger" type="submit">Remove Wearable ${esc(id)}</button></form>
      <div class="msg" id="drmsg"></div></section>`;
  const c = ((s.contacts || {}).wearables || {})[id];
  if (c) $('dsite').value = c.site_list;
  const slotRow = (sl = {at: '08:00', id: 1}) => `<div class="row-form slot">
      <label class="field"><span>Time</span><input type="time" class="sat" value="${esc(sl.at)}" required></label>
      <label class="field"><span>Reminder</span><select class="sid">${Object.entries(REMIND).map(([k, v]) =>
        `<option value="${k}"${+k === sl.id ? ' selected' : ''}>${esc(v.label)}</option>`).join('')}</select></label>
      <button class="btn" type="button" data-slotdel>Remove</button></div>`;
  $('dslots').innerHTML = ((s.schedule || {})[id] || []).map(slotRow).join('');
  $('dslotadd').onclick = () => $('dslots').insertAdjacentHTML('beforeend', slotRow());
  $('dslots').onclick = e => { const b = e.target.closest('[data-slotdel]'); if (b) b.closest('.slot').remove(); };
  $('dsched').onsubmit = async e => {
    e.preventDefault();
    const m = $('dsmsg');
    const items = [...$('dslots').querySelectorAll('.slot')].map(x => ({at: x.querySelector('.sat').value, id: +x.querySelector('.sid').value}));
    try {
      const r = await post('schedule', {id: +id, pin: $('dspin').value, items});
      if (r.ok) { m.className = 'msg okm'; m.textContent = items.length ? 'Schedule saved.' : 'Schedule cleared.'; $('dspin').value = ''; }
      else { m.className = 'msg err'; m.textContent = (await r.text()) || 'Error ' + r.status; }
    } catch (err) { m.className = 'msg err'; m.textContent = 'Dashboard not reachable.'; }
    tick();
  };

  $('dcall').onclick = () => callCmd('call');
  $('dend').onclick = () => callCmd('end');
  $('dbody').querySelectorAll('[data-remind]').forEach(b => b.onclick = () => sendRemind(+b.dataset.remind));
  const nameCheck = () => {
    const name = $('dnamein').value, h = wearerHolder(S, [id], name);
    const ok = flagTaken($('dnamein'), h ? `Wearable ${h} is already called "${name.trim()}": pick another name` : '');
    $('dnameform').querySelector('button[type=submit]').disabled = !ok;
    return ok;
  };
  $('dnamein').oninput = nameCheck;
  nameCheck();
  $('dnameform').onsubmit = async e => {
    e.preventDefault();
    if (!nameCheck()) return;
    const name = $('dnamein').value.trim(), m = $('dnamemsg');
    try {
      const r = await post('wearer', {id: +id, name});
      m.className = r.ok ? 'msg okm' : 'msg err';
      m.textContent = r.ok ? 'Saved.' : (await r.text()) || 'Could not save.';
    } catch (err) { m.className = 'msg err'; m.textContent = 'Dashboard not reachable.'; }
    tick();
  };
  $('dremove').onsubmit = async e => {
    e.preventDefault();
    const m = $('drmsg');
    if (!confirm(`Remove ${wname(s, id)} (Wearable ${id}) from the system? Its name, family numbers and reminders are deleted.`)) return;
    try {
      const r = await post('wearer/remove', {id: +id, pin: $('drpin').value});
      if (r.ok) { closeDrawer(); tick(); return; }
      m.className = 'msg err'; m.textContent = (await r.text()) || 'Error ' + r.status;
    } catch (err) { m.className = 'msg err'; m.textContent = 'Dashboard not reachable.'; }
  };
  $('dcontacts').onsubmit = async e => {
    e.preventDefault();
    const m = $('dcmsg');
    const body = {id: +id, pin: $('dpin').value, site_list: $('dsite').value,
      numbers: $('dnums').value.split(/[\n,;]+/).map(x => x.trim()).filter(Boolean)};
    try {
      const r = await post('wearer/calls', body);
      if (r.ok) { m.className = 'msg okm'; m.textContent = 'Numbers saved.'; $('dnums').value = ''; $('dpin').value = ''; }
      else { m.className = 'msg err'; m.textContent = (await r.text()) || 'Error ' + r.status; }
    } catch (err) { m.className = 'msg err'; m.textContent = 'Dashboard not reachable.'; }
    tick();
  };
}
async function callCmd(what) {
  const m = $('dcallmsg');
  try {
    const r = await fetch(`${what}/${drawerId}`, {method: 'POST'});
    m.className = r.ok ? 'msg' : 'msg err';
    m.textContent = r.ok ? (what === 'call' ? 'Calling…' : 'Ending the call…') : 'The hub is not connected: nothing was sent.';
  } catch (e) { m.className = 'msg err'; m.textContent = 'Dashboard not reachable.'; }
  tick();
}
async function sendRemind(rid) {
  const id = drawerId;
  pendingRemind[id] = {id: rid, t: S ? S.now : Date.now() / 1000, err: ''};
  if (S) updateDrawer(S);
  try {
    const r = await post('remind/' + id, {id: rid});
    if (!r.ok) pendingRemind[id].err = r.status === 503 ? 'The hub is not connected: nothing was sent.' : (await r.text()) || 'Error ' + r.status;
  } catch (e) { pendingRemind[id].err = 'Dashboard not reachable.'; }
  tick();
}
function remindHtml(s, id, w) {
  const srv = w && w.remind, loc = pendingRemind[id];
  if (loc && loc.err) return `<span class="tag err">Failed</span><span>${esc(loc.err)}</span>`;
  let rm = srv;
  if (loc && (!srv || srv.t < loc.t - 1)) rm = {id: loc.id, status: 'requested', t: loc.t};
  if (!rm) return '<span class="muted">The resident hears the reminder on their wearable.</span>';
  const what = remindLabel(rm.id);
  const age = s.now - rm.t;
  if (rm.status === 'confirmed') return `<span class="tag okv">Confirmed ✓</span><span>${esc(what)} · the resident pressed green ${esc(ago(age))}</span>`;
  if (rm.status === 'missed') return `<span class="tag err">Not confirmed</span><span>${esc(what)}: no green press in 15 min. Please call them.</span>`;
  if (rm.status === 'played') return `<span class="tag pend">Playing</span><span>${esc(what)} · repeats every 2 min until they press green${rm.a ? ` · via Anchor ${rm.a}` : ''}</span>`;
  if (rm.status === 'failed') return `<span class="tag err">Failed</span><span>${esc(what)}: the wearable did not confirm within 60 s</span>`;
  if (rm.status === 'requested' && age > 10) return `<span class="tag err">No reply</span><span>${esc(what)}: the hub did not confirm sending it</span>`;
  return `<span class="spinner" aria-hidden="true"></span><span class="tag pend">${rm.status === 'sent' ? 'Sent' : 'Sending'}</span><span>${esc(what)} · waiting for the wearable…</span>`;
}
function updateDrawer(s) {
  if (!drawerId) return;
  const id = drawerId;
  const r = residents(s).find(x => x.id === id) || {id, w: null, name: wname(s, id), open: null, alerts: [], chip: 'OFFLINE', cls: 'off'};
  const w = r.w;
  $('dname').textContent = r.name;
  $('dsub').textContent = `Wearable ${id}`;
  $('dchip').innerHTML = `<span class="chip big ${r.cls}"><span class="dot"></span>${esc(r.chip)}</span>`;
  const [where, sub] = whereOf(s, r);
  $('dwhere').textContent = sub ? `${where} · ${sub}` : where;
  const batt = battFact(s, w), worn = wornFact(s, w), seen = seenFact(s, w);
  $('dfacts').innerHTML = `<div><dt>Battery</dt><dd class="${batt.cls}">${batt.v}</dd></div>
    <div><dt>Worn</dt><dd class="${worn.cls}">${esc(worn.v)}</dd></div>
    <div><dt>Last seen</dt><dd class="${seen.cls}">${esc(seen.v)}</dd></div>`;
  const c = w && w.call;
  $('dcallst').innerHTML = c ? `<b>${esc(CALL_TEXT[c.phase] || c.phase)}</b>${c.anchor ? ` · Anchor ${c.anchor}` : ''} · ${esc(ago(s.now - c.wall))}` : 'No call.';
  $('dremind').innerHTML = remindHtml(s, id, w);
  const sl = (s.schedule || {})[id] || [];
  $('dschednow').textContent = sl.length ? 'Every day: ' + sl.map(x => `${x.at} ${remindLabel(x.id).toLowerCase()}`).join(' · ') : 'No scheduled reminders.';
  $('dalerts').innerHTML = r.alerts.length ? r.alerts.slice(0, 8).map(x => {
    const p = x.located ? place(s, x.anchor) : null;
    return `<div class="aitem"><span><span class="k ${x.acked ? '' : 'alertv'}">${esc(x.kind)}</span> · ${esc(p ? p.room : x.anchor === null && x.sources.includes('phone') ? 'via relay phone' : 'locating…')}${phoneWhere(x)}</span>
      <span class="r">${esc(clock(x.wall))} · ${esc(alertState(x))}</span></div>`;
  }).join('') : '<span class="muted">No alerts.</span>';
  const cw = ((s.contacts || {}).wearables || {})[id] || {numbers: [], site_list: 'if_empty', calls: (s.contacts || {}).site || []};
  $('dcallsto').innerHTML = (cw.calls.length ? `A fall calls <b>${esc(cw.calls.join(' → '))}</b>` : '<span class="nobody">A fall calls nobody.</span>')
    + `<div class="muted" style="font-size:14px">${esc(SITE_LIST[cw.site_list] || cw.site_list)}${(s.contacts || {}).pin_set ? '' : ' · set a setup PIN on the hub first (python3 tools/sn_contacts.py pin)'}</div>`;
}

/* ------------------------------------------------- names and numbers in use */
// Two wearables (or anchors) with one name or number get mixed up: on the page,
// in alerts and in calls. A box holding one that's taken turns red, says who
// has it, and its button is off; the hub refuses it too (409).
function sameName(n) { return String(n || '').trim().split(/\s+/).filter(Boolean).join(' ').toLowerCase(); }
function wearerHolder(s, skip, name) {
  const key = sameName(name), not = new Set(skip.filter(x => x !== null && x !== undefined && x !== '').map(String));
  if (!key) return null;
  for (const [w, n] of Object.entries((s && s.wnames) || {})) if (!not.has(w) && sameName(n) === key) return w;
  return null;
}
function roomHolder(s, mac, name) {
  const key = sameName(name);
  if (!key) return null;
  for (const [m, r] of Object.entries((s && s.rooms) || {})) {
    if (m === mac || sameName(r) !== key) continue;
    const a = ((s && s.anchors) || []).find(x => x.mac === m);
    return a && a.id ? `Anchor ${a.id}` : `the anchor ${m}`;
  }
  return null;
}
function flagTaken(input, why) {
  // Red box plus the reason under it; why = '' clears both.
  input.classList.toggle('taken', !!why);
  input.setAttribute('aria-invalid', why ? 'true' : 'false');
  const host = input.closest('.field') || input.closest('.room-row') || input.parentElement;
  let m = host.querySelector(':scope > .taken-msg');
  if (why && !m) { m = document.createElement('div'); m.className = 'taken-msg'; host.appendChild(m); }
  if (m) { m.textContent = why || ''; m.hidden = !why; }
  return !why;
}

/* ------------------------------------------------------------ setup view */
let setupTyping = false, snames = {}, sids = {};
const ID_RANGE = {anchor: [1, 63], wearable: [64, 254]};
function stitle(b) {
  const r = b.role ? b.role[0].toUpperCase() + b.role.slice(1) : 'Board';
  return {checking: 'Checking a new board…', ready: `New ${b.role || 'board'} ready to set up`, other: `${r} from another site`,
    already: `${r} ${b.new_id} is already set up`, working: b.resetting ? `Factory resetting ${b.role || 'board'}…` : `Setting up ${b.role} ${b.new_id ?? ''}…`,
    done: `${r} ${b.new_id} is set up ✓`, failed: 'Setup failed', no_reply: 'Board needs new firmware',
    busy: 'Board in use', unsupported: 'Not set up here'}[b.state] || b.state;
}
function sbody(b, site) {
  const id = b.new_id; let h = '';
  if (b.state === 'ready' || b.state === 'other') {
    if (!site) return '<div class="muted">Name this hub first.</div>';
    const [lo, hi] = ID_RANGE[b.role] || [1, 254];
    h += `<label class="field"><span>${esc(b.role === 'wearable' ? 'Wearable' : 'Anchor')} number (${lo} to ${hi})</span><input type="number" min="${lo}" max="${hi}" data-sid="${esc(b.port)}" value="${esc(sids[b.port] ?? id)}"></label>`;
    if (b.role === 'wearable') h += `<label class="field"><span>Who will wear it? (optional)</span><input data-sname="${esc(b.port)}" value="${esc(snames[b.port] || '')}"></label>`;
    if (b.state === 'other') h += `<div class="muted">${esc(b.msg)}. Setting it up here moves it to this hub.</div>`;
    h += `<button class="btn primary block" data-sgo="${esc(b.port)}" data-move="${b.state === 'other' ? 1 : 0}">${b.state === 'other' ? 'Move it here and set up' : 'Set up'}</button>`;
    h += '<div class="muted" style="font-size:13px">Keep it plugged in: it restarts once (about 5 s).</div>';
  } else if (b.state === 'working') h += '<div class="muted">Keep it plugged in.</div>';
  else if (b.state === 'done') h += `<div>${b.role === 'wearable' ? 'Unplug it and put it on.' : 'Unplug it and put it in its room.'}</div>`;
  else if (b.state === 'already') h += '<div class="muted">Nothing to do. Unplug it whenever you like.</div>';
  else if (b.state === 'failed') h += `<div class="msg err">${esc(b.msg)}</div><button class="btn" data-sretry="${esc(b.port)}">Try again</button>`;
  else if (b.state === 'no_reply') h += '<div class="muted">It doesn\'t answer: its firmware is older than guided setup. Flash the current SafeNet image, then plug it in again.</div>';
  else if (b.msg) h += `<div class="muted">${esc(b.msg)}</div>`;
  if (b.role && b.state !== 'working' && b.state !== 'checking' && b.state !== 'unsupported' && b.state !== 'no_reply' && b.state !== 'busy')
    h += `<button class="btn danger" data-sreset="${esc(b.port)}" data-srole="${esc(b.role)}" data-sid0="${esc(b.id ?? '')}">Factory reset</button>`;
  if (b.esp && b.esp.text && b.state !== 'working') h += `<div class="esp ${b.esp.state === 'ok' && b.esp.mesh ? 'okv' : ''}">ESP32: ${esc(b.esp.text.replace(/^its ESP32 /, ''))}</div>`;
  if (b.steps && b.steps.length) h += '<ol>' + b.steps.map(x => `<li>${esc(x)}</li>`).join('') + '</ol>';
  return h;
}
function renderSetup(s) {
  const st = s.setup || {};
  if (setupTyping) return;
  const site = st.site || s.site;
  let sc;
  if (site && site.name !== undefined && (site.company || site.name)) {
    sc = `<div class="panel sitebox"><div class="avatar" aria-hidden="true">${esc(initials(site.name || 'Hub'))}</div>
      <div><div class="big">${esc(site.name || 'This hub')}</div>
      <div class="sub muted">Company ID ${esc(site.company)}${site.boards !== undefined ? ` · ${site.boards} board${site.boards === 1 ? '' : 's'} set up` : ''}</div></div>
      ${st.ok ? '<button class="btn ghost" id="siterename">Rename</button>' : ''}</div>`;
  } else if (st.ok) {
    sc = `<div class="panel"><p>Boards set up here get this hub's own ID, so they never talk to another home's.</p>
      <div class="row-form"><label class="field"><span>Name this hub</span><input id="sitename" placeholder="e.g. Maple House"></label>
      <button class="btn primary" id="sitego">Create</button></div></div>`;
  } else sc = `<div class="panel muted">Guided setup is off on this hub${st.why ? ` (${esc(st.why)})` : ''}.</div>`;
  $('sitecard').innerHTML = sc;
  const pb = s.phone_base;
  if (pb && $('baseform').hidden) {
    const lan = pb.how === 'lan';
    $('phonebase').innerHTML = `<div class="${lan ? 'warnv' : 'muted'}" style="font-size:14px">Phones send alerts to <b>${esc(pb.url)}</b>${
      lan ? ': this hub\'s own address, which only works on the same network and stops working when it changes. Set the tunnel\'s address.' : pb.how === 'saved' ? ' (checked through the tunnel when it was set)' : ' (SN_PUBLIC_URL)'}
      <button class="btn ghost" type="button" id="basechange">Change</button></div>`;
  }
  const boards = st.boards || [];
  $('setupboards').innerHTML = boards.length ? boards.map(b => {
    const cls = b.state === 'done' || b.state === 'already' ? 'done' : ['failed', 'no_reply', 'busy'].includes(b.state) ? 'bad' : '';
    return `<div class="panel board ${cls}"><div class="meta">${esc(b.port)}${b.board ? ' · ' + esc(b.board) : ''}${b.fw ? ' · fw ' + esc(b.fw) : ''}</div>
      <div class="btitle">${b.state === 'working' || b.state === 'checking' ? '<span class="spinner"></span>' : ''}${esc(stitle(b))}</div>${sbody(b, site)}</div>`;
  }).join('') : `<div class="empty"><strong>No new boards plugged in</strong>${st.ok ? 'Waiting for a USB connection.' : 'Guided setup is off.'}</div>`;
  document.querySelectorAll('#view-setup [data-sname], #view-setup [data-sid], #sitename').forEach(i => {
    i.onfocus = () => setupTyping = true;
    if (i.dataset.sname) i.oninput = () => { snames[i.dataset.sname] = i.value; setupCheck(i.dataset.sname); };
    if (i.dataset.sid) i.oninput = () => { sids[i.dataset.sid] = i.value; setupCheck(i.dataset.sid); };
    i.onblur = () => setTimeout(() => setupTyping = false, 300);
  });
  boards.forEach(b => setupCheck(b.port));
  renderRooms(s);
}
function setupCheck(port) {
  // The setup card's number and name boxes: red when another board has them.
  const b = (((S && S.setup) || {}).boards || []).find(x => x.port === port);
  const n = document.querySelector(`[data-sid="${CSS.escape(port)}"]`);
  const i = document.querySelector(`[data-sname="${CSS.escape(port)}"]`);
  const go = document.querySelector(`[data-sgo="${CSS.escape(port)}"]`);
  if (!b || !n) return true;
  const [lo, hi] = ID_RANGE[b.role] || [1, 254], v = n.value.trim(), want = +v;
  let why = '';
  if (v !== '' && (!/^\d+$/.test(v) || want < lo || want > hi)) why = `Pick a number from ${lo} to ${hi}`;
  else if (v !== '' && want !== b.new_id && (b.taken || []).includes(want))
    why = `${b.role === 'anchor' ? 'Anchor' : 'Wearable'} ${want} is already in use: pick another number`;
  let ok = flagTaken(n, why);
  if (i) {
    const h = wearerHolder(S, [v === '' ? b.new_id : want, b.new_id, b.id], i.value);
    ok = flagTaken(i, h ? `Wearable ${h} is already called "${i.value.trim()}": pick another name` : '') && ok;
  }
  if (go) go.disabled = !ok;
  return ok;
}
async function spost(path, body) {
  try {
    const r = await post(path, body);
    if (!r.ok) alert((await r.text()) || 'Error ' + r.status);
  } catch (e) { alert('Dashboard not reachable'); }
  setupTyping = false; tick();
}
$('view-setup').addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  if (b.id === 'sitego') { const n = $('sitename').value.trim(); if (n) { b.disabled = true; spost('setup/site', {name: n}); } return; }
  if (b.id === 'siterename') {
    const cur = ((S && (S.setup || {}).site) || (S && S.site) || {}).name || '';
    const n = prompt('Name this hub (shown at the top of the page and in the phone app). Leave it empty for no name:', cur);
    if (n !== null && n.trim() !== cur) spost('setup/site', {name: n.trim(), rename: true});
    return;
  }
  if (b.dataset.sgo) {
    const port = b.dataset.sgo;
    const i = document.querySelector(`[data-sname="${CSS.escape(port)}"]`);
    const n = document.querySelector(`[data-sid="${CSS.escape(port)}"]`);
    const want = n ? n.value.trim() : '';
    if (want && !/^\d+$/.test(want)) { alert('The number must be a whole number.'); return; }
    if (!setupCheck(port)) return;
    b.disabled = true;
    spost('setup/start', {port, name: i ? i.value.trim() : '', move: b.dataset.move === '1', id: want === '' ? null : +want})
      .then(() => { delete sids[port]; delete snames[port]; }); return;
  }
  if (b.dataset.sreset) {
    const what = b.dataset.srole === 'anchor' ? 'anchor' : 'wearable';
    if (!confirm(`Factory reset this ${what}${b.dataset.sid0 ? ' (now ' + what + ' ' + b.dataset.sid0 + ')' : ''}?\n\n`
      + `It forgets its number and this hub${what === 'anchor' ? ', and so does its ESP32' : ' and its call key'}, and must be set up again before it works here.`
      + (what === 'anchor' ? ' Until then it may claim anchor number 1 on the mesh: keep it unplugged from power except here.' : ''))) return;
    b.disabled = true; spost('setup/reset', {port: b.dataset.sreset}); return;
  }
  if (b.dataset.sretry) spost('setup/retry', {port: b.dataset.sretry});
});

let roomsEditing = false, roomBad = null; // roomBad: {mac, value, why}, a taken name not saved
function renderRooms(s) {
  if (roomsEditing) return;
  if (roomBad && !s.anchors.some(a => a.mac === roomBad.mac)) roomBad = null;
  $('rooms').innerHTML = s.anchors.length ? s.anchors.map(a => `<div class="room-row">
      <div class="aname">${esc(a.id ? 'Anchor ' + a.id : 'Anchor ?')}<small>${esc(a.mac)}</small></div>
      <input class="text" data-mac="${esc(a.mac)}" placeholder="Room name, e.g. Kitchen" value="${esc(roomBad && roomBad.mac === a.mac ? roomBad.value : (s.rooms || {})[a.mac] || '')}"></div>`).join('')
    : '<span class="muted">No anchors heard yet.</span>';
  const why = (mac, v) => { const h = roomHolder(S, mac, v); return h ? `${h} is already called "${v.trim()}": pick another name` : ''; };
  $('rooms').querySelectorAll('input').forEach(i => {
    if (roomBad && roomBad.mac === i.dataset.mac) flagTaken(i, roomBad.why);
    i.oninput = () => flagTaken(i, why(i.dataset.mac, i.value));
    i.onfocus = () => roomsEditing = true;
    i.onblur = async () => {
      roomsEditing = false;
      const mac = i.dataset.mac, v = i.value.trim(), saved = ((S && S.rooms) || {})[mac];
      const w = why(mac, v);
      if (w) { roomBad = {mac, value: i.value, why: w}; flagTaken(i, w); return; } // kept red, not saved
      if (roomBad && roomBad.mac === mac) roomBad = null;
      flagTaken(i, '');
      if (v !== saved && !(v === '' && !saved)) {
        try {
          const r = await post('room', {mac, name: v});
          if (r.status === 409) { roomBad = {mac, value: i.value, why: await r.text()}; flagTaken(i, roomBad.why); }
        } catch (e) {}
      }
    };
    i.onkeydown = e => { if (e.key === 'Enter') i.blur(); };
  });
}

// The address phones use (the QR's webhook base): checked by the hub before it is saved.
$('view-setup').addEventListener('click', e => {
  if (!e.target.closest('#basechange')) return;
  $('baseurl').value = S && S.phone_base && S.phone_base.how !== 'lan' ? S.phone_base.url : '';
  $('baseform').hidden = false; $('phonebase').innerHTML = ''; $('basemsg').textContent = ''; $('baseurl').focus();
});
$('basecancel').onclick = () => { $('baseform').hidden = true; tick(); };
$('baseform').onsubmit = async e => {
  e.preventDefault();
  const m = $('basemsg');
  m.className = 'msg'; m.textContent = 'Checking it through the tunnel…';
  try {
    const r = await post('setup/public-url', {url: $('baseurl').value.trim(), pin: $('basepin').value});
    if (r.ok) { $('basepin').value = ''; $('baseform').hidden = true; m.textContent = ''; qrData = null; $('qrout').hidden = true; $('qrform').hidden = false; tick(); return; }
    m.className = 'msg err'; m.textContent = (await r.text()) || 'Error ' + r.status;
  } catch (err) { m.className = 'msg err'; m.textContent = 'Dashboard not reachable.'; }
};

// Phone app: the safenet://setup link for the Android relay app, as a QR code.
$('qrform').onsubmit = async e => {
  e.preventDefault();
  const m = $('qrmsg');
  m.className = 'msg'; m.textContent = 'Checking…';
  try {
    const r = await fetch('setup/phone-qr?pin=' + encodeURIComponent($('qrpin').value));
    if (!r.ok) { m.className = 'msg err'; m.textContent = (await r.text()) || 'Error ' + r.status; return; }
    qrData = await r.json();
    showQr('app');
    $('qruri').textContent = qrData.uri;
    $('qrout').hidden = false; $('qrform').hidden = true;
    $('qrpin').value = ''; m.textContent = '';
  } catch (err) { m.className = 'msg err'; m.textContent = 'Dashboard not reachable.'; }
};
// Two codes: the safenet:// link itself (the app's own scanner), or an http
// page on this hub that links to it (stock cameras only show safenet:// as text).
let qrData = null;
function showQr(mode) {
  if (!qrData) return;
  const text = mode === 'camera' && qrData.page ? qrData.page : qrData.uri;
  const qr = qrcode(0, 'M');
  qr.addData(text, 'Byte'); qr.make();
  $('qr').innerHTML = qr.createSvgTag({cellSize: 4, margin: 0, scalable: true, alt: 'SafeNet phone setup code'});
  $('qrcap').textContent = mode === 'camera' ? 'Point the phone camera here, open the page, tap "Open in SafeNet app". Valid 10 min, same Wi-Fi.'
    : 'Scan it with the setup scanner in the SafeNet app.';
  document.querySelectorAll('[data-qrmode]').forEach(b => b.setAttribute('aria-selected', String(b.dataset.qrmode === mode)));
}
document.querySelectorAll('[data-qrmode]').forEach(b => b.onclick = () => showQr(b.dataset.qrmode));
$('qrhide').onclick = () => { qrData = null; $('qrout').hidden = true; $('qrform').hidden = false; $('qr').innerHTML = ''; $('qruri').textContent = ''; };
$('qrcopy').onclick = async () => {
  const t = $('qruri').textContent;
  try { await navigator.clipboard.writeText(t); $('qrcopy').textContent = 'Copied'; }
  catch (e) { const sel = getSelection(), rg = document.createRange(); rg.selectNodeContents($('qruri')); sel.removeAllRanges(); sel.addRange(rg); $('qrcopy').textContent = 'Selected: copy it'; }
  setTimeout(() => $('qrcopy').textContent = 'Copy link', 2000);
};

/* ------------------------------------------------------------ system view */
function meter(r) {
  if (r === null || r === undefined) return '';
  const p = Math.max(0, Math.min(100, (r + 95) / 50 * 100));
  const c = r >= -70 ? 'var(--ok)' : r >= -80 ? '#e0a100' : 'var(--alert-solid)';
  return `<span class="meter"><i style="width:${p}%;background:${c}"></i></span>`;
}
function renderSystem(s) {
  const st = s.stat || {}, h = systemHealth(s);
  const stat = (label, value, detail) => `<div class="stat"><div class="label">${label}</div><div class="value">${value}</div><div class="detail">${detail}</div></div>`;
  $('sysstats').innerHTML =
    stat('Hub link', `<span class="dot ${rootOk(s) ? 'ok' : 'alert'}"></span>${rootOk(s) ? 'Connected' : 'Silent'}`,
      `${esc(s.port)} · last line ${esc(ago(s.line_age))}`) +
    stat('Anchors', `<span class="dot ${h.cls}"></span>${h.hs.filter(x => x[1][0] === 'ok').length} / ${h.hs.length} healthy`,
      `mesh rx ${esc(st.rx || 0)} · dup ${esc(st.dup || 0)} · stale ${esc(st.stale || 0)}`) +
    stat('Root boots', esc(s.root_boots), 'since the dashboard started') +
    stat('Alerts out', s.notify && !/^OFF/.test(s.notify) ? 'On' : 'Off', esc(s.notify || 'off'));

  $('anchors').innerHTML = '<tr><th>Anchor</th><th>Room</th><th>Status</th><th>Link to parent</th><th>Last hello</th><th>Layer</th><th>Queued / missed / drops</th><th>nRF frames ok / bad</th><th>Uptime</th><th>MAC</th></tr>' +
    (h.hs.map(([a, [c, t]]) => `<tr><td><b>${esc(a.id ? 'Anchor ' + a.id : '?')}</b></td><td>${esc((s.rooms || {})[a.mac] || '—')}</td>
      <td><span class="pill ${c}">${esc(t)}</span></td><td>${a.rssi ?? '—'} dBm${meter(a.rssi)}</td><td>${esc(ago(a.hello_age))}</td>
      <td>${a.layer ?? '—'}${a.layer > 2 ? ' (relayed)' : ''}</td><td>${a.q} / ${a.gaps} / ${a.disconnects}</td><td>${a.uok} / ${a.ubad}</td>
      <td>${a.up === null ? '—' : dur(a.up)}</td><td class="mono">${esc(a.mac)}</td></tr>`).join('')
      || '<tr class="empty-row"><td colspan="10">No anchors heard yet.</td></tr>');

  $('radio').innerHTML = '<tr><th>Wearable</th><th>State</th><th>At</th><th>RSSI</th><th>Heard by</th><th>Moves</th><th>Since</th><th>Battery</th></tr>' +
    (s.wearables.map(w => `<tr><td><b>${esc(wname(s, w.id))}</b> <span class="muted">${esc(w.id)}</span></td>
      <td><span class="pill ${w.state === 'attached' ? 'ok' : 'warn'}">${esc(w.state)}</span></td><td>${w.anchor ? 'Anchor ' + esc(w.anchor) : '—'}</td>
      <td>${w.rssi ?? '—'} dBm${inCall(w) ? ' (before the call)' : ''}</td>
      <td class="wrap">${w.heard && w.heard.length ? w.heard.map(x => `A${esc(x.a)} ${x.avg} dBm`).join(', ') : '—'}</td>
      <td>${w.moves}</td><td>${esc(ago(w.age))}</td><td>${w.batt ? `${w.batt.pct}% · ${(w.batt.mv / 1000).toFixed(2)} V · ${esc(w.batt.chg)}` : '—'}</td></tr>`).join('')
      || '<tr class="empty-row"><td colspan="8">No wearable heard yet.</td></tr>');

  const calls = s.wearables.filter(w => w.call);
  $('calls').innerHTML = '<tr><th>Wearable</th><th>Phase</th><th>Anchor</th><th>Stream</th><th>Audio up</th><th>To PC</th><th>PC gaps</th><th>To wearable</th><th>Missed</th><th>Changed</th></tr>' +
    (calls.map(w => {
      const c = w.call, t = c.stat || {};
      const cls = c.phase === 'LIVE' ? 'ok' : c.phase === 'NO_VOICE' ? 'warn' : c.final ? 'off' : 'info';
      return `<tr><td><b>${esc(wname(s, w.id))}</b></td><td><span class="pill ${cls}">${esc(c.phase)}</span></td><td>${c.anchor || '—'}</td>
        <td>${esc(c.stream ?? '—')}</td><td>${t.audio ?? '—'}</td><td>${t.pi_rx ?? '—'}</td><td>${t.pi_gaps ?? '—'}</td>
        <td>${t.wear_rx ?? '—'}</td><td>${t.wear_miss ?? '—'}</td><td>${esc(ago(s.now - c.wall))}</td></tr>`;
    }).join('') || '<tr class="empty-row"><td colspan="10">No calls yet.</td></tr>');

  $('alerthist').innerHTML = s.alerts.length ? s.alerts.slice().reverse().map(x => {
    const p = x.located ? place(s, x.anchor) : null;
    return `<div class="ev"><span class="t">${esc(clockSec(x.wall))}</span><span class="${x.acked ? '' : 'k-bad'}"><b>${esc(x.kind)}</b> · ${esc(wname(s, x.w))} · ${esc(p ? p.room : x.anchor === null && x.sources.includes('phone') ? 'via relay phone' : 'locating…')}${phoneWhere(x)} · ${esc(alertState(x))} <span class="muted">(${esc(x.sources.join(', '))})</span></span></div>`;
  }).join('') : '<div class="ev muted">No alerts.</div>';

  $('log').innerHTML = s.events.map(e => `<div class="ev"><span class="t">${esc(clockSec(e.wall))}</span><span class="k-${esc(e.kind)}">${esc(e.text)}</span></div>`).join('')
    || '<div class="ev muted">Nothing yet.</div>';
}

/* ------------------------------------------------------------ routing */
function route() {
  const h = location.hash.replace(/^#/, '');
  let tab = 'residents';
  if (h === 'setup' || h === 'system') tab = h;
  document.querySelectorAll('.tabs a').forEach(a => a.setAttribute('aria-selected', String(a.dataset.tab === tab)));
  for (const v of ['residents', 'setup', 'system']) $('view-' + v).hidden = v !== tab;
  const m = h.match(/^r\/(\d+)$/);
  if (m && drawerId !== m[1]) openDrawer(m[1]);
  else if (!m && drawerId) { drawerId = null; $('drawer').hidden = $('scrim').hidden = true; }
  $('healthpop').hidden = true;
  if (S) render(S);
}
window.addEventListener('hashchange', route);

/* ------------------------------------------------------------ main loop */
function render(s) {
  const rs = residents(s);
  renderTop(s);
  renderTakeover(s, rs);
  if (!$('view-residents').hidden) renderResidents(s, rs);
  if (!$('view-setup').hidden) renderSetup(s);
  if (!$('view-system').hidden) renderSystem(s);
  updateDrawer(s);
}
async function tick() {
  let s;
  try { s = await (await fetch('state', {cache: 'no-store'})).json(); }
  catch (e) { $('offline').hidden = false; $('healthdot').className = 'dot alert'; $('healthtext').textContent = 'Not reachable'; return; }
  $('offline').hidden = true;
  S = s;
  if (drawerId && !drawerFilled) buildDrawer();
  for (const id of Object.keys(pendingRemind)) if (s.now - pendingRemind[id].t > 30) delete pendingRemind[id];
  render(s);
}
function tickClock() { $('clock').textContent = new Date().toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}); }
tickClock(); setInterval(tickClock, 10000);
route();
tick(); setInterval(tick, POLL_MS);
