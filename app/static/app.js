'use strict';

/* ============================================================================
   Unit-2 CNC Power & Energy Monitor — single-page frontend (no build step)
   ========================================================================== */

const IST_TZ = 'Asia/Kolkata';
const TARIFF_KEYS = ['peak', 'normal', 'off_peak'];
const TARIFF_NAMES = { peak: 'Peak', normal: 'Normal', off_peak: 'Off-Peak' };
const TARIFF_HOURS = { peak: '18:00–22:00', normal: '06:00–18:00', off_peak: '22:00–06:00' };
const STATE_META = {
  cutting: { label: 'Cutting', cls: 'st-cutting' },
  idle: { label: 'Idle', cls: 'st-idle' },
  off: { label: 'Off', cls: 'st-off' },
  unknown: { label: 'No data', cls: 'st-unknown' },
};
const TYPE_META = {
  OVERLOAD: { label: 'Sustained Overload', icon: '⚡', cls: 't-overload' },
  IDLE_LONG: { label: 'Idle > 15 min', icon: '⏱', cls: 't-idle' },
  TRIP: { label: 'Possible Trip / Odometer Reset', icon: '🔌', cls: 't-trip' },
  METER_FAULT: { label: 'Meter Fault', icon: '⚠', cls: 't-fault' },
};
const FALLBACK_MACHINES = ['M01', 'M02', 'M03', 'M04', 'M05', 'M06', 'M07', 'M08', 'M09', 'M10', 'M11', 'M12'];

const state = {
  token: localStorage.getItem('cnc_token') || '',
  user: JSON.parse(localStorage.getItem('cnc_user') || 'null'),
  tab: 'dashboard',
  loading: false,
  error: null,
  toast: null,
  loginError: '',
  // data
  dash: null,
  dashReport: null,
  dashAlerts: [],
  machinesList: null,
  openCount: 0,
  alerts: [],
  alertsFilter: 'open',
  canAck: false,
  report: { date: null, mode: 'day', shift: 'all', cell: 'all' },
  reportData: null,
  quality: null,
  packets: [],
  adjustments: null,
  assignments: null,
};

/* ------------------------------------------------------------------ utils */
function esc(v) {
  return String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function fmtNum(n, d = 2) {
  if (n === null || n === undefined || n === '' || Number.isNaN(Number(n))) return '—';
  return Number(n).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
}
function fmtKwh(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return '—';
  return Number(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 3 });
}
function fmtMoney(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return '—';
  return '₹' + Number(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtSignedKwh(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return '—';
  return (Number(n) > 0 ? '+' : '') + fmtKwh(n);
}
function fmtSignedMoney(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return '—';
  const v = Number(n);
  return (v > 0 ? '+' : v < 0 ? '−' : '') + '₹' + Math.abs(v).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function signedClass(n) {
  return Number(n) > 0 ? 'delta-pos' : Number(n) < 0 ? 'delta-neg' : 'muted';
}
function reasonSigned(rep) {
  if (!rep) return '—';
  const v = Number(rep.adjustment_kwh || 0);
  if (!v) return '0.00 kWh';
  return fmtSignedKwh(v) + ' kWh';
}
function fmtIST(iso, opts = {}) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const o = { timeZone: IST_TZ, day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
  if (opts.year) o.year = 'numeric';
  if (opts.seconds) o.second = '2-digit';
  return new Intl.DateTimeFormat('en-GB', o).format(d).replace(',', '');
}
function fmtISODate(dateStr) {
  if (!dateStr) return '—';
  const parts = String(dateStr).split('-').map(Number);
  if (parts.length !== 3 || parts.some(Number.isNaN)) return String(dateStr);
  const dt = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
  return new Intl.DateTimeFormat('en-GB', { timeZone: 'UTC', day: '2-digit', month: 'short', year: 'numeric' }).format(dt).replace(',', '');
}
function weekRange(dateStr) {
  const [y, m, d] = dateStr.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d));
  const dow = (dt.getUTCDay() + 6) % 7; // Monday = 0
  dt.setUTCDate(dt.getUTCDate() - dow);
  const mon = dt.toISOString().slice(0, 10);
  dt.setUTCDate(dt.getUTCDate() + 6);
  return [mon, dt.toISOString().slice(0, 10)];
}
function initials(name) {
  return String(name || '?').trim().split(/\s+/).map((w) => w[0]).slice(0, 2).join('').toUpperCase();
}
function stateBadge(st) {
  const meta = STATE_META[st] || STATE_META.unknown;
  return `<span class="badge ${meta.cls}"><i></i>${meta.label}</span>`;
}

/* ------------------------------------------------------------------ api / auth */
async function api(path, { method = 'GET', body, auth = true } = {}) {
  const headers = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (auth && state.token) headers['Authorization'] = 'Bearer ' + state.token;
  let res;
  try {
    res = await fetch(path, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined });
  } catch (err) {
    throw new Error('Cannot reach the server. Is the app running on http://localhost:8080 ?');
  }
  let data = null;
  try { data = await res.json(); } catch (e) { /* non-JSON */ }
  if (res.status === 401 && auth) {
    clearAuth();
    throw new Error('Session expired — please log in again.');
  }
  if (!res.ok) {
    let detail = data && data.detail;
    if (Array.isArray(detail)) detail = detail.map((d) => d.msg || JSON.stringify(d)).join('; ');
    if (detail && typeof detail === 'object') detail = JSON.stringify(detail);
    throw new Error(detail || `Request failed (HTTP ${res.status})`);
  }
  return data;
}

function clearAuth() {
  state.token = '';
  state.user = null;
  state.dash = null;
  state.dashReport = null;
  state.dashAlerts = [];
  state.alerts = [];
  state.reportData = null;
  state.quality = null;
  state.adjustments = null;
  state.assignments = null;
  state.openCount = 0;
  localStorage.removeItem('cnc_token');
  localStorage.removeItem('cnc_user');
}

function toast(msg, kind = 'ok') {
  const id = Date.now() + Math.random();
  state.toast = { msg, kind, id };
  renderToasts();
  setTimeout(() => {
    if (state.toast && state.toast.id === id) {
      state.toast = null;
      renderToasts();
    }
  }, 5200);
}

function renderToasts() {
  const el = document.getElementById('toasts');
  if (!el) return;
  el.innerHTML = state.toast ? `<div class="toast ${state.toast.kind}">${esc(state.toast.msg)}</div>` : '';
}

async function doLogin(form) {
  const username = (form.querySelector('[name="username"]').value || '').trim();
  const pin = (form.querySelector('[name="pin"]').value || '').trim();
  if (!username || !pin) {
    state.loginError = 'Enter your username and PIN.';
    render();
    return;
  }
  try {
    const res = await api('/api/login', { method: 'POST', body: { username, pin }, auth: false });
    state.token = res.token;
    state.user = res.user;
    state.loginError = '';
    state.tab = 'dashboard';
    localStorage.setItem('cnc_token', res.token);
    localStorage.setItem('cnc_user', JSON.stringify(res.user));
    toast(`Welcome, ${res.user.display_name} (${res.user.role_label}).`);
    await loadDashboard();
  } catch (e) {
    state.loginError = e.message;
    render();
  }
}

async function doLogout() {
  try { await api('/api/logout', { method: 'POST' }); } catch (e) { /* ignore */ }
  clearAuth();
  state.tab = 'dashboard';
  render();
}

/* ------------------------------------------------------------------ loaders */
async function refreshOpenCount() {
  try {
    const res = await api('/api/alerts?status=open');
    state.openCount = res.alerts.length;
  } catch (e) { /* ignore */ }
}

async function loadDashboard(silent = false) {
  if (!silent) {
    state.loading = true;
    state.error = null;
    render();
  }
  try {
    const [dash, dayReport, openRes] = await Promise.all([
      api('/api/machines'),
      api('/api/reports'),
      api('/api/alerts?status=open'),
    ]);
    const changed = !state.dash
      || JSON.stringify(dash) !== JSON.stringify(state.dash)
      || JSON.stringify(dayReport) !== JSON.stringify(state.dashReport)
      || JSON.stringify(openRes.alerts) !== JSON.stringify(state.dashAlerts)
      || openRes.can_ack !== state.canAck;
    state.dash = dash;
    state.machinesList = dash.machines;
    state.dashReport = dayReport;
    state.dashAlerts = openRes.alerts;
    state.canAck = openRes.can_ack;
    state.openCount = openRes.alerts.length;
    state.error = null;
    state.loading = false;
    // Background polling only re-renders when something actually changed, so it never
    // swallows clicks, focus or half-typed text.
    if (!silent || changed) render();
  } catch (e) {
    if (!silent && state.user) {
      state.error = e.message;
      state.loading = false;
      render();
    }
  }
}

async function loadAlerts() {
  state.loading = true;
  state.error = null;
  render();
  try {
    const filter = state.alertsFilter;
    const [res, openRes] = await Promise.all([
      api('/api/alerts?status=' + encodeURIComponent(filter)),
      api('/api/alerts?status=open'),
    ]);
    state.alerts = res.alerts;
    state.canAck = res.can_ack;
    state.openCount = openRes.alerts.length;
  } catch (e) {
    state.error = e.message;
  }
  state.loading = false;
  render();
}

async function loadReport() {
  state.loading = true;
  state.error = null;
  render();
  try {
    const r = state.report;
    const params = new URLSearchParams();
    if (r.date) {
      let from = r.date;
      let to = r.date;
      if (r.mode === 'week') [from, to] = weekRange(r.date);
      params.set('from', from);
      params.set('to', to);
    }
    if (r.shift !== 'all') params.set('shift', r.shift);
    if (r.cell !== 'all') params.set('cell', r.cell);
    const qs = params.toString();
    const data = await api('/api/reports' + (qs ? '?' + qs : ''));
    state.reportData = data;
    if (!state.report.date) state.report.date = data.filters.from;
  } catch (e) {
    state.error = e.message;
  }
  state.loading = false;
  render();
}

async function loadQuality() {
  state.loading = true;
  state.error = null;
  render();
  try {
    const [q, p] = await Promise.all([api('/api/quality'), api('/api/packets?limit=500')]);
    state.quality = q;
    state.packets = p.packets;
  } catch (e) {
    state.error = e.message;
  }
  state.loading = false;
  render();
}

async function loadAdjustments() {
  state.loading = true;
  state.error = null;
  render();
  try {
    const [adj, pk] = await Promise.all([api('/api/adjustments'), api('/api/packets?limit=500')]);
    state.adjustments = adj;
    state.packets = pk.packets;
  } catch (e) {
    state.error = e.message;
  }
  state.loading = false;
  render();
}

async function loadMapping() {
  state.loading = true;
  state.error = null;
  render();
  try {
    await ensureMachines();
    state.assignments = await api('/api/assignments');
  } catch (e) {
    state.error = e.message;
  }
  state.loading = false;
  render();
}

async function ensureMachines() {
  if (state.machinesList && state.machinesList.length) return;
  try {
    const d = await api('/api/machines');
    state.machinesList = d.machines;
  } catch (e) {
    state.machinesList = [];
  }
}

function switchTab(tab) {
  state.tab = tab;
  state.reportData = state.reportData || null;
  state.error = null;
  if (tab === 'dashboard') loadDashboard();
  else if (tab === 'alerts') loadAlerts();
  else if (tab === 'reports') loadReport();
  else if (tab === 'quality') loadQuality();
  else if (tab === 'adjustments') loadAdjustments();
  else if (tab === 'mapping') loadMapping();
}

/* ------------------------------------------------------------------ login view */
function renderLogin() {
  const accounts = [
    ['ramesh', 'Ramesh', 'Supervisor', '1111'],
    ['anitha', 'Anitha', 'Supervisor', '2222'],
    ['meenakshi', 'Meenakshi', 'Maintenance', '3333'],
    ['kavitha', 'Kavitha', 'Manager', '4444'],
    ['prakash', 'Prakash', 'IT Admin', '5555'],
  ];
  return `<div class="login-wrap"><div class="login-card">
    <div class="login-left">
      <div class="logo">⚡</div>
      <h1>Unit-2 CNC Power &amp; Energy Monitor</h1>
      <p class="tagline">Turns noisy clamp-on meter telemetry into trustworthy alerts, shift &amp; cell cost reports and an auditable correction trail — entirely on the plant LAN.</p>
      <ul>
        <li><span class="tick">✔</span><span><b>No alert storms.</b> Sustained overloads only (over rated for &gt; 10 s, so 8 s spindle spikes are ignored), idle &gt; 15 min, and breaker-trip resets — one alert per episode.</span></li>
        <li><span class="tick">✔</span><span><b>Messy telemetry handled.</b> Duplicates, out-of-order UTC/IST packets, faults (−999/null), odometer resets and meter swaps.</span></li>
        <li><span class="tick">✔</span><span><b>Trustworthy numbers.</b> ToD tariffs split pro-rata across 18:00 and 22:00, shift-C attributed to its start date, idle waste priced in ₹.</span></li>
        <li><span class="tick">✔</span><span><b>Immutable by design.</b> Append-only raw log; corrections live in a separate ledger with who and why.</span></li>
      </ul>
    </div>
    <div class="login-right">
      <h2>Sign in</h2>
      <p class="muted" style="font-size:12.5px">Use your plant username and 4-digit PIN.</p>
      <form id="login-form" autocomplete="off">
        <label for="login-username">Username</label>
        <input id="login-username" name="username" type="text" placeholder="e.g. ramesh" autocomplete="username">
        <label for="login-pin">PIN</label>
        <input id="login-pin" name="pin" type="password" inputmode="numeric" maxlength="12" placeholder="••••" autocomplete="current-password">
        <button class="btn primary wide" type="submit">Sign in</button>
        <div class="login-error">${esc(state.loginError || '')}</div>
      </form>
      <div class="demo-accounts">
        <div class="da-title">Plant accounts (click to fill)</div>
        <div class="da-grid">
          ${accounts.map(([u, name, role, pin]) => `<button type="button" class="da-btn" data-action="fill-login" data-user="${u}" data-pin="${pin}"><span><b style="color:var(--text)">${name}</b> · ${role}</span><code>${pin}</code></button>`).join('')}
        </div>
      </div>
    </div>
  </div></div>`;
}

/* ------------------------------------------------------------------ shell */
function render() {
  const app = document.getElementById('app');
  if (!state.user) {
    app.innerHTML = renderLogin();
    renderToasts();
    return;
  }
  const u = state.user;
  const tabs = [
    ['dashboard', 'Dashboard'],
    ['alerts', 'Alerts'],
    ['reports', 'Reports'],
    ['quality', 'Data Quality'],
    ['adjustments', 'Adjustments'],
    ['mapping', 'Meter Mapping'],
  ];
  const nav = tabs.map(([id, label]) => {
    const badge = id === 'alerts' && state.openCount > 0 ? `<span class="tab-badge">${state.openCount}</span>` : '';
    return `<button class="tab-btn ${state.tab === id ? 'active' : ''}" data-action="nav" data-tab="${id}">${label}${badge}</button>`;
  }).join('');

  let content = '';
  if (state.loading) {
    content = `<div class="loader"><div class="spinner"></div>Loading…</div>`;
  } else if (state.error) {
    content = `<div class="empty-card"><b>Something went wrong</b>${esc(state.error)}<div style="margin-top:14px"><button class="btn" data-action="refresh">Retry</button></div></div>`;
  } else if (state.tab === 'dashboard') content = renderDashboard();
  else if (state.tab === 'alerts') content = renderAlerts();
  else if (state.tab === 'reports') content = renderReports();
  else if (state.tab === 'quality') content = renderQuality();
  else if (state.tab === 'adjustments') content = renderAdjustments();
  else if (state.tab === 'mapping') content = renderMapping();

  app.innerHTML = `<div class="shell">
    <header class="topbar">
      <div class="brand">
        <div class="brand-mark">⚡</div>
        <div><div class="brand-title">Unit-2 Power Monitor</div><div class="brand-sub">CNC Energy Intelligence · LAN-only · IST reporting</div></div>
      </div>
      <div class="userbox">
        <div class="user-chip"><div class="avatar">${esc(initials(u.display_name))}</div><div><div class="user-name">${esc(u.display_name)}</div><div class="user-role">${esc(u.role_label)}</div></div></div>
        <button class="btn ghost sm" data-action="logout">Log out</button>
      </div>
    </header>
    <nav class="tabs">${nav}</nav>
    <main class="content">${content}</main>
    <footer class="foot">LAN-only · SQLite persistent store (${esc('cnc_monitor.db')}) · append-only raw telemetry · one alert per episode · all times IST unless noted</footer>
  </div>`;
  renderToasts();
}

/* ------------------------------------------------------------------ dashboard */
function machineCard(m) {
  const meta = STATE_META[m.state] || STATE_META.unknown;
  const rated = m.rated_max_kw;
  const kw = m.kw;
  const scaleMax = Math.max(rated, kw || 0, 0.001) * 1.08;
  const pct = (v) => Math.max(0, Math.min(100, (v / scaleMax) * 100));
  const wOff = pct(m.off_below_kw);
  const wIdle = pct(m.idle_max_kw) - wOff;
  const wCut = pct(rated) - wOff - wIdle;
  const wOver = Math.max(0, 100 - pct(rated));
  let marker = '';
  if (kw !== null && kw !== undefined) {
    const mp = Math.min(99.5, pct(kw));
    marker = `<div class="kw-marker ${kw > rated ? 'over' : ''}" style="left:${mp}%" title="${fmtNum(kw, 2)} kW"></div>`;
  }
  const idleLine = m.state === 'idle' && m.idle_minutes !== null && m.idle_minutes !== undefined
    ? `<span class="idle-note">Idle ~${fmtNum(m.idle_minutes, 1)} min (data time)</span>` : '';
  const alertPill = m.open_alerts > 0
    ? `<span class="pill pill-red">⚠ ${m.open_alerts} open alert${m.open_alerts > 1 ? 's' : ''}</span>` : '';
  const faultLine = m.last_fault
    ? `<div class="m-fault">Last fault: ${esc(m.last_fault.meter_id)} · ${esc(m.last_fault.packet_id)} @ ${fmtIST(m.last_fault.ts_ist)} IST (${esc(m.last_fault.fault_reason || 'fault')})</div>` : '';
  return `<article class="machine-card state-${esc(m.state)}">
    <div class="m-head">
      <div><div class="m-id">${esc(m.machine_id)}</div><div class="m-type">${esc(m.machine_type)}</div></div>
      <span class="badge ${meta.cls}"><i></i>${meta.label}</span>
    </div>
    <div class="m-reading">
      <span class="m-kw">${kw === null || kw === undefined ? '—' : fmtNum(kw, 2)}</span>
      <span class="m-unit">kW</span>
      <span class="m-rated">rated max ${fmtNum(rated, 1)} kW</span>
    </div>
    <div class="bar" title="Off &lt; ${fmtNum(m.off_below_kw, 2)} · Idle ${fmtNum(m.off_below_kw, 2)}–${fmtNum(m.idle_max_kw, 2)} · Cutting &gt; ${fmtNum(m.idle_max_kw, 2)} kW">
      <div class="bar-off" style="width:${wOff}%"></div>
      <div class="bar-idle" style="width:${wIdle}%"></div>
      <div class="bar-cut" style="width:${wCut}%"></div>
      <div class="bar-over" style="width:${wOver}%"></div>
      ${marker}
    </div>
    <div class="m-meta"><span>${m.meter_id ? 'Meter ' + esc(m.meter_id) : 'No reading'}</span><span>${m.last_valid_at_ist ? fmtIST(m.last_valid_at_ist, { seconds: true }) + ' IST' : 'never'}</span></div>
    <div class="m-foot">${alertPill}${idleLine}</div>
    ${faultLine}
  </article>`;
}

function dashAlertCard(a) {
  const meta = TYPE_META[a.type] || { label: a.type, icon: '🔔', cls: '' };
  const ack = state.canAck
    ? `<div class="ack-form"><textarea id="rca-${a.id}" rows="2" maxlength="2000" placeholder="RCA note (e.g., operator left coolant pump on during tea break)"></textarea><button class="btn primary" data-action="ack" data-id="${a.id}">Acknowledge &amp; save RCA</button></div>`
    : `<div class="ack-box locked">Read-only for your role — a supervisor, maintenance engineer or IT admin can acknowledge this alert.</div>`;
  return `<div class="dash-alert sev-${esc(a.severity)}">
    <div class="alert-top"><span class="alert-type ${meta.cls}">${meta.icon} ${esc(meta.label)}</span><span class="chip">${esc(a.machine_id)} · Cell ${esc(a.cell || '—')}</span><span class="pill pill-red">Open</span><span class="pill pill-neutral">${esc(a.severity)}</span></div>
    <p class="alert-msg" style="font-size:13px">${esc(a.message)}</p>
    <div class="alert-times">Started ${fmtIST(a.started_at_ist, { year: true, seconds: true })} IST <span class="muted">· ${esc(a.alert_key)}</span></div>
    ${ack}
  </div>`;
}

function renderDashboard() {
  const d = state.dash;
  if (!d) return `<div class="empty-card"><b>No dashboard data yet</b>Use Refresh or load the sample feed.</div>`;
  const s = d.summary;
  const rep = state.dashReport && state.dashReport.totals ? state.dashReport.totals : null;
  const hasData = !!d.latest_data_day;
  const sampleBtn = `<button class="btn sm" data-action="load-sample">Load sample feed</button>`;
  const head = `<div class="page-head">
    <div><h1>Live Machine Status</h1><p class="sub">Latest valid reading per machine · states from the brief's kW thresholds · ${d.latest_data_at_ist ? 'data as of <b>' + fmtIST(d.latest_data_at_ist, { year: true, seconds: true }) + ' IST</b>' : 'no telemetry yet'} · overload = above rated for &gt; ${d.config.overload_sustain_seconds} s · idle alert &gt; ${d.config.idle_alert_minutes} min</p></div>
    <div style="display:flex;gap:8px;flex-wrap:wrap"><button class="btn ghost sm" data-action="refresh">↻ Refresh</button>${sampleBtn}</div>
  </div>`;
  if (!hasData) {
    return head + `<div class="hero-empty"><div class="big">📡</div><h2>No telemetry yet</h2><p>Gateways push JSON packets to <span class="mono">POST /ingest</span>. Load the bundled sample feed (12 receipts: duplicates, an 8-second spindle spike, a fault, a meter swap and a tariff-boundary crossing) to see everything working. It is idempotent — loading twice adds nothing.</p><button class="btn primary" data-action="load-sample">Load sample feed</button></div>`;
  }
  const kpis = `<div class="kpi-grid">
    <div class="kpi k-green"><div class="kpi-label">Cutting</div><div class="kpi-value">${s.cutting}<small>/ ${s.total} machines</small></div><div class="kpi-sub">above idle band</div></div>
    <div class="kpi k-amber"><div class="kpi-label">Idle</div><div class="kpi-value">${s.idle}</div><div class="kpi-sub">spindle / coolant on</div></div>
    <div class="kpi k-gray"><div class="kpi-label">Off</div><div class="kpi-value">${s.off}</div><div class="kpi-sub">below off threshold</div></div>
    <div class="kpi ${s.open_alerts > 0 ? 'k-red' : ''}"><div class="kpi-label">Open alerts</div><div class="kpi-value">${s.open_alerts}</div><div class="kpi-sub">${s.open_alerts > 0 ? 'needs acknowledgement + RCA' : 'all clear'}</div></div>
    <div class="kpi k-teal"><div class="kpi-label">Energy · latest day</div><div class="kpi-value">${rep ? fmtKwh(rep.kwh) : '—'}<small>kWh</small></div><div class="kpi-sub">${fmtISODate(d.latest_data_day)} · raw ${rep ? fmtKwh(rep.raw_kwh) : '—'} · corrections ${reasonSigned(rep)}</div></div>
    <div class="kpi k-violet"><div class="kpi-label">Energy cost · latest day</div><div class="kpi-value">${rep ? fmtMoney(rep.cost) : '—'}</div><div class="kpi-sub">ToD weighted · raw meters ${rep ? fmtMoney(rep.raw_cost) : '—'}</div></div>
    <div class="kpi k-amber"><div class="kpi-label">Idle waste · latest day</div><div class="kpi-value">${rep ? fmtMoney(rep.idle_cost) : '—'}</div><div class="kpi-sub">${rep ? fmtKwh(rep.idle_kwh) + ' kWh while idle' : ''}</div></div>
  </div>`;

  // Active alerts with inline RCA acknowledgement
  const openAlerts = state.dashAlerts || [];
  const alertsPanel = `<div class="card dash-panel">
    <div class="card-title">🚨 Active alerts <span class="muted" style="font-weight:400">· ${openAlerts.length ? openAlerts.length + ' open — add an RCA note and acknowledge' : 'none open'}</span></div>
    ${openAlerts.length ? openAlerts.map(dashAlertCard).join('') : `<div class="dash-quiet">✓ No active alerts. Transient spikes under the sustain window never alert; one alert is raised per episode.</div>`}
  </div>`;

  // Shift & cell cost snapshot for the latest data day
  const dr = state.dashReport;
  let snapshot = '';
  if (dr && dr.by_shift) {
    const shiftRows = dr.by_shift.map((sr) => `<tr>
      <td class="nowrap"><b>Shift ${esc(sr.shift)}</b><div class="muted" style="font-size:10.5px">${fmtISODate(sr.date)}</div></td>
      <td class="num">${fmtKwh(sr.kwh)}</td>
      <td class="num">${fmtMoney(sr.cost)}</td>
      <td class="num">${fmtKwh(sr.idle_kwh)} / ${fmtMoney(sr.idle_cost)}</td>
      <td class="num">${sr.faults}</td>
      <td>${wChips(sr.top_wasters)}</td>
    </tr>`).join('');
    const cellRows = dr.by_cell.map((c) => `<tr>
      <td><b>${esc(c.cell)}</b></td>
      <td class="num">${fmtKwh(c.kwh)}</td>
      <td class="num">${fmtMoney(c.cost)}</td>
      <td class="num">${fmtKwh(c.idle_kwh)} / ${fmtMoney(c.idle_cost)}</td>
      <td class="num">${c.faults}</td>
    </tr>`).join('');
    snapshot = `<div class="card dash-panel">
      <div class="card-title">📊 Shift &amp; cell cost · ${fmtISODate(d.latest_data_day)} <button class="btn ghost sm" style="margin-left:auto" data-action="nav" data-tab="reports">Full reports →</button></div>
      ${dr.by_shift.length ? `<div class="mini-table-title">Per shift (A 06–14 · B 14–22 · C 22–06 IST) — top 3 idle wasters</div>
      <div class="table-wrap"><table class="mini"><thead><tr><th>Shift</th><th class="num">kWh</th><th class="num">Cost</th><th class="num">Idle kWh / ₹</th><th class="num">Faults</th><th>Top 3 wasters</th></tr></thead><tbody>${shiftRows}</tbody></table></div>` : `<div class="dash-quiet">No metered activity on ${fmtISODate(d.latest_data_day)}.</div>`}
      <div class="mini-table-title" style="margin-top:12px">Per cell (ToD-weighted)</div>
      <div class="table-wrap"><table class="mini"><thead><tr><th>Cell</th><th class="num">kWh</th><th class="num">Cost</th><th class="num">Idle kWh / ₹</th><th class="num">Faults</th></tr></thead><tbody>${cellRows}</tbody></table></div>
    </div>`;
  }
  const twoCol = `<div class="dash-two">${alertsPanel}${snapshot}</div>`;

  let cellsHtml = '';
  for (const cell of ['C1', 'C2', 'C3']) {
    const list = d.machines.filter((m) => m.cell === cell);
    if (!list.length) continue;
    const types = [...new Set(list.map((x) => x.machine_type))].join(', ');
    cellsHtml += `<section class="cell-block">
      <div class="section-head"><h2>Cell ${cell}</h2><span class="side">${list.length} machines · ${esc(types)}</span></div>
      <div class="machine-grid">${list.map(machineCard).join('')}</div>
    </section>`;
  }
  return head + kpis + twoCol + cellsHtml;
}

/* ------------------------------------------------------------------ alerts */
function alertCard(a) {
  const meta = TYPE_META[a.type] || { label: a.type, icon: '🔔', cls: '' };
  let ackBlock = '';
  if (a.status === 'acknowledged') {
    const by = a.acknowledged_by ? esc(a.acknowledged_by.display_name) + ` <span class="muted">(${esc(a.acknowledged_by.username)})</span>` : '—';
    ackBlock = `<div class="ack-box">
      <div class="ack-head">✓ Acknowledged by <b>${by}</b> · ${fmtIST(a.acknowledged_at_ist, { year: true, seconds: true })} IST</div>
      <div class="rca">${a.rca_note ? '“' + esc(a.rca_note) + '”' : '<span class="muted">No RCA note added.</span>'}</div>
    </div>`;
  } else if (state.canAck) {
    ackBlock = `<div class="ack-form">
      <textarea id="rca-${a.id}" rows="2" maxlength="2000" placeholder="RCA note (e.g., operator left coolant pump on during tea break)"></textarea>
      <button class="btn primary" data-action="ack" data-id="${a.id}">Acknowledge &amp; save RCA</button>
    </div>`;
  } else {
    ackBlock = `<div class="ack-box locked">Read-only for your role — a supervisor, maintenance engineer or IT admin can acknowledge this alert.</div>`;
  }
  const ended = a.ended_at_ist && a.ended_at_ist !== a.started_at_ist
    ? ` → ${fmtIST(a.ended_at_ist, { year: true, seconds: true })} IST` : '';
  return `<article class="alert-card sev-${esc(a.severity)} ${esc(a.status)}">
    <div class="alert-stripe"></div>
    <div class="alert-body">
      <div class="alert-top">
        <span class="alert-type ${meta.cls}">${meta.icon} ${esc(meta.label)}</span>
        <span class="chip">${esc(a.machine_id)} · Cell ${esc(a.cell || '—')} · ${esc(a.machine_type || '')}</span>
        <span class="pill ${a.status === 'open' ? 'pill-red' : 'pill-green'}">${a.status === 'open' ? 'Open' : 'Acknowledged'}</span>
        <span class="pill pill-neutral">${esc(a.severity)}</span>
      </div>
      <p class="alert-msg">${esc(a.message)}</p>
      <div class="alert-times">Started ${fmtIST(a.started_at_ist, { year: true, seconds: true })} IST${ended} <span class="muted">· ${esc(a.alert_key)}</span></div>
      ${ackBlock}
    </div>
  </article>`;
}

function renderAlerts() {
  const filters = [['open', 'Open'], ['acknowledged', 'Acknowledged'], ['all', 'All']];
  const toolbar = `<div class="toolbar">${filters.map(([v, l]) => `<button class="seg-btn ${state.alertsFilter === v ? 'active' : ''}" data-action="alert-filter" data-filter="${v}">${l}</button>`).join('')}<span class="muted" style="margin-left:auto;font-size:12px">${state.alerts.length} alert${state.alerts.length === 1 ? '' : 's'}</span></div>`;
  const list = state.alerts.length
    ? `<div class="alert-list">${state.alerts.map(alertCard).join('')}</div>`
    : `<div class="empty-card"><b>No ${state.alertsFilter === 'all' ? '' : esc(state.alertsFilter) + ' '}alerts</b>All quiet. Transient spikes under the sustain window and short idle gaps never raise alerts, and each episode raises only one alert.</div>`;
  return `<div class="page-head">
    <div><h1>Alerts</h1><p class="sub">Time-based episodes only: sustained overload (above rated max for more than 10 s — 8 s startup spikes are ignored), idle &gt; 15 min, possible trip (odometer reset) and meter-fault episodes. Acknowledging stores who, when and the RCA note permanently.</p></div>
    <button class="btn ghost sm" data-action="refresh">↻ Refresh</button>
  </div>${toolbar}${list}`;
}

/* ------------------------------------------------------------------ reports */
function tariffCells(acc, withCost) {
  return TARIFF_KEYS.map((k) => {
    const t = acc.by_tariff[k];
    return withCost ? `<td class="num">${fmtKwh(t.kwh)}<div class="muted" style="font-size:11px">${fmtMoney(t.cost)}</div></td>` : `<td class="num">${fmtKwh(t.kwh)}</td>`;
  }).join('');
}

function podiumHtml(list, emptyTitle, emptyText) {
  if (!list || !list.length) {
    return `<div class="empty-card"><b>${esc(emptyTitle)}</b>${esc(emptyText)}</div>`;
  }
  return `<div class="podium-grid">${list.map((w, i) => `<div class="podium">
    <div class="rank">#${i + 1} top energy waster</div>
    <div class="who">${esc(w.machine_id)}</div>
    <div class="what">${esc(w.machine_type)} · Cell ${esc(w.cell)}</div>
    <div class="waste">${fmtMoney(w.idle_cost)} <span class="muted" style="font-size:12px;font-weight:500">idle cost</span></div>
    <div class="sub">${fmtKwh(w.idle_kwh)} kWh idle · ${fmtKwh(w.kwh)} kWh total · ${fmtMoney(w.cost)}</div>
  </div>`).join('')}</div>`;
}

function wChips(list) {
  if (!list || !list.length) return '<span class="muted">No idle waste</span>';
  return `<div class="waster-chips">${list.map((w, i) => `<span class="wchip"><b>#${i + 1} ${esc(w.machine_id)}</b> ${fmtKwh(w.idle_kwh)} kWh · ${fmtMoney(w.idle_cost)}</span>`).join('')}</div>`;
}

function renderReports() {
  const r = state.report;
  const sel = (v, cur) => (v === cur ? 'selected' : '');
  const filters = `<form id="report-form" class="filters">
    <label>Date (IST)<input type="date" name="date" value="${esc(r.date || '')}" required></label>
    <label>Period<select name="mode"><option value="day" ${sel('day', r.mode)}>Day</option><option value="week" ${sel('week', r.mode)}>Week (Mon–Sun)</option></select></label>
    <label>Shift<select name="shift"><option value="all" ${sel('all', r.shift)}>All shifts</option><option value="A" ${sel('A', r.shift)}>A · 06:00–14:00</option><option value="B" ${sel('B', r.shift)}>B · 14:00–22:00</option><option value="C" ${sel('C', r.shift)}>C · 22:00–06:00</option></select></label>
    <label>Cell<select name="cell"><option value="all" ${sel('all', r.cell)}>All cells</option><option value="C1" ${sel('C1', r.cell)}>C1</option><option value="C2" ${sel('C2', r.cell)}>C2</option><option value="C3" ${sel('C3', r.cell)}>C3</option></select></label>
    <button class="btn primary" type="submit">Apply</button>
  </form>`;
  if (!state.reportData) {
    return `<div class="page-head"><div><h1>Energy &amp; Cost Reports</h1><p class="sub">Per-shift, per-cell and per-machine kWh, ToD tariff cost and idle waste.</p></div></div>${filters}<div class="empty-card"><b>No report loaded</b>Pick a date and press Apply.</div>`;
  }
  const d = state.reportData;
  const t = d.totals;
  const f = d.filters;
  const isRange = f.from !== f.to;
  const rangeText = isRange ? `${fmtISODate(f.from)} → ${fmtISODate(f.to)}${r.mode === 'week' ? ' (Mon–Sun, ' + d.week.label + ')' : ''}` : fmtISODate(f.from);
  const filterBits = [f.shift ? 'Shift ' + f.shift : null, f.cell ? 'Cell ' + f.cell : null].filter(Boolean).join(' · ');

  const kpis = `<div class="kpi-grid">
    <div class="kpi k-teal"><div class="kpi-label">Total energy (corrected)</div><div class="kpi-value">${fmtKwh(t.kwh)}<small>kWh</small></div><div class="kpi-sub">raw meters ${fmtKwh(t.raw_kwh)} · corrections ${fmtSignedKwh(t.adjustment_kwh)} kWh</div></div>
    <div class="kpi k-violet"><div class="kpi-label">Energy cost (corrected)</div><div class="kpi-value">${fmtMoney(t.cost)}</div><div class="kpi-sub">raw meters ${fmtMoney(t.raw_cost)} · corrections ${fmtSignedMoney(t.adjustment_cost)}</div></div>
    <div class="kpi k-amber"><div class="kpi-label">Idle waste</div><div class="kpi-value">${fmtKwh(t.idle_kwh)}<small>kWh</small></div><div class="kpi-sub">${fmtMoney(t.idle_cost)} burned while idle</div></div>
    <div class="kpi ${t.faults > 0 ? 'k-red' : ''}"><div class="kpi-label">Fault packets</div><div class="kpi-value">${t.faults}</div><div class="kpi-sub">excluded from kWh · raw retained</div></div>
    <div class="kpi k-gray"><div class="kpi-label">Correction impact</div><div class="kpi-value ${signedClass(t.adjustment_kwh)}">${fmtSignedKwh(t.adjustment_kwh)}<small>kWh</small></div><div class="kpi-sub">net effect of ledger corrections on cost: ${fmtSignedMoney(t.adjustment_cost)}</div></div>
  </div>`;

  const tariffCards = TARIFF_KEYS.map((k) => {
    const tt = t.by_tariff[k];
    const share = t.kwh > 0 ? Math.max(0, Math.min(100, (tt.kwh / t.kwh) * 100)) : 0;
    return `<div class="tariff-card t-${k}">
      <div class="tariff-name">${TARIFF_NAMES[k]} <span>${TARIFF_HOURS[k]} IST · ₹${fmtNum(d.rates[k], 2)}/kWh</span></div>
      <div class="tariff-figures"><span class="tariff-kwh">${fmtKwh(tt.kwh)} <small style="font-size:12px;color:var(--muted);font-weight:500">kWh</small></span><span class="tariff-cost">${fmtMoney(tt.cost)}</span></div>
      <div class="share"><div style="width:${share.toFixed(1)}%"></div></div>
    </div>`;
  }).join('');

  const shiftRows = d.by_shift.map((s) => `<tr>
    <td class="nowrap"><b>${fmtISODate(s.date)}</b><div class="muted" style="font-size:11px">Shift ${esc(s.shift)}</div></td>
    <td class="nowrap">${esc(s.label)}</td>
    <td class="num">${fmtKwh(s.kwh)}</td>
    <td class="num">${fmtMoney(s.cost)}</td>
    ${tariffCells(s, false)}
    <td class="num">${fmtKwh(s.idle_kwh)}</td>
    <td class="num">${fmtMoney(s.idle_cost)}</td>
    <td class="num">${s.faults}</td>
    <td>${wChips(s.top_wasters)}</td>
  </tr>`).join('');
  const shiftSection = d.by_shift.length ? `<div class="table-wrap"><table>
    <thead><tr><th>Date / Shift</th><th>Window</th><th class="num">kWh</th><th class="num">Cost</th><th class="num">Peak kWh</th><th class="num">Normal kWh</th><th class="num">Off-Peak kWh</th><th class="num">Idle kWh</th><th class="num">Idle cost</th><th class="num">Faults</th><th>Top 3 energy wasters (idle)</th></tr></thead>
    <tbody>${shiftRows}</tbody></table></div>` : `<div class="empty-card"><b>No activity in this range</b>No metered intervals or adjustments landed in the selected filters.${state.dash ? '' : ' Try the sample feed from the Dashboard.'}</div>`;

  const cellRows = d.by_cell.map((c) => `<tr>
    <td><b>${esc(c.cell)}</b></td>
    <td class="num">${fmtKwh(c.kwh)}</td>
    <td class="num">${fmtMoney(c.cost)}</td>
    ${tariffCells(c, false)}
    <td class="num">${fmtKwh(c.idle_kwh)}</td>
    <td class="num">${fmtMoney(c.idle_cost)}</td>
    <td class="num">${c.faults}</td>
  </tr>`).join('');
  const cellSection = `<div class="table-wrap"><table>
    <thead><tr><th>Cell</th><th class="num">kWh</th><th class="num">Cost</th><th class="num">Peak kWh</th><th class="num">Normal kWh</th><th class="num">Off-Peak kWh</th><th class="num">Idle kWh</th><th class="num">Idle cost</th><th class="num">Faults</th></tr></thead>
    <tbody>${cellRows}</tbody></table></div>`;

  const machineRows = d.by_machine.map((m) => `<tr class="${m.idle_kwh > 0 ? 'row-highlight' : ''}">
    <td><b>${esc(m.machine_id)}</b></td>
    <td>${esc(m.cell)}</td>
    <td>${esc(m.machine_type)}</td>
    <td class="num">${fmtKwh(m.kwh)}</td>
    <td class="num">${fmtMoney(m.cost)}</td>
    ${tariffCells(m, false)}
    <td class="num">${fmtKwh(m.idle_kwh)}</td>
    <td class="num">${fmtMoney(m.idle_cost)}</td>
    <td class="num">${m.faults}</td>
  </tr>`).join('');
  const machineSection = `<div class="table-wrap"><table>
    <thead><tr><th>Machine</th><th>Cell</th><th>Type</th><th class="num">kWh</th><th class="num">Cost</th><th class="num">Peak kWh</th><th class="num">Normal kWh</th><th class="num">Off-Peak kWh</th><th class="num">Idle kWh</th><th class="num">Idle cost</th><th class="num">Faults</th></tr></thead>
    <tbody>${machineRows}</tbody></table></div>`;

  return `<div class="page-head">
    <div><h1>Energy &amp; Cost Reports</h1><p class="sub">Trustworthy per-shift, per-cell and per-machine numbers — ${esc(rangeText)}${filterBits ? ' · ' + esc(filterBits) : ''}. Faults excluded; odometer resets never go negative; boundary-crossing intervals split pro-rata to time; adjustments ledger folded in.</p></div>
    <button class="btn ghost sm" data-action="refresh">↻ Refresh</button>
  </div>
  ${filters}
  ${kpis}
  <div class="section"><div class="section-head"><h2>Time-of-Day tariff breakdown</h2><span class="side">${fmtKwh(t.kwh)} kWh · ${fmtMoney(t.cost)}</span></div>${tariffCards}</div>
  <div class="section"><div class="section-head"><h2>Top 3 energy-wasting machines — ${r.mode === 'week' && isRange ? 'week' : isRange ? 'period' : 'day'}</h2><span class="side">ranked by idle cost (₹); tie-break idle kWh</span></div>${podiumHtml(d.top_wasters_period, 'No idle waste in this period', 'Nothing to rank — idle energy is only counted on intervals where both bracketing readings are Idle.')}</div>
  <div class="section"><div class="section-head"><h2>Per shift</h2><span class="side">Shift C (22:00–06:00) is attributed to its start date</span></div>${shiftSection}</div>
  <div class="section"><div class="section-head"><h2>Per cell</h2><span class="side">C1 · C2 · C3</span></div>${cellSection}</div>
  <div class="section"><div class="section-head"><h2>Per machine</h2><span class="side">${d.by_machine.length} machines in filter · highlighted rows recorded idle waste</span></div>${machineSection}</div>`;
}

/* ------------------------------------------------------------------ data quality */
function renderQuality() {
  const q = state.quality;
  if (!q) return `<div class="empty-card"><b>No quality data</b></div>`;
  const s = q.summary;
  const kpis = `<div class="kpi-grid">
    <div class="kpi k-teal"><div class="kpi-label">Unique packets stored</div><div class="kpi-value">${s.unique_stored}</div><div class="kpi-sub">${s.receipts_logged} receipts logged</div></div>
    <div class="kpi k-green"><div class="kpi-label">Valid readings</div><div class="kpi-value">${s.valid_ok}</div><div class="kpi-sub">${s.mapped_ok} mapped to a machine</div></div>
    <div class="kpi k-red"><div class="kpi-label">Fault packets</div><div class="kpi-value">${s.fault_packets}</div><div class="kpi-sub">stored · excluded from kWh</div></div>
    <div class="kpi k-violet"><div class="kpi-label">Duplicate receipts</div><div class="kpi-value">${s.duplicate_receipts}</div><div class="kpi-sub">ignored by packet_id</div></div>
    <div class="kpi k-gray"><div class="kpi-label">Out-of-order receipts</div><div class="kpi-value">${s.out_of_order_receipts}</div><div class="kpi-sub">sorted by event time</div></div>
    <div class="kpi k-amber"><div class="kpi-label">Spikes suppressed</div><div class="kpi-value">${s.suppressed_spikes}</div><div class="kpi-sub">below sustain window</div></div>
    <div class="kpi k-red"><div class="kpi-label">Odometer resets</div><div class="kpi-value">${s.odometer_resets}</div><div class="kpi-sub">trip alerts raised</div></div>
    <div class="kpi k-gray"><div class="kpi-label">Unmapped / invalid</div><div class="kpi-value">${s.unmapped_packets}<small>/ ${s.invalid_receipts}</small></div><div class="kpi-sub">unmapped stored · invalid rejected</div></div>
  </div>`;

  const spikes = q.suppressed_spikes.length
    ? q.suppressed_spikes.map((sp) => `<div class="spike-card"><div class="spike-icon">🛡️</div><div>
        <div class="spike-title">${esc(sp.machine_id)} · ${esc(sp.packet_id)} — ${fmtNum(sp.kw_max, 2)} kW vs ${fmtNum(sp.rated_max_kw, 1)} kW rated <span class="flag flag-warn">NO ALERT</span></div>
        <div class="spike-detail">${fmtIST(sp.ts_ist, { year: true, seconds: true })} IST · meter ${esc(sp.meter_id)} · ${sp.samples} over-rated sample${sp.samples > 1 ? 's' : ''} · observed span ${fmtNum(sp.observed_span_seconds, 0)} s${sp.next_reading_gap_seconds !== null ? ' · next reading ' + fmtNum(sp.next_reading_gap_seconds, 0) + ' s later' : ''}. ${esc(sp.reason)}</div>
      </div></div>`).join('')
    : `<div class="empty-card"><b>No suppressed spikes</b>Every over-rated run either did not exceed the ${state.dash ? state.dash.config.overload_sustain_seconds : 10} s sustain window or was promoted to a sustained OVERLOAD alert.</div>`;

  const faultRows = q.faults.map((fx) => `<tr>
    <td><b>${esc(fx.packet_id)}</b></td><td>${esc(fx.meter_id)}</td><td>${esc(fx.machine_id || 'unmapped')}</td>
    <td class="nowrap">${fmtIST(fx.ts_ist, { year: true, seconds: true })} IST</td>
    <td class="num">${fx.kw_raw === null ? 'null' : esc(fx.kw_raw)}</td>
    <td class="num">${fx.kwh_total_raw === null ? 'null' : esc(fx.kwh_total_raw)}</td>
    <td><span class="flag flag-fault">FAULT</span> ${esc(fx.fault_reason || '')}</td>
  </tr>`).join('');
  const faultSection = q.faults.length
    ? `<div class="table-wrap"><table><thead><tr><th>Packet</th><th>Meter</th><th>Machine</th><th>Event time (IST)</th><th class="num">kw</th><th class="num">kwh_total</th><th>Reason / status</th></tr></thead><tbody>${faultRows}</tbody></table></div>`
    : `<div class="empty-card"><b>No fault packets</b>No −999 or null readings stored.</div>`;

  const resetRows = q.resets.length
    ? q.resets.map((rs) => `<div class="kv-row"><span class="k">${esc(rs.machine_id)} · ${esc(rs.meter_id)} · ${fmtIST(rs.ts_ist, { year: true, seconds: true })} IST</span><span class="v">${fmtNum(rs.prev_kwh_total, 2)} → ${fmtNum(rs.curr_kwh_total, 2)} kWh (Δ = ${fmtNum(rs.curr_kwh_total, 2)} kWh, not negative)</span></div>`).join('')
    : `<div class="muted" style="font-size:12.5px">No odometer resets in the stored data. If a breaker trip resets a counter, the interval energy becomes the new counter value (never negative) and a TRIP alert is raised.</div>`;

  const anomalies = [];
  q.duplicates.forEach((x) => anomalies.push(`<div class="kv-row"><span class="k">${esc(x.packet_id)} · ${esc(x.meter_id)} · duplicate @ ${fmtIST(x.received_at_ist, { year: true, seconds: true })} IST</span><span class="v"><span class="flag flag-info">IGNORED</span> ${esc(x.detail)}</span></div>`));
  q.out_of_order.forEach((x) => anomalies.push(`<div class="kv-row"><span class="k">${esc(x.packet_id)} · ${esc(x.meter_id)} · late arrival @ ${fmtIST(x.received_at_ist, { year: true, seconds: true })} IST</span><span class="v"><span class="flag flag-warn">OUT OF ORDER</span> sorted by event time</span></div>`));
  q.invalid.forEach((x) => anomalies.push(`<div class="kv-row"><span class="k">${esc(x.packet_id || '—')} · ${esc(x.meter_id || '—')} · invalid @ ${fmtIST(x.received_at_ist, { year: true, seconds: true })} IST</span><span class="v"><span class="flag flag-fault">INVALID</span> ${esc(x.detail)}</span></div>`));
  const anomalyHtml = anomalies.length ? anomalies.join('') : `<div class="muted" style="font-size:12.5px">No duplicates, out-of-order or invalid receipts logged.</div>`;

  const packetRows = state.packets.map((p) => `<tr class="${p.has_adjustment ? 'row-highlight' : ''}">
    <td class="nowrap">${fmtIST(p.ts_ist, { year: true, seconds: true })}<div class="muted mono" style="font-size:10.5px">raw ${esc(p.ts_raw)}</div></td>
    <td><b>${esc(p.packet_id)}</b></td>
    <td>${esc(p.meter_id)} → <b>${esc(p.machine_id || '—')}</b></td>
    <td class="num">${p.effective_ok ? fmtNum(p.kw_actual, 2) : '—'}<div class="muted" style="font-size:10.5px">raw ${p.kw_raw === null ? 'null' : esc(p.kw_raw)}${p.adjusted_kw !== null && p.adjusted_kw !== undefined ? ' → adj ' + fmtNum(p.adjusted_kw, 2) : ''}</div></td>
    <td class="num">${p.kwh_total_raw === null ? 'null' : fmtNum(p.kwh_total_raw, 2)}${p.adjusted_kwh !== null && p.adjusted_kwh !== undefined ? `<div class="muted" style="font-size:10.5px">adj ${fmtNum(p.adjusted_kwh, 2)}</div>` : ''}</td>
    <td>${p.effective_ok ? stateBadge(p.state) : '<span class="flag flag-fault">FAULT</span>'}</td>
    <td>${p.has_adjustment ? '<span class="flag flag-info">ADJUSTED</span>' : ''}${p.out_of_order ? '<span class="flag flag-warn">OUT-OF-ORDER</span>' : ''}${p.ct_multiplier !== 1 ? `<span class="flag flag-info">CT ×${esc(p.ct_multiplier)}</span>` : ''}${p.status === 'fault' ? ' ' + esc(p.fault_reason || '') : ''}</td>
  </tr>`).join('');
  const packetSection = state.packets.length
    ? `<div class="table-wrap"><table><thead><tr><th>Event time (IST) / raw ts</th><th>Packet</th><th>Meter → machine</th><th class="num">kW (actual)</th><th class="num">kwh_total</th><th>State / status</th><th>Flags</th></tr></thead><tbody>${packetRows}</tbody></table></div>`
    : `<div class="empty-card"><b>No packets stored yet</b>Load the sample feed from the Dashboard or POST to /ingest.</div>`;

  const meterRows = q.meter_health.map((mh) => `<tr>
    <td><b>${esc(mh.meter_id)}</b></td><td>${esc(mh.assigned_machine || '—')}</td>
    <td class="num">${mh.stored_packets}</td><td class="num">${mh.ok_packets}</td>
    <td class="num">${mh.fault_packets}</td><td class="num">${mh.duplicate_receipts}</td>
    <td class="num">${mh.out_of_order_receipts}</td><td class="nowrap">${mh.last_seen_ist ? fmtIST(mh.last_seen_ist, { year: true, seconds: true }) + ' IST' : '—'}</td>
  </tr>`).join('');

  return `<div class="page-head">
    <div><h1>Data Quality &amp; Raw Log</h1><p class="sub">Every unique packet is kept forever (append-only triggers block UPDATE/DELETE). Faults are counted and shown here but excluded from kWh/cost reports. Out-of-order packets are processed by event time.</p></div>
    <button class="btn ghost sm" data-action="refresh">↻ Refresh</button>
  </div>
  ${kpis}
  <div class="section"><div class="section-head"><h2>🛡️ Suppressed transient spikes — no alert raised</h2><span class="side">anti-alert-storm rule</span></div>${spikes}</div>
  <div class="section"><div class="section-head"><h2>Fault packets (retained, excluded from energy)</h2><span class="side">${q.faults.length} fault packet${q.faults.length === 1 ? '' : 's'}</span></div>${faultSection}</div>
  <div class="section grid-2">
    <div class="card"><div class="card-title">🔌 Odometer resets &amp; trip evidence</div><div class="kv-list">${resetRows}</div></div>
    <div class="card"><div class="card-title">🔁 Arrival anomalies — duplicates, late &amp; invalid</div><div class="kv-list">${anomalyHtml}</div></div>
  </div>
  <div class="section"><div class="section-head"><h2>Raw telemetry log — unique stored packets</h2><span class="side">${state.packets.length} shown · chronological by event time</span></div>${packetSection}</div>
  <div class="section"><div class="section-head"><h2>Meter health</h2><span class="side">counts include duplicate receipts only in the duplicates column</span></div>
    <div class="table-wrap"><table><thead><tr><th>Meter</th><th>Assigned machine</th><th class="num">Stored</th><th class="num">OK</th><th class="num">Faults</th><th class="num">Duplicates</th><th class="num">Out-of-order</th><th>Last seen (IST)</th></tr></thead><tbody>${meterRows}</tbody></table></div>
  </div>`;
}

/* ------------------------------------------------------------------ adjustments */
function machineOptions(selected) {
  const list = state.machinesList || [];
  if (!list.length) {
    return FALLBACK_MACHINES.map((id) => `<option value="${id}" ${id === selected ? 'selected' : ''}>${id}</option>`).join('');
  }
  return list.map((m) => `<option value="${esc(m.machine_id)}" ${m.machine_id === selected ? 'selected' : ''}>${esc(m.machine_id)} · ${esc(m.machine_type)} (${esc(m.cell)})</option>`).join('');
}

function packetOptionLabel(p) {
  const rawKw = p.kw_raw === null || p.kw_raw === undefined ? 'null' : fmtNum(p.kw_raw, 2);
  const rawKwh = p.kwh_total_raw === null || p.kwh_total_raw === undefined ? 'null' : fmtNum(p.kwh_total_raw, 2);
  let adj = '';
  if (p.has_adjustment) {
    const kwPart = p.adjusted_kw !== null && p.adjusted_kw !== undefined ? `${fmtNum(p.adjusted_kw, 2)} kW` : 'kW unchanged';
    const kwhPart = p.adjusted_kwh !== null && p.adjusted_kwh !== undefined ? `${fmtNum(p.adjusted_kwh, 2)} kWh` : 'kWh unchanged';
    adj = ` · corrected → ${kwPart}, ${kwhPart}`;
  }
  return `${p.packet_id} · ${p.machine_id || p.meter_id} · ${fmtIST(p.ts_ist, { year: true, seconds: true })} IST · raw ${rawKw} kW / ${rawKwh} kWh${adj}`;
}

function renderAdjustments() {
  const d = state.adjustments;
  if (!d) return `<div class="empty-card"><b>No ledger data</b></div>`;
  const pkts = (state.packets || []).slice().reverse(); // newest event first in the picker
  let form;
  if (d.can_adjust && pkts.length) {
    const opts = pkts.map((p) => `<option value="${esc(p.packet_id)}">${esc(packetOptionLabel(p))}</option>`).join('');
    form = `<div class="card"><div class="card-title">✏️ Record a manual correction <span class="muted" style="font-weight:400">(overrides fields of one raw packet at calculation time — the raw packet itself is never modified)</span></div>
        <form id="adj-form" class="form-grid">
          <label class="span-2">Packet to correct<select name="packet_id" required>${opts}</select></label>
          <label>Adjusted kW (optional)<input type="number" name="adjusted_kw" step="0.0001" min="0" placeholder="blank = keep raw"></label>
          <label>Adjusted kwh_total (optional)<input type="number" name="adjusted_kwh" step="0.0001" min="0" placeholder="blank = keep raw"></label>
          <label class="span-2">Reason (why)<input type="text" name="reason" maxlength="1000" required placeholder="e.g., meter under-read during voltage dip; verified against portable analyser"></label>
          <div class="form-actions"><button class="btn primary" type="submit">Record correction</button><span class="muted" style="align-self:center;font-size:12px">Provide adjusted_kw and/or adjusted_kwh. Corrections are folded into every report total, ToD/shift bucket, idle-waste figure, dashboard state and alert calculation. If several rows target the same packet, the latest value per field wins.</span></div>
        </form>
      </div>`;
  } else if (d.can_adjust) {
    form = `<div class="notice">No telemetry packets stored yet. Load the sample feed or push packets to <span class="mono">POST /ingest</span> before recording a correction.</div>`;
  } else {
    form = `<div class="notice">Read-only for your role (<b>${esc(state.user.role_label)}</b>). Maintenance (Meenakshi) and IT admin (Prakash) can record corrections; supervisors acknowledge alerts only.</div>`;
  }
  const fmtVal = (v, unit) => (v === null || v === undefined ? '<span class="muted">—</span>' : fmtNum(v, 2) + ' ' + unit);
  const rows = d.adjustments.map((a) => `<tr>
    <td>#${a.id}</td>
    <td><b>${esc(a.packet_id)}</b><div class="muted" style="font-size:11px">${esc(a.machine_id || a.meter_id)}${a.machine_type ? ' · ' + esc(a.machine_type) + ' · ' + esc(a.cell) : ' · ' + esc(a.meter_id)}</div></td>
    <td class="nowrap">${fmtIST(a.ts_ist, { year: true, seconds: true })} IST</td>
    <td class="num"><span class="muted">kW</span> ${a.raw_kw === null || a.raw_kw === undefined ? 'null' : fmtNum(a.raw_kw, 2)}<br><span class="muted">kWh</span> ${a.raw_kwh_total === null || a.raw_kwh_total === undefined ? 'null' : fmtNum(a.raw_kwh_total, 2)}</td>
    <td class="num">kW ${fmtVal(a.adjusted_kw, 'kW')}<br>kWh ${fmtVal(a.adjusted_kwh, 'kWh')}</td>
    <td>${esc(a.reason)}</td>
    <td>${esc(a.user.display_name)}<div class="muted" style="font-size:11px">${fmtIST(a.created_at_ist, { year: true, seconds: true })} IST</div></td>
  </tr>`).join('');
  const table = d.adjustments.length
    ? `<div class="table-wrap"><table><thead><tr><th>#</th><th>Packet / machine</th><th>Event time (IST)</th><th class="num">Raw reading</th><th class="num">Corrected values</th><th>Reason (why)</th><th>By (who) / when</th></tr></thead><tbody>${rows}</tbody></table></div>`
    : `<div class="empty-card"><b>No corrections yet</b>Manual corrections appear here with who and why. They are folded into every report total, tariff/shift bucket, idle-waste figure and alert calculation with no change to <span class="mono">raw_packets</span>.</div>`;
  return `<div class="page-head">
    <div><h1>Manual Adjustments Ledger</h1><p class="sub">Raw telemetry is immutable. A correction is stored separately as (packet_id, adjusted_kw, adjusted_kwh, user_id, reason) in the append-only <span class="mono">manual_adjustments</span> ledger (no edit / delete — reverse with a compensating entry).</p></div>
    <button class="btn ghost sm" data-action="refresh">↻ Refresh</button>
  </div>
  ${form}
  <div class="section"><div class="section-head"><h2>Ledger entries</h2><span class="side">${d.count} entr${d.count === 1 ? 'y' : 'ies'} · append-only</span></div>${table}</div>`;
}

/* ------------------------------------------------------------------ meter mapping */
function renderMapping() {
  const d = state.assignments;
  if (!d) return `<div class="empty-card"><b>No mapping data</b></div>`;
  const form = d.can_edit
    ? `<div class="card"><div class="card-title">🔁 Swap / assign a meter <span class="muted" style="font-weight:400">(closes the machine's current mapping at the effective time and opens the new one)</span></div>
        <form id="swap-form" class="form-grid">
          <label>Machine<select name="machine_id" required>${machineOptions('M05')}</select></label>
          <label>New meter ID<input type="text" name="new_meter_id" maxlength="64" required placeholder="e.g. EM-05C"></label>
          <label>Effective from (IST)<input type="datetime-local" name="effective_from" step="1" required></label>
          <label>CT multiplier<input type="number" name="ct_multiplier" step="0.0001" min="0.0001" value="1.0" required></label>
          <label class="span-2">Note<input type="text" name="note" maxlength="1000" placeholder="Reason / CT ratio details for the audit trail"></label>
          <div class="form-actions"><button class="btn primary" type="submit">Assign new meter from this time</button><span class="muted" style="align-self:center;font-size:12px">Half-open [from, to): readings at the effective instant belong to the new meter.</span></div>
        </form>
      </div>`
    : `<div class="notice">Read-only for your role (<b>${esc(state.user.role_label)}</b>). Maintenance (Meenakshi) and IT admin (Prakash) can change meter mappings.</div>`;
  const rows = d.assignments.map((a) => `<tr>
    <td><b>${esc(a.machine_id)}</b><div class="muted" style="font-size:11px">${esc(a.cell)} · ${esc(a.machine_type)}</div></td>
    <td><b>${esc(a.meter_id)}</b></td>
    <td class="nowrap">${fmtIST(a.valid_from_ist, { year: true })} IST</td>
    <td class="nowrap">${a.is_open_ended ? '<span class="pill pill-green">open-ended</span>' : fmtIST(a.valid_to_ist, { year: true }) + ' IST'}</td>
    <td class="num">× ${esc(a.ct_multiplier)}</td>
    <td>${esc(a.note || '')}</td>
    <td>${esc(a.created_by || 'seed')}<div class="muted" style="font-size:11px">${fmtIST(a.created_at_ist, { year: true })} IST</div></td>
  </tr>`).join('');
  return `<div class="page-head">
    <div><h1>Meter Mapping</h1><p class="sub">Meter identity is not 1-to-1 with machine identity over time. Each mapping is time-bounded <span class="mono">[valid_from, valid_to)</span>; a machine aggregates across its assignments, and odometer deltas are never chained across different meters or assignments.</p></div>
    <button class="btn ghost sm" data-action="refresh">↻ Refresh</button>
  </div>
  ${form}
  <div class="notice">${esc(d.ct_multiplier_note)}</div>
  <div class="section"><div class="section-head"><h2>Assignments</h2><span class="side">${d.assignments.length} mapping rows · M05 uses EM-05A before 10:00 IST and EM-05B after on 2026-11-10</span></div>
    <div class="table-wrap"><table><thead><tr><th>Machine</th><th>Meter</th><th>Valid from</th><th>Valid to</th><th class="num">CT multiplier</th><th>Note</th><th>Created by / when</th></tr></thead><tbody>${rows}</tbody></table></div>
  </div>`;
}

/* ------------------------------------------------------------------ actions */
async function loadSample() {
  state.loading = true;
  state.error = null;
  render();
  try {
    const res = await api('/api/sample/load', { method: 'POST', auth: false });
    const s = res.summary;
    if (s.accepted === 0 && s.fault === 0 && s.duplicate === s.received && s.received > 0) {
      toast(`Sample feed already loaded — nothing new added (${s.received} duplicates ignored).`, 'ok');
    } else {
      toast(`Sample feed: ${s.received} received · ${s.accepted} accepted · ${s.fault} fault · ${s.duplicate} duplicate · ${s.invalid} invalid. Alerts +${res.alerts_sync.inserted}.`, 'ok');
    }
    state.loading = false;
    await loadDashboard();
  } catch (e) {
    state.loading = false;
    state.error = e.message;
    render();
    toast(e.message, 'error');
  }
}

async function ackAlert(btn) {
  const id = btn.dataset.id;
  const ta = document.getElementById('rca-' + id);
  const note = ta ? ta.value.trim() : '';
  btn.disabled = true;
  try {
    const res = await api(`/alerts/${id}/ack`, { method: 'POST', body: { rca_note: note } });
    toast(`Alert acknowledged by ${res.acknowledged_by ? res.acknowledged_by.display_name : 'you'} — RCA note saved.`, 'ok');
    state.dash = null;
    state.dashReport = null;
    state.dashAlerts = [];
    if (state.tab === 'dashboard') await loadDashboard();
    else await loadAlerts();
  } catch (e) {
    btn.disabled = false;
    toast(e.message, 'error');
  }
}

async function submitAdjustment(form) {
  const fd = new FormData(form);
  const payload = { packet_id: fd.get('packet_id'), reason: (fd.get('reason') || '').trim() };
  const kwRaw = (fd.get('adjusted_kw') || '').toString().trim();
  const kwhRaw = (fd.get('adjusted_kwh') || '').toString().trim();
  if (kwRaw !== '') payload.adjusted_kw = Number(kwRaw);
  if (kwhRaw !== '') payload.adjusted_kwh = Number(kwhRaw);
  if (!payload.packet_id) throw new Error('Choose a packet to correct.');
  if (payload.adjusted_kw === undefined && payload.adjusted_kwh === undefined) throw new Error('Enter adjusted_kw and/or adjusted_kwh.');
  if (payload.adjusted_kw !== undefined && (!Number.isFinite(payload.adjusted_kw) || payload.adjusted_kw < 0)) throw new Error('Adjusted kW must be a number >= 0.');
  if (payload.adjusted_kwh !== undefined && (!Number.isFinite(payload.adjusted_kwh) || payload.adjusted_kwh < 0)) throw new Error('Adjusted kwh_total must be a number >= 0.');
  if (!payload.reason) throw new Error('Reason is required (why the correction was made).');
  const res = await api('/adjustments', { method: 'POST', body: payload });
  const bits = [];
  if (res.adjusted_kw !== null && res.adjusted_kw !== undefined) bits.push(`kW → ${res.adjusted_kw}`);
  if (res.adjusted_kwh !== null && res.adjusted_kwh !== undefined) bits.push(`kwh_total → ${res.adjusted_kwh}`);
  toast(`Correction #${res.id} saved for ${res.packet_id} (${bits.join(', ')}) by ${res.user.display_name}. Folded into reports and alerts.`, 'ok');
  state.reportData = null;
  state.dash = null;
  state.dashReport = null;
  state.dashAlerts = [];
  await loadAdjustments();
}

async function submitSwap(form) {
  const fd = new FormData(form);
  const machineId = fd.get('machine_id');
  const payload = {
    new_meter_id: (fd.get('new_meter_id') || '').trim(),
    effective_from: fd.get('effective_from'),
    ct_multiplier: Number(fd.get('ct_multiplier') || 1),
    note: (fd.get('note') || '').trim(),
  };
  if (!payload.new_meter_id) throw new Error('New meter ID is required.');
  if (!payload.effective_from) throw new Error('Effective-from time (IST) is required.');
  if (!Number.isFinite(payload.ct_multiplier) || payload.ct_multiplier <= 0) throw new Error('CT multiplier must be > 0.');
  const res = await api(`/api/machines/${encodeURIComponent(machineId)}/swap-meter`, { method: 'POST', body: payload });
  const a = res.assignment;
  toast(`${a.machine_id}: ${a.meter_id} mapped from ${fmtIST(a.valid_from_ist, { year: true })} IST (closed ${res.closed_assignment_ids.length} prior mapping${res.closed_assignment_ids.length === 1 ? '' : 's'}); alerts re-synced.`, 'ok');
  state.reportData = null;
  state.dash = null;
  state.dashReport = null;
  state.dashAlerts = [];
  await loadMapping();
}

/* ------------------------------------------------------------------ events */
document.addEventListener('click', async (ev) => {
  const el = ev.target.closest('[data-action]');
  if (!el) return;
  const action = el.dataset.action;
  try {
    if (action === 'nav') {
      if (state.tab !== el.dataset.tab) switchTab(el.dataset.tab);
    } else if (action === 'logout') {
      await doLogout();
    } else if (action === 'fill-login') {
      const u = document.getElementById('login-username');
      const p = document.getElementById('login-pin');
      if (u) u.value = el.dataset.user;
      if (p) p.value = el.dataset.pin;
      if (u) u.focus();
    } else if (action === 'load-sample') {
      await loadSample();
    } else if (action === 'refresh') {
      state.error = null;
      switchTab(state.tab);
    } else if (action === 'alert-filter') {
      state.alertsFilter = el.dataset.filter;
      await loadAlerts();
    } else if (action === 'ack') {
      await ackAlert(el);
    }
  } catch (e) {
    toast(e.message, 'error');
  }
});

document.addEventListener('submit', async (ev) => {
  const form = ev.target;
  ev.preventDefault();
  try {
    if (form.id === 'login-form') {
      await doLogin(form);
    } else if (form.id === 'report-form') {
      const fd = new FormData(form);
      state.report.date = fd.get('date') || state.report.date;
      state.report.mode = fd.get('mode') || 'day';
      state.report.shift = fd.get('shift') || 'all';
      state.report.cell = fd.get('cell') || 'all';
      await loadReport();
    } else if (form.id === 'adj-form') {
      await submitAdjustment(form);
    } else if (form.id === 'swap-form') {
      await submitSwap(form);
    }
  } catch (e) {
    toast(e.message, 'error');
  }
});

/* ------------------------------------------------------------------ boot + polling */
async function boot() {
  if (state.token) {
    try {
      const res = await api('/api/me');
      state.user = res.user;
      localStorage.setItem('cnc_user', JSON.stringify(res.user));
      await loadDashboard();
    } catch (e) {
      clearAuth();
      render();
    }
  } else {
    render();
  }
}

// Light polling so the dashboard reflects new gateway pushes.
setInterval(async () => {
  if (!state.user || !state.token) return;
  if (state.tab === 'dashboard' && !state.loading && !document.hidden) {
    await loadDashboard(true);
  } else if (!document.hidden && state.openCount === 0) {
    const before = state.openCount;
    await refreshOpenCount();
    if (state.openCount !== before) render();
  }
}, 15000);

boot();
