"use strict";

// The old token sign-in is replaced by Google + Face ID; forget any stored token.
try { localStorage.removeItem("hub-token"); } catch {}
const PASSKEY_HINT = "hub-passkey-on-this-device";
const hint = {
  get: () => { try { return localStorage.getItem(PASSKEY_HINT) === "1"; } catch { return false; } },
  set: (on) => { try { on ? localStorage.setItem(PASSKEY_HINT, "1") : localStorage.removeItem(PASSKEY_HINT); } catch {} },
};

// ---------- helpers ----------
const $ = (sel, root = document) => root.querySelector(sel);
const view = $("#view");
const sheet = $("#sheet");
const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const DAY_LABEL = { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" };
const BRAND = { group: "Speaker group", cast: "Chromecast", braviatv: "Sony Bravia", samsungtv: "Samsung TV", androidtv_remote: "Android TV", apple_tv: "Apple TV",
  wiim: "WiiM", dlna_dmr: "DLNA", homekit_controller: "HomeKit", matter: "Matter", ipp: "Printer", upnp: "Router", backup: "Home Assistant backup",
  ha: "Home Assistant", webostv: "LG TV", kasa: "Kasa", hue: "Hue", sonos: "Sonos", lg: "LG", govee: "Govee", thinq: "LG ThinQ", dyson: "Dyson", ecovacs: "Ecovacs", pentair: "Pentair", schlage: "Schlage", smt: "Smart Meter Texas", water: "My Water Advisor", atmos: "Atmos Energy", leviton: "Leviton", rainbird: "Rain Bird", ring: "Ring", nest: "Nest", lennox: "Lennox", tuya: "Smart Life", hub: "Hub" };
// These brands have no rename API, so the hub keeps the name.
const HUB_NAMED = new Set(["govee", "lg", "thinq", "dyson", "ecovacs", "pentair", "schlage", "smt", "water", "rainbird", "ring", "nest", "lennox", "tuya"]);

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// Every request has a time limit, so a slow brand can never leave a button or tab stuck.
// `signal` lets a tab switch cancel the previous tab's reads.
// Numbers in the unit a person would use (same rules as hub/units.py).
function fmtDuration(minutes) {         // 45 min · 1 h 20 min · 2 d 3 h
  if (minutes == null || Number.isNaN(minutes)) return "–";
  const m = Math.round(minutes);
  if (minutes > 0 && m === 0) return "under 1 min";
  if (m < 60) return `${m} min`;
  if (m < 1440) { const h = Math.floor(m / 60), r = m % 60; return r ? `${h} h ${r} min` : `${h} h`; }
  const hours = Math.round(minutes / 60), d = Math.floor(hours / 24), r = hours % 24;
  return r ? `${d} d ${r} h` : `${d} d`;
}
function fmtPower(watts) {              // 6.8 W · 680 W · 1.5 kW
  if (watts == null || Number.isNaN(watts)) return "–";
  if (Math.abs(watts) < 10) return `${watts.toFixed(1)} W`;
  if (Math.abs(watts) < 1000) return `${Math.round(watts).toLocaleString()} W`;
  return `${(watts / 1000).toLocaleString(undefined, { maximumFractionDigits: 1, minimumFractionDigits: 1 })} kW`;
}
function fmtEnergy(kwh) {               // 350 Wh · 4.2 kWh · 1,771 kWh
  if (kwh == null || Number.isNaN(kwh)) return "–";
  if (Math.abs(kwh) < 1) return `${Math.round(kwh * 1000)} Wh`;
  if (Math.abs(kwh) < 10) return `${kwh.toFixed(1)} kWh`;
  return `${Math.round(kwh).toLocaleString()} kWh`;
}

let freshInsights = false;   // set by the refresh button: insight results are recomputed instead of reused
async function api(method, path, body, { timeout = method === "GET" ? 12000 : 20000, signal } = {}) {
  if (freshInsights && method === "GET" && /^\/api\/(insights|energy|tou|reconcile|hvac|pool)\b/.test(path)) {
    path += (path.includes("?") ? "&" : "?") + "fresh=1";
  }
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeout);
  const onAbort = () => ctl.abort();
  signal?.addEventListener("abort", onAbort, { once: true });
  let res;
  try {
    res = await fetch(path, {
      method,
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: ctl.signal,
    });
  } catch (err) {
    if (signal?.aborted) { const e = new Error("Cancelled"); e.name = "AbortError"; throw e; }
    if (ctl.signal.aborted) throw new Error("The hub took too long to answer. Try again.");
    throw new Error("Can't reach the hub. Check Wi‑Fi or Tailscale.");
  } finally { clearTimeout(timer); signal?.removeEventListener("abort", onAbort); }
  noteVersion(res.headers.get("X-Hub-Version"));
  const data = res.headers.get("content-type")?.includes("json") ? await res.json() : null;
  // Only the hub's own "Sign in required" means you're signed out. A brand saying 401 (Rain Bird, Ring or Nest
  // rejecting a password or code) is shown as an error instead.
  if (res.status === 401 && !path.startsWith("/api/auth/") && data?.detail === "Sign in required") {
    state.signedIn = false; drawVersion(); showLogin(); throw new Error("Sign in required");
  }
  if (!res.ok) {
    const detail = data?.detail;
    throw new Error(typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map((d) => String(d.msg).replace(/^Value error, /, "")).join("; ") : `Error ${res.status}`);
  }
  return data;
}

// ---------- which version is answering ----------
// Every answer names the hub's version. When it differs from the one this page was opened with, the page is out of date.
let pageVersion = null, pageName = "", pageOld = false;
const versionName = (v) => v?.name || v?.commit || "unknown version";
const versionFull = (v) => v?.name && v.commit && v.name !== v.commit ? `${v.name} (${v.commit})` : versionName(v);
// The label in the header, on every tab: the version you're using, and whether an update is on its way.
function drawVersion() {
  const el = document.getElementById("ver"), v = state.version;
  if (!el) return;
  el.hidden = !(v?.commit && state.signedIn);
  if (el.hidden) return;
  if (v.commit === pageVersion) pageName = versionName(v);
  const name = versionName(v);
  const [cls, text] = pageOld ? ["warn", `${pageName || pageVersion} · old page`] : v.state === "trying" ? ["busy", `${name} · trying update`]
    : v.state === "switching" ? ["busy", `${name} · switching`] : v.state === "checking" ? ["busy", `${name} · just updated`] : ["", `${name} · live`];
  el.className = `ver ${cls}`;
  el.textContent = text;
  el.setAttribute("aria-label", `Hub version ${text}. Open what's new`);
  clearTimeout(verTimer);
  if (v.state !== "live") verTimer = setTimeout(loadVersion, v.state === "checking" ? 8000 : 3000);
}
let verTimer;
document.getElementById("ver")?.addEventListener("click", () => { if (!sheet.open) ["trying", "switching"].includes(state.version?.state) ? openUpdate() : openNotes(); });
function noteVersion(v) {
  if (!v) return;
  pageVersion ??= v;
  const old = v !== pageVersion;
  if (old !== pageOld) { pageOld = old; drawVersion(); }
  let bar = document.getElementById("new-version");
  if (!old) return bar?.remove();
  if (bar || document.getElementById("upd-wait")) return;       // the update sheet reloads by itself
  bar = document.createElement("div");
  bar.id = "new-version"; bar.className = "new-version"; bar.setAttribute("role", "status");
  bar.innerHTML = `<span><b>The hub was updated.</b> This page is still the old version.</span><button class="pill small primary">Load the new one</button>`;
  bar.querySelector("button").onclick = () => location.reload();
  document.querySelector(".top").after(bar);
}
const sinceText = (t) => { const d = new Date(t * 1000), time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return d.toDateString() === new Date().toDateString() ? time : `${d.toLocaleDateString([], { month: "short", day: "numeric" })}, ${time}`; };
const liveLine = () => state.version?.commit ? `Live: ${versionName(state.version)}, since ${sinceText(state.version.started)}` : "Releases and branches";
async function loadVersion() {
  try { state.version = await api("GET", "/api/version"); } catch { if (state.version && state.version.state !== "live") { clearTimeout(verTimer); verTimer = setTimeout(loadVersion, 3000); } return; }
  const line = document.getElementById("live-line");
  if (line) line.textContent = liveLine();
  drawVersion();
  const from = sessionStorage.getItem("updating");
  if (!from || waitingForHub) return;       // still waiting: the message is for the page after the reload
  sessionStorage.removeItem("updating");
  const [commit, kind] = from.split(" ");
  if (commit !== state.version.commit) toast(`You're on the new version, ${versionName(state.version)}`);
  else toast(kind === "update" ? `The update didn't take. You're still on ${versionName(state.version)}` : `Restarted. Same version, ${versionName(state.version)}`);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden && state.signedIn) loadVersion(); });

let toastTimer;
function toast(msg) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2800);
}

// Toast with an Undo button (for changes that are easy to take back).
function toastUndo(msg, undo) {
  const el = $("#toast");
  el.innerHTML = `<span>${esc(msg)}</span><button class="toast-btn">Undo</button>`;
  el.classList.add("show", "actionable");
  el.querySelector(".toast-btn").onclick = () => { el.classList.remove("show", "actionable"); undo(); };
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show", "actionable"), 5000);
}

// In-app replacements for confirm() and prompt(): a small sheet with the question and two buttons.
function ask(message, { ok = "OK", cancel = "Cancel", danger = false, input = null, placeholder = "" } = {}) {
  return new Promise((resolve) => {
    let dlg = document.getElementById("ask");
    if (!dlg) { dlg = document.createElement("dialog"); dlg.id = "ask"; dlg.className = "ask"; document.body.append(dlg); }
    const [head, ...rest] = String(message).split("\n\n");
    dlg.innerHTML = `<form method="dialog">
      <p class="ask-title">${esc(head)}</p>${rest.length ? `<p class="ask-text">${esc(rest.join(" "))}</p>` : ""}
      ${input !== null ? `<input class="ask-input" value="${esc(input)}" placeholder="${esc(placeholder)}" autocomplete="off">` : ""}
      <div class="ask-btns"><button class="pill" value="cancel">${esc(cancel)}</button>
        <button class="pill ${danger ? "danger solid" : "primary"}" value="ok">${esc(ok)}</button></div></form>`;
    const field = dlg.querySelector(".ask-input");
    dlg.onclose = () => resolve(dlg.returnValue === "ok" ? (field ? field.value : true) : (field ? null : false));
    dlg.returnValue = "";
    dlg.showModal();
    (field || dlg.querySelector('[value="ok"]')).focus();
    field?.select();
    field?.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); dlg.close("ok"); } });
  });
}
const askText = (message, value = "", placeholder = "") => ask(message, { input: value ?? "", placeholder, ok: "Save" });

function debounce(fn, ms) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}

function setSync(text) { $("#sync").textContent = text; }

// ---------- state ----------
const state = { tab: "rooms", group: "lights", devices: [], favorites: [], rooms: [], scenes: [], schedules: [], errors: [], hue: null, status: null, signedIn: false, me: null, passkeys: [] };

async function loadDevices({ fresh = false, signal } = {}) {
  const data = await api("GET", "/api/devices" + (fresh ? "?fresh=1" : ""), undefined, { signal, timeout: fresh ? 30000 : 12000 });
  state.devices = data.devices;
  state.rooms = data.rooms;
  state.favorites = data.favorites || [];
  state.errors = data.errors;
  setSync("Updated " + new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }));
}

// ---------- tabs ----------
document.querySelectorAll(".tabs button").forEach((btn) =>
  btn.addEventListener("click", () => switchTab(btn.dataset.tab)));

const TITLES = { rooms: "Home", now: "Now", scenes: "Scenes", group: "Devices", schedules: "Schedules", insights: "Insights", settings: "More", admin: "Hub health" };
const NAV_TAB = { scenes: "rooms", group: "rooms", admin: "settings" };   // pages reached from another tab keep that tab lit
let tabAbort = new AbortController();
let renderSeq = 0;
let shown = { tab: null, html: null };

function setTitle(text) {
  $("#title").textContent = text;
  document.querySelector(".top").classList.toggle("long", text.length > 11);
}

function switchTab(tab) {
  if (tab === "settings" && (state.tab !== "settings" || settingsPanel)) settingsPanel = null;
  if (tab === state.tab && shown.tab === tab) { window.scrollTo({ top: 0, behavior: "smooth" }); return render(true); }
  tabAbort.abort();                 // cancel the previous tab's reads
  tabAbort = new AbortController();
  state.tab = tab;
  shown = { tab: null, html: null };
  document.querySelectorAll(".tabs button").forEach((b) => {
    const on = b.dataset.tab === (NAV_TAB[tab] || tab);
    b.classList.toggle("active", on);
    b.setAttribute("aria-current", on ? "page" : "false");
  });
  setTitle(TITLES[tab]);
  window.scrollTo(0, 0);
  render(true);
}

// Draw only when the HTML actually changed, so a refresh never swaps the element under a finger.
function setView(html) {
  if (shown.tab === state.tab && shown.html === html) return;
  view.innerHTML = html;
  shown = { tab: state.tab, html };
}
const skeleton = (n = 6) => `<div class="skeleton">${'<div class="sk"></div>'.repeat(n)}</div>`;

// Draw the tab from memory at once, then fetch and redraw, but only if the user is still on that tab
// and no newer render has started (fixes the tab that showed another tab's content, or stayed blank).
async function render(fetch = false, { fresh = false } = {}) {
  const seq = ++renderSeq, tab = state.tab, signal = tabAbort.signal;
  const live = () => seq === renderSeq && tab === state.tab;
  freshInsights = fresh;
  try {
    if (tab === "rooms") {
      state.devices.length ? renderRooms() : setView(skeleton());
      if (fetch || fresh || !state.devices.length) {
        await Promise.all([loadDevices({ fresh, signal }), loadGlance(signal).then(() => { if (live() && state.devices.length) renderRooms(); })]);
        if (live()) renderRooms();
      }
    }
    if (tab === "group") {
      state.devices.length ? renderGroup() : setView(skeleton());
      if (fetch || fresh || !state.devices.length) { await loadDevices({ fresh, signal }); if (live()) renderGroup(); }
    }
    if (tab === "scenes") {
      state.scenes.length ? renderScenes() : setView(skeleton(4));
      if (fetch || fresh) { const sc = await api("GET", "/api/scenes" + (fresh ? "?fresh=1" : ""), undefined, { signal }); state.scenes = sc; if (live()) renderScenes(); }
    }
    if (tab === "schedules") {
      state.schedules.length ? renderSchedules() : setView(skeleton(4));
      if (fetch || fresh) {
        const [data] = await Promise.all([
          api("GET", "/api/schedules" + (fresh ? "?fresh=1" : ""), undefined, { signal }),
          state.devices.length ? null : loadDevices({ signal }),
        ]);
        state.schedules = data.schedules; state.errors = data.errors;
        if (live()) renderSchedules();
      }
    }
    if (tab === "insights") {
      if (!state.insights) setView(skeleton(3));
      await renderInsights(fetch || !state.insights);
    }
    if (tab === "settings") {
      if (!state.status) setView(skeleton(5)); else if (!settingsBusy()) renderSettings();
      if (fetch || fresh || !state.status) {
        const [status, passkeys] = await Promise.all([
          api("GET", "/api/status", undefined, { signal }),
          state.me?.email ? api("GET", "/api/auth/passkeys", undefined, { signal }) : [],
          loadDevices({ signal }),
        ]);
        state.status = status; state.hue = status.hue; state.passkeys = passkeys;
        // Don't redraw under someone typing a password or key.
        if (live() && !settingsBusy()) renderSettings();
      }
    }
    if (tab === "admin") await renderAdmin({ fetch: true, signal, live });
    if (tab === "now") await renderNow({ fetch: true, signal, live });
  } catch (err) {
    if (err.name === "AbortError" || !live()) return;
    if (!state.signedIn) return;
    if (view.querySelector(".skeleton") || !view.children.length) { view.innerHTML = `<div class="error">${esc(err.message)}</div>`; shown = { tab: null, html: null }; }
    else toast(err.message);
  }
}

function settingsBusy() {
  if (view.contains(document.activeElement) && document.activeElement.matches("input, select, textarea")) return true;
  return [...view.querySelectorAll("input[type=password], input[type=email], input[type=text]:not([readonly])")].some((i) => i.value && i.defaultValue !== i.value);
}

function errorsHtml() {
  return state.errors.map((e) => `<div class="error">${esc(e)}</div>`).join("");
}

// ---------- rooms ----------
function deviceSub(d) {
  const parts = [BRAND[d.brand] || d.brand];
  if (!d.online) parts.push("Not responding");
  else if (d.kind === "speaker") parts.push(d.playing ? (d.media ? `Playing ${d.media}` : "Playing") : "Paused");
  else if (d.kind === "tv") parts.push(d.on ? (d.media ? `On · ${d.media}` : "On") : "Off");
  else if (d.kind === "blind") parts.push(d.media || (d.on ? "Open" : "Closed"));
  else if (["doorbell", "camera"].includes(d.kind)) parts.push([d.media, d.battery != null && d.battery <= 25 ? `battery ${d.battery}%` : ""].filter(Boolean).join(" · "));
  else if (["appliance", "purifier", "pool", "meter", "sprinkler", "thermostat", "sensor"].includes(d.kind)) parts.push(d.media || (d.on == null ? "Idle" : d.on ? "On" : "Off"));
  else if (d.kind === "lock") parts.push([d.media, d.battery != null && d.battery <= 25 ? `battery ${d.battery}%` : ""].filter(Boolean).join(" · "));
  else if (d.kind === "vacuum") parts.push([d.media, d.battery != null ? `${d.battery}% battery` : ""].filter(Boolean).join(" · "));
  else if (d.on && d.brightness) parts.push(`${d.brightness}%`);
  else parts.push(d.on ? "On" : "Off");
  return parts.join(" · ");
}

// ---------- icons ----------
const ICON_PATHS = {
  light: '<path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-4 10.5c.7.7 1 1.5 1 2.5h6c0-1 .3-1.8 1-2.5A6 6 0 0 0 12 3z"/>',
  plug: '<path d="M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4"/>',
  speaker: '<rect x="6" y="3" width="12" height="18" rx="3"/><circle cx="12" cy="14" r="3"/><circle cx="12" cy="7.5" r="1"/>',
  tv: '<rect x="3" y="5" width="18" height="12" rx="2"/><path d="M8 21h8"/>',
  appliance: '<rect x="4" y="3" width="16" height="18" rx="2.5"/><circle cx="12" cy="13" r="4"/><path d="M8 6.5h.01M11 6.5h.01"/>',
  vacuum: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="2.5"/><path d="M12 3.5v3"/>',
  purifier: '<path d="M12 12c0-4 1-8 4-8s3 4 0 6M12 12c4 0 8 1 8 4s-4 3-6 0M12 12c0 4-1 8-4 8s-3-4 0-6M12 12c-4 0-8-1-8-4s4-3 6 0"/>',
  pool: '<path d="M3 16c2 0 2-1.5 4.5-1.5S10 16 12 16s2-1.5 4.5-1.5S19 16 21 16M3 20c2 0 2-1.5 4.5-1.5S10 20 12 20s2-1.5 4.5-1.5S19 20 21 20M8 13V6a2 2 0 0 1 4 0M14 13V6a2 2 0 0 1 4 0"/>',
  lock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
  unlock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.6-1.8"/>',
  meter: '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
  sprinkler: '<path d="M12 3s6 6.5 6 11a6 6 0 0 1-12 0c0-4.5 6-11 6-11z"/>',
  blind: '<path d="M4 4h16M5 4v13M19 4v13M5 8h14M5 12h14M5 16h14M12 17v3"/>',
  thermostat: '<circle cx="12" cy="12" r="8.5"/><path d="M12 8v4l2.5 2.5"/>',
  doorbell: '<rect x="7" y="2.5" width="10" height="19" rx="5"/><circle cx="12" cy="14" r="2.5"/><circle cx="12" cy="7" r="1"/>',
  camera: '<rect x="3" y="6" width="13" height="12" rx="2"/><path d="m16 10 5-3v10l-5-3z"/>',
  sparkle: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8zM19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8z"/>',
  power: '<path d="M12 3v8M6.3 7a8 8 0 1 0 11.4 0"/>',
  upload: '<path d="M12 16V4M7 9l5-5 5 5M5 20h14"/>',
  house: '<path d="M3 11 12 4l9 7v9a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"/>',
  database: '<ellipse cx="12" cy="5.5" rx="7.5" ry="2.5"/><path d="M4.5 5.5v13c0 1.4 3.4 2.5 7.5 2.5s7.5-1.1 7.5-2.5v-13M4.5 12c0 1.4 3.4 2.5 7.5 2.5s7.5-1.1 7.5-2.5"/>',
  list: '<path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
  cpu: '<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/>',
  refresh: '<path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7"/>',
  heart: '<path d="M12 20s-7-4.4-7-10a4 4 0 0 1 7-2.6A4 4 0 0 1 19 10c0 5.6-7 10-7 10z"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
};
ICON_PATHS.dimmer = ICON_PATHS.light;
Object.assign(ICON_PATHS, {
  flame: '<path d="M12 3c1 3.5 5 5.5 5 10a5 5 0 0 1-10 0c0-2.2 1.2-3.6 2.4-4.6.2 1.6 1 2.6 2.1 3 .1-3.2-.2-5.7.5-8.4z"/>',
  drop: '<path d="M12 3s6 6.5 6 11a6 6 0 0 1-12 0c0-4.5 6-11 6-11z"/>',
  printer: '<path d="M7 9V3h10v6M7 17H5a2 2 0 0 1-2-2v-4a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2h-2"/><rect x="7" y="14" width="10" height="7" rx="1"/>',
  gauge: '<path d="M4.5 17a8.5 8.5 0 1 1 15 0"/><path d="m12 13 4-4"/><circle cx="12" cy="13" r="1.2"/>',
  thermo: '<path d="M10 14.5V5a2 2 0 0 1 4 0v9.5a4 4 0 1 1-4 0z"/><path d="M12 11v6"/>',
  battery: '<rect x="3" y="7" width="16" height="10" rx="2"/><path d="M21 11v2M6 10v4"/>',
  motion: '<circle cx="13" cy="4.5" r="1.8"/><path d="m9 21 2.5-6 2.5 2v4M8 12l2.5-4.5 3.5 1.5 2.5 3M11.5 15 10 9.5"/>',
});
ICON_PATHS.sensor = ICON_PATHS.gauge;
function icon(name, cls = "ic") {
  return `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true">${ICON_PATHS[name] || ICON_PATHS.power}</svg>`;
}
function deviceIcon(d) {
  if (d.kind === "lock") return icon(d.on ? "lock" : "unlock");
  if (d.kind === "meter" || d.kind === "sensor") {
    const text = `${d.brand} ${d.name} ${(d.details || []).map((x) => x.label).join(" ")}`.toLowerCase();
    if (/atmos|gas/.test(text)) return icon("flame");
    if (/water|flow|leak|moisture|humidity/.test(text)) return icon("drop");
    if (/ipp|printer|ink|toner/.test(text)) return icon("printer");
    if (/temperature|thermo/.test(text)) return icon("thermo");
    if (/motion|occupancy|presence/.test(text)) return icon("motion");
    if (/smt|electric|power|energy|kwh/.test(text)) return icon("meter");
    if (/battery/.test(text)) return icon("battery");
    return icon("gauge");
  }
  return icon(d.kind);
}
const isReadout = (d) => d.kind === "meter" || d.kind === "sensor";

// The number that matters on a tile, large, with a short line under it.
function tileValue(d) {
  if (!d.online) return { big: "", small: "Not responding" };
  const t = d.thermostat;
  if (d.kind === "thermostat" && t) {
    const set = t.mode === "COOL" ? t.cool : t.mode === "HEAT" ? t.heat : null;
    const doing = t.hvac === "HEATING" ? "Heating" : t.hvac === "COOLING" ? "Cooling" : t.mode === "OFF" ? "Off" : "Idle";
    return { big: t.current != null ? `${Math.round(t.current)}°` : "", small: set != null && doing !== "Off" ? `${doing} to ${Math.round(set)}°` : doing };
  }
  if (d.kind === "lock") return { big: d.on ? "Locked" : "Unlocked", small: d.battery != null && d.battery <= 25 ? `battery ${d.battery}%` : "" };
  if (d.kind === "speaker") return { big: d.playing ? "Playing" : "Paused", small: d.media || "" };
  if (d.kind === "tv") return { big: d.on ? "On" : "Off", small: d.on ? (d.media || d.source || "") : "" };
  if (d.kind === "blind") return { big: d.level != null ? `${d.level}%` : (d.on ? "Open" : "Closed"), small: d.level != null ? (d.level ? "open" : "closed") : "" };
  if (["light", "dimmer"].includes(d.kind)) return { big: d.on ? (d.brightness ? `${d.brightness}%` : "On") : "Off", small: d.on && d.watts ? `${Math.round(d.watts)} W` : "" };
  if (d.kind === "plug") return { big: d.on ? (d.watts != null ? `${d.watts < 10 ? d.watts.toFixed(1) : Math.round(d.watts)} W` : "On") : "Off", small: d.on && d.watts != null ? "on" : "" };
  if (isReadout(d)) {
    const first = (d.details || [])[0];
    const media = d.media || "";
    const m = media.match(/^(.*?)(-?\d[\d.,]*\s*(?:%|°F?|°C?|[A-Za-z]{1,5})?)$/);
    if (first && !media) return { big: first.value, small: first.label };
    if (m) return { big: m[2].trim(), small: m[1].replace(/[·:\s]+$/, "") };
    return { big: media.split(" · ")[0] || "–", small: media.split(" · ").slice(1).join(" · ") };
  }
  if (d.kind === "sprinkler") return { big: d.on ? "Watering" : "Idle", small: d.media || "" };
  const sub = tileStatus(d);
  return { big: d.on == null ? "" : d.on ? "On" : "Off", small: sub === "On" || sub === "Off" ? "" : sub };
}
const slideKind = (d) => d.online && (d.capabilities.includes("brightness") ? "brightness" : d.capabilities.includes("position") ? "position" : null);

// A device is "active" when it's on, playing, running or unlocked (unlocked is a warning).
function isActive(d) {
  if (!d.online) return false;
  if (d.kind === "speaker") return !!d.playing;
  if (d.kind === "lock") return false;
  return !!d.on;
}

function deviceTile(d) {
  const active = isActive(d);
  const toggles = d.capabilities.includes("onoff") && d.online;
  const slide = slideKind(d);
  const lvl = slide === "brightness" ? (d.on ? d.brightness ?? 100 : 0) : slide === "position" ? d.level ?? (d.on ? 100 : 0) : null;
  const style = [active && d.color ? `--glow:${esc(d.color)}` : "", lvl != null ? `--lvl:${lvl}%` : ""].filter(Boolean).join(";");
  const unlocked = d.kind === "lock" && d.online && !d.on;
  const v = tileValue(d);
  const iconHtml = toggles
    ? `<button class="tile-icon" data-toggle="${esc(d.id)}" aria-label="${esc(d.name)}: turn ${active ? "off" : "on"}" aria-pressed="${active}">${deviceIcon(d)}</button>`
    : `<span class="tile-icon">${deviceIcon(d)}</span>`;
  return `
    <div class="dtile ${active ? "active" : ""} ${d.online ? "" : "offline"} ${unlocked ? "alert" : ""} ${d.color && active ? "tinted" : ""} ${isReadout(d) ? "readout" : ""} ${slide ? "slidable" : ""}"
      data-id="${esc(d.id)}" ${slide ? `data-slide="${slide}"` : ""} ${toggles ? "data-tap-toggle" : ""} style="${style}">
      ${slide ? `<span class="tile-fill" aria-hidden="true"></span>` : ""}
      ${iconHtml}
      <button class="tile-body" data-open="${esc(d.id)}" aria-label="${esc(d.name)}, ${esc([v.big, v.small].filter(Boolean).join(", "))}. Open controls">
        <span class="tile-name">${esc(d.name)}</span>
        <span class="tile-val">${v.big ? `<b>${esc(String(v.big).replace(/\s+%$/, "%"))}</b>` : ""}${v.small ? `<span>${esc(v.small)}</span>` : ""}</span>
      </button>
      ${d.kind === "sprinkler" && d.on ? `<button class="pill danger tile-act" data-stop="${esc(d.id)}">Stop</button>` : ""}
      ${unlocked ? `<button class="pill primary tile-act" data-lock="${esc(d.id)}">Lock</button>` : ""}
    </div>`;
}

function tileStatus(d) {
  // deviceSub without the brand prefix: the tile has less room.
  return deviceSub(d).split(" · ").slice(1).join(" · ") || (d.on ? "On" : "Off");
}

let glance = null;
async function loadGlance(signal) {
  try { glance = await api("GET", "/api/home", undefined, { signal }); } catch (err) { if (err.name === "AbortError") throw err; }
  if (!state.scenes.length) { try { state.scenes = await api("GET", "/api/scenes", undefined, { signal }); } catch (err) { if (err.name === "AbortError") throw err; } }
}

function glanceHtml() {
  const alerts = [];
  for (const d of state.devices) {
    if (d.kind === "lock" && d.online && !d.on) alerts.push({ level: "serious", title: `${d.name} is unlocked`, act: `<button class="pill small primary" data-lock="${esc(d.id)}">Lock</button>` });
    else if (d.battery != null && d.battery <= 15 && d.online) alerts.push({ level: "warning", title: `${d.name}: battery ${d.battery}%`, open: d.id });
  }
  const running = state.devices.filter((d) => d.kind === "sprinkler" && d.on);
  for (const d of running) alerts.push({ level: "good", title: `${d.name} is watering`, text: d.media || "", act: `<button class="pill small danger" data-stop="${esc(d.id)}">Stop</button>` });
  const offline = state.devices.filter((d) => !d.online);
  if (offline.length) alerts.push({ level: "warning", title: offline.length === 1 ? `${offline[0].name} isn't responding` : `${offline.length} devices aren't responding`,
    text: offline.slice(0, 4).map((d) => d.name).join(", ") + (offline.length > 4 ? "…" : "") });
  for (const a of glance?.alerts || []) alerts.push(a);

  const cards = [];
  const w = state.devices.filter((d) => d.online && d.watts > 0 && isActive(d)).reduce((s, d) => s + d.watts, 0);
  if (w) cards.push({ label: "Using now", value: w >= 1000 ? `${(w / 1000).toFixed(1)} kW` : `${Math.round(w)} W`, sub: "devices that report it", go: "now" });
  for (const r of glance?.readings || []) cards.push(r);
  const lvlIcon = { good: "✓", warning: "!", serious: "!" };
  return { alerts: alerts.length ? `<div class="card attention">${alerts.slice(0, 5).map((a) => `
      <div class="row rec" ${a.go ? `data-go="${esc(a.go)}"` : a.open ? `data-open="${esc(a.open)}"` : ""}>
        <span class="status status-${a.level}" aria-hidden="true">${lvlIcon[a.level] || "!"}</span>
        <div class="main"><span class="name">${esc(a.title)}</span>${a.text ? `<span class="sub">${esc(a.text)}</span>` : ""}</div>
        ${a.act || (a.do === "rooms-out" ? `<button class="pill small primary" data-rooms-out>See changes</button>` : "") || (a.go || a.open ? icon("chevron", "ic chev") : "")}</div>`).join("")}</div>` : "",
    cards: cards.length ? `<div class="glance">${cards.map((c) => `
      <button class="gcard" ${c.go ? `data-go="${esc(c.go)}"` : ""}><span class="g-label">${esc(c.label)}</span>
        <span class="g-value">${esc(c.value)}</span><span class="g-sub">${esc(c.sub || "")}</span></button>`).join("")}</div>` : "" };
}

function sceneStripHtml() {
  if (!state.scenes.length) return "";
  const pick = [...state.scenes].sort((a, b) => (b.active - a.active)).slice(0, 8);
  return `<div class="filter-chips scene-strip" aria-label="Scenes">${pick.map((sc) => `
      <button class="fchip ${sc.active ? "on" : ""}" data-scene="${esc(sc.id)}"><span class="swatch mini" style="--h:${sceneHue(sc.name)}" aria-hidden="true"></span>${esc(sc.name)}${sc.group ? ` <span class="muted">· ${esc(sc.group)}</span>` : ""}</button>`).join("")}
      <button class="fchip" data-go="scenes">All scenes ${icon("chevron", "ic chev")}</button></div>`;
}

const onTiles = () => state.tab === "rooms" || state.tab === "group";
function renderRooms() {
  if (state.tab === "group") return renderGroup();
  const groups = state.rooms.map((r) => ({ room: r, devices: state.devices.filter((d) => d.room_id === r.id) }));
  const readouts = state.devices.filter((d) => d.room_id == null && isReadout(d));
  const unassigned = state.devices.filter((d) => d.room_id == null && !isReadout(d) && !d.members?.length);
  const section = (title, devices, roomId) => {
    const on = devices.filter(isActive).length;
    const canPower = devices.some((d) => d.capabilities.includes("onoff"));
    return `
      <section class="room" ${roomId != null ? `data-room="${roomId}"` : ""}>
        <div class="room-head">
          <h2>${esc(title)}</h2>
          <span class="room-count">${on ? `${on} on` : ""}</span>
          ${roomId == null && title === "No room yet" ? `<span class="room-actions"><button class="chip-btn" data-rooms-suggest>${icon("sparkle", "ic")} Sort into rooms</button></span>` : ""}
          ${roomId != null && canPower ? `<span class="room-actions">
            <button class="chip-btn" data-room-power="${roomId}" data-on="true" aria-label="All on in ${esc(title)}">All on</button>
            <button class="chip-btn" data-room-power="${roomId}" data-on="false" aria-label="All off in ${esc(title)}">All off</button>
          </span>` : ""}
        </div>
        <div class="tile-grid">${devices.map(deviceTile).join("")}</div>
      </section>`;
  };
  const favs = state.favorites.map((id) => state.devices.find((d) => d.id === id)).filter(Boolean);
  const g = glanceHtml();
  let html = `${groupChipsHtml()}${g.alerts}${roomlessHtml()}
    ${favs.length ? `<section class="room favs"><div class="room-head"><h2>Favorites</h2></div><div class="tile-grid">${favs.map(deviceTile).join("")}</div></section>` : ""}
    ${g.cards}${sceneStripHtml()}${speakerGroupsHtml()}`;
  for (const { room, devices } of groups) if (devices.length) html += section(room.name, devices, room.id);
  if (unassigned.length) html += section("No room yet", unassigned, null) + `<p class="note">Hold a device to rename it, put it in a room or add it to Favorites.</p>`;
  if (readouts.length) html += section("Meters and sensors", readouts, null);
  if (!state.devices.length) html = `<p class="empty">Looking for devices… Hue, Kasa, Sonos and Schlage come from Home Assistant (Settings → Home Assistant); Govee appears on its own.</p>`;
  setView(html + errorsHtml());
}

// Redraw one tile (and the counts) in place, instead of the whole page.
function patchTile(d) {
  const tiles = view.querySelectorAll(`.dtile[data-id="${CSS.escape(d.id)}"]`);      // a favorite shows twice
  if (!tiles.length) return renderRooms();
  for (const tile of tiles) {
    const tmp = document.createElement("div");
    tmp.innerHTML = deviceTile(d).trim();
    tile.replaceWith(tmp.firstElementChild);
  }
  const chips = view.querySelector(".group-chips");
  if (chips) chips.outerHTML = groupChipsHtml();
  const att = view.querySelector(".attention, .glance");
  if (att && (d.kind === "lock" || d.watts)) return renderRooms();
  shown = { tab: null, html: null };  // the page no longer matches the last full draw
}
function setDeviceOn(d, on) { if (d.kind === "speaker") d.playing = on; else d.on = on; }
const pendingToggle = new Map();

view.addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-toggle]");
  if (!btn) return;
  const d = state.devices.find((x) => x.id === btn.dataset.toggle);
  if (!d) return;
  // Optimistic: flip now, send, and put it back only if the hub says no. Rapid taps are fine:
  // only the latest tap's answer counts.
  const turnOn = !isActive(d);
  const was = !turnOn;
  setDeviceOn(d, turnOn);
  patchTile(d);
  const tap = (pendingToggle.get(d.id) || 0) + 1;
  pendingToggle.set(d.id, tap);
  try {
    await api("POST", `/api/devices/${encodeURIComponent(d.id)}/state`, { on: turnOn });
    if (pendingToggle.get(d.id) === tap) toastUndo(`${d.name} ${d.kind === "speaker" ? (turnOn ? "playing" : "paused") : turnOn ? "on" : "off"}`, () => btn.isConnected ? btn.click() : view.querySelector(`[data-toggle="${CSS.escape(d.id)}"]`)?.click());
  } catch (err) {
    if (pendingToggle.get(d.id) === tap) { setDeviceOn(d, was); if (onTiles()) patchTile(d); }
    toast(`${d.name}: ${err.message}`);
  }
});

// Tiles: tap toggles (devices that turn on and off) or opens; hold opens the controls; slide sideways sets
// brightness or position, like the Home app.
let gesture = null;
view.addEventListener("pointerdown", (e) => {
  const tile = e.target.closest(".dtile");
  if (!tile || e.button > 0 || e.target.closest(".tile-act, .tile-icon")) return;
  const d = state.devices.find((x) => x.id === tile.dataset.id);
  if (!d) return;
  gesture = { tile, d, x: e.clientX, y: e.clientY, id: e.pointerId, mode: null, value: null,
    timer: setTimeout(() => { if (gesture && !gesture.mode) { gesture.mode = "hold"; navigator.vibrate?.(10); openDevice(d.id); } }, 480) };
});
view.addEventListener("pointermove", (e) => {
  const g = gesture;
  if (!g || e.pointerId !== g.id) return;
  const dx = e.clientX - g.x, dy = e.clientY - g.y;
  if (!g.mode && Math.abs(dy) > 10) { clearTimeout(g.timer); gesture = null; return; }   // scrolling
  if (!g.mode && Math.abs(dx) > 10) {
    clearTimeout(g.timer);
    if (!g.tile.dataset.slide) { gesture = null; return; }
    g.mode = "slide";
    g.tile.classList.add("sliding");
    g.tile.setPointerCapture(e.pointerId);
  }
  if (g.mode === "slide") {
    const r = g.tile.getBoundingClientRect();
    g.value = Math.max(0, Math.min(100, Math.round(((e.clientX - r.left) / r.width) * 100)));
    g.tile.style.setProperty("--lvl", `${g.value}%`);
    const big = g.tile.querySelector(".tile-val b");
    if (big) big.textContent = `${g.value}%`;
    e.preventDefault();
  }
});
async function endGesture(e) {
  const g = gesture;
  if (!g || e.pointerId !== g.id) return;
  clearTimeout(g.timer);
  gesture = null;
  if (g.mode === "hold") { suppressNextClick = true; return; }
  if (g.mode !== "slide" || e.type === "pointercancel") { g.tile.classList.remove("sliding"); return; }
  suppressNextClick = true;
  const { d } = g, field = g.tile.dataset.slide, before = { on: d.on, brightness: d.brightness, level: d.level };
  if (field === "brightness") { d.on = g.value > 0; if (g.value > 0) d.brightness = g.value; }
  else { d.level = g.value; d.on = g.value > 0; }
  patchTile(d);
  try {
    await api("POST", `/api/devices/${encodeURIComponent(d.id)}/state`, field === "brightness" ? (g.value > 0 ? { on: true, brightness: g.value } : { on: false }) : { position: g.value });
  } catch (err) { Object.assign(d, before); if (onTiles()) patchTile(d); toast(`${d.name}: ${err.message}`); }
}
view.addEventListener("pointerup", endGesture);
view.addEventListener("pointercancel", endGesture);
let suppressNextClick = false;
view.addEventListener("click", (e) => {
  if (suppressNextClick) { suppressNextClick = false; e.stopImmediatePropagation(); e.preventDefault(); return; }
  // a tap anywhere on a tile that turns on and off toggles it
  const body = e.target.closest(".dtile[data-tap-toggle] .tile-body");
  if (body) { e.stopImmediatePropagation(); body.closest(".dtile").querySelector("[data-toggle]")?.click(); }
}, true);
view.addEventListener("contextmenu", (e) => { if (e.target.closest(".dtile")) e.preventDefault(); });

// Links from the Home tab's cards: "insights:gas", "now", "scenes", "settings:backup"
view.addEventListener("click", (e) => {
  const go = e.target.closest("[data-go]");
  if (!go || e.target.closest("button:not([data-go]) , a")) return;
  const [tab, sub] = go.dataset.go.split(":");
  if (tab === "insights" && sub) insightView = sub;
  switchTab(tab);
  if (tab === "settings" && sub) {
    settingsPanel = { backup: "Backup to your S3 bucket" }[sub] || null;
    if (view.querySelector(".set-index")) showSettingsPanel(settingsPanel);
  }
});

view.addEventListener("change", async (e) => {
  const id = e.target.dataset.power;
  if (!id) return;
  const on = e.target.checked;
  const dev = state.devices.find((d) => d.id === id);
  try {
    await api("POST", `/api/devices/${encodeURIComponent(id)}/state`, { on });
    if (dev) dev.on = on;
    renderRooms();
  } catch (err) { e.target.checked = !on; toast(err.message); }
});

view.addEventListener("click", async (e) => {
  const stopBtn = e.target.closest("[data-stop]");
  if (stopBtn) {
    stopBtn.disabled = true;
    try { await api("POST", `/api/devices/${encodeURIComponent(stopBtn.dataset.stop)}/state`, { action: "stop" }); toast("Stopped"); await loadDevices(); render(false); }
    catch (err) { toast(err.message); stopBtn.disabled = false; }
    return;
  }
  const lockBtn = e.target.closest("[data-lock]");
  if (lockBtn) {
    lockBtn.disabled = true;
    try { await api("POST", `/api/devices/${encodeURIComponent(lockBtn.dataset.lock)}/state`, { locked: true }); toast("Locking…"); await loadDevices(); render(false); }
    catch (err) { toast(err.message); lockBtn.disabled = false; }
    return;
  }
  const open = e.target.closest("[data-open]");
  if (open) return openDevice(open.dataset.open);
  const roomBtn = e.target.closest("[data-room-power]");
  if (roomBtn) {
    const on = roomBtn.dataset.on === "true";
    const roomId = Number(roomBtn.dataset.roomPower);
    const targets = state.devices.filter((d) => d.room_id === roomId && d.online && d.kind !== "lock" && !d.members?.length && d.capabilities.includes("onoff"));
    const before = targets.map((d) => isActive(d));
    targets.forEach((d) => setDeviceOn(d, on));
    renderRooms();
    try {
      const r = await api("POST", `/api/rooms/${roomId}/state`, { on });
      if (!r.ok) {
        toast(`${r.failed.length} device(s) didn't respond`);
        targets.forEach((d, i) => { if (r.failed.includes(d.id)) setDeviceOn(d, before[i]); });
        if (onTiles()) renderRooms();
      }
    } catch (err) {
      toast(err.message);
      targets.forEach((d, i) => setDeviceOn(d, before[i]));
      if (onTiles()) renderRooms();
    }
  }
});

// ---------- device sheet ----------
// ---------- the date range control (Now and every Insights section) ----------
// A range is { days, end }: end is the last day, or null for "up to now".
const isoDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const addDays = (iso, n) => { const d = new Date(`${iso}T12:00`); d.setDate(d.getDate() + n); return isoDay(d); };
const RANGES = {};             // key -> { get, set }: set() stores the range and shows it
const rangeQuery = (r) => `days=${r.days}${r.end ? `&end=${r.end}` : ""}`;
const rangePresets = (key) => key === "now" ? [1, 7, 28, 90] : [7, 14, 28, 90];

function rangeText(r) {
  if (!r.end && r.days === 1) return "Latest 24 hours";
  const last = r.end || isoDay(new Date()), first = addDays(last, 1 - r.days);
  const f = (iso, year) => new Date(`${iso}T12:00`).toLocaleDateString([], { month: "short", day: "numeric", ...(year ? { year: "numeric" } : {}) });
  const year = last.slice(0, 4) !== String(new Date().getFullYear()) || first.slice(0, 4) !== last.slice(0, 4);
  return r.days === 1 ? f(last, year) : `${f(first, year && first.slice(0, 4) !== last.slice(0, 4))} – ${r.end ? f(last, year) : "today"}`;
}

function rangeBar(key) {
  const r = RANGES[key].get();
  return `<div class="range-bar" data-range="${key}">
    <span class="range-nav"><button data-r-step="-1" aria-label="Earlier dates">‹</button>
      <button data-r-pick aria-label="Choose dates, showing ${esc(rangeText(r))}">${esc(rangeText(r))}</button>
      <button data-r-step="1" aria-label="Later dates" ${r.end ? "" : "disabled"}>›</button></span>
    <span class="segmented">${rangePresets(key).map((n) => `<button class="${n === r.days ? "on" : ""}" data-r-days="${n}" aria-pressed="${n === r.days}" aria-label="${n === 1 ? "One day" : `${n} days`}">${n}d</button>`).join("")}</span>
    ${r.end ? `<button class="pill small" data-r-latest>Latest</button>` : ""}</div>`;
}

document.addEventListener("click", (e) => {
  const bar = e.target.closest("[data-range]");
  if (!bar) return;
  const key = bar.dataset.range, { get, set } = RANGES[key], r = get(), today = isoDay(new Date());
  const step = e.target.closest("[data-r-step]"), days = e.target.closest("[data-r-days]");
  const settle = (n, end) => set({ days: n, end: end && end < today ? end : null });
  if (step) return settle(r.days, addDays(r.end || today, Number(step.dataset.rStep) * r.days));
  if (days) return settle(Number(days.dataset.rDays), r.end);
  if (e.target.closest("[data-r-latest]")) return set({ days: r.days, end: null });
  if (!e.target.closest("[data-r-pick]")) return;
  const last = r.end || today;
  openSheet("Choose dates", `<label class="field"><span>From</span><input type="date" id="r-from" max="${today}" value="${addDays(last, 1 - r.days)}"></label>
    <label class="field"><span>To</span><input type="date" id="r-to" max="${today}" value="${last}"></label>
    <div class="inline"><button class="pill primary" id="r-ok">Show these dates</button></div>`);
  $("#r-ok", sheet).addEventListener("click", () => {
    const a = $("#r-from", sheet).value, b = $("#r-to", sheet).value;
    const n = Math.round((new Date(`${b}T12:00`) - new Date(`${a}T12:00`)) / 86400000) + 1;
    if (!(n >= 1) || b > today) { toast("Pick a first day, and a last day that isn't before it or in the future"); return; }
    if (n > 366) { toast("Pick up to a year"); return; }
    settle(n, b);
    sheet.close();
  });
});

function openSheet(title, body) {
  sheet.innerHTML = `
    <div class="sheet-head"><h2>${esc(title)}</h2><button class="pill" data-close>Done</button></div>
    <div class="sheet-body">${body}</div>`;
  sheet.showModal();
}
sheet.addEventListener("click", (e) => {
  if (e.target === sheet || e.target.closest("[data-close]")) sheet.close();
});
sheet.addEventListener("close", () => render(state.tab !== "settings"));

function openDevice(id) {
  const d = state.devices.find((x) => x.id === id);
  if (!d) return;
  const roomOptions = [`<option value="">No room</option>`]
    .concat(state.rooms.map((r) => `<option value="${r.id}" ${r.id === d.room_id ? "selected" : ""}>${esc(r.name)}</option>`))
    .join("");
  const caps = new Set(d.capabilities);
  openSheet(d.name, `
    <label class="field"><span>${HUB_NAMED.has(d.brand) || d.id.startsWith("ha:") ? "Name" : `Name (also changes it in the ${esc(BRAND[d.brand] || d.brand)} app)`}</span>
      <input type="text" id="f-name" value="${esc(d.name)}" maxlength="32"></label>
    <label class="field"><span>Room</span><select id="f-room">${roomOptions}</select></label>
    <label class="row fav-row"><span class="main"><span class="name small">Show in Favorites</span></span>
      <span class="switch"><input type="checkbox" id="f-star" ${state.favorites.includes(d.id) ? "checked" : ""}><span></span></span></label>
    ${caps.has("playback") && d.on !== false || d.kind === "speaker" ? `<div class="field"><span id="f-media">${esc(d.media || (d.kind === "tv" ? "TV" : "Nothing playing"))}</span>
      <div class="inline media">
        <button class="pill" data-play="previous" aria-label="Previous">⏮</button>
        <button class="pill primary" data-play="${d.playing ? "pause" : "play"}" aria-label="Play or pause">${d.playing ? "⏸" : "▶"}</button>
        <button class="pill" data-play="next" aria-label="Next">⏭</button>
      </div></div>` : ""}
    ${caps.has("volume") && d.volume != null ? `<label class="field"><span>Volume <b id="f-vol-v">${d.volume}</b></span>
      <input type="range" id="f-vol" min="0" max="100" value="${d.volume}"></label>` : ""}
    ${caps.has("mute") && d.muted != null ? `<label class="field inline"><span>Mute</span>
      <span class="switch"><input type="checkbox" id="f-mute" ${d.muted ? "checked" : ""}><span></span></span></label>` : ""}
    ${caps.has("favorites") && d.online ? `<label class="field"><span>Play a Sonos favorite</span>
      <select id="f-fav"><option value="">Loading…</option></select></label>` : ""}
    ${caps.has("source") && d.sources.length ? `<label class="field"><span>Input or app</span><select id="f-src">
      ${d.source ? "" : `<option value="">Choose…</option>`}${d.sources.map((x) => `<option value="${esc(x.id)}" ${x.id === d.source ? "selected" : ""}>${esc(x.label)}</option>`).join("")}</select></label>` : ""}
    ${caps.has("zones") ? `<div class="field"><span>${esc(d.media || "")}</span>
      <div class="inline"><label class="inline"><span>Run for</span>
        <select id="f-minutes">${[5, 10, 15, 20, 30, 45, 60].map((m) => `<option value="${m}" ${m === 10 ? "selected" : ""}>${m} min</option>`).join("")}</select></label>
        ${d.on ? `<button class="pill danger" id="f-stop">Stop watering</button>` : ""}</div>
      <div class="card">${d.zones.map((z) => `
        <div class="row ${z.running ? "running" : ""}">
          <input type="text" class="zone-name" data-zone-name="${esc(z.id)}" value="${esc(z.name || "")}" placeholder="Zone ${esc(z.id)}" aria-label="Name for zone ${esc(z.id)}" maxlength="24">
          <span class="sub-value">Zone ${esc(z.id)}</span>
          <input type="number" class="zone-area" data-zone-area="${esc(z.id)}" value="${z.area_sqft ?? ""}" min="0" placeholder="sq ft" aria-label="Area of zone ${esc(z.id)} in square feet">
          ${z.schedule ? `<button class="pill" data-zone-sched="${esc(z.id)}" title="${esc(`${z.schedule.minutes} min at ${z.schedule.starts.join(", ") || "no start times"}`)}">Schedule</button>` : ""}
          <button class="pill ${z.running ? "danger" : "primary"}" data-zone="${esc(z.id)}">${z.running ? "Stop" : "Run"}</button>
        </div>`).join("")}</div></div>
      <label class="field"><span>Rain delay</span><select id="f-raindelay">${[0, 1, 2, 3, 5, 7, 14].map((n) => `<option value="${n}" ${n === (d.rain_delay ?? 0) ? "selected" : ""}>${n ? `${n} day${n > 1 ? "s" : ""}` : "Off"}</option>`).join("")}</select></label>
      ${d.details.length ? "" : `<p class="note">The controller's own programs appear here when it reports them.</p>`}
      <div class="field"><span>Smart programs (run by the hub)</span><div id="f-programs"><p class="note">Loading…</p></div></div>` : ""}
    ${caps.has("lock") ? `<div class="field"><span>${esc(d.media || "")}</span><div class="inline">
      <button class="pill primary" id="f-lock" ${d.online ? "" : "disabled"}>Lock</button>
      <button class="pill danger" id="f-unlock" ${d.online ? "" : "disabled"}>Unlock</button></div>
      <p class="note">Unlocking takes a second tap to confirm. Shortcuts and scripts can lock, but never unlock.</p></div>` : ""}
    ${caps.has("actions") && d.actions.length ? `<div class="field"><span>${esc(d.media || "Controls")}</span>
      <div class="inline actions">${d.actions.map((a) => {
        const locked = a.id === "START" && d.ready === false;
        return `<button class="pill ${a.id === "START" || a.id === "clean" || a.id === "resume" ? "primary" : ""}" data-action="${esc(a.id)}" ${locked ? "disabled" : ""}>${esc(a.label)}</button>`;
      }).join("")}</div>
      ${d.ready === false ? `<p class="note">To start it from here, choose the cycle and press <b>Remote Start</b> on the machine. LG requires this so a machine can't be started by accident. Pause and power off always work.</p>` : ""}
      ${d.ready === true ? `<p class="note">Remote Start is on. The cycle chosen on the machine will run.</p>` : ""}</div>` : ""}
    ${d.delay_max ? `<div class="field"><span>Delayed start</span><div class="inline">
      <input type="number" id="f-delay" min="1" max="${d.delay_max}" value="3" aria-label="Hours from now" ${d.ready ? "" : "disabled"}>
      <button class="pill" id="f-delay-go" ${d.ready ? "" : "disabled"}>Start in hours</button></div></div>` : ""}
    ${caps.has("thermostat") && d.thermostat ? thermostatHtml(d.thermostat) : ""}
    ${caps.has("snapshot") ? `<div class="field"><span>Camera</span>
      <button class="pill" id="f-snap">Take a snapshot</button><div id="f-snap-img"></div></div>` : ""}
    ${caps.has("events") ? `<div class="field"><span>Recent events</span><div class="card" id="f-events"><div class="row"><span class="sub">Loading…</span></div></div></div>` : ""}
    ${caps.has("position") ? `<label class="field"><span>Position <b id="f-pos-v">${d.level ?? 0}% open</b></span>
      <input type="range" id="f-pos" min="0" max="100" step="5" value="${d.level ?? 0}"></label>` : ""}
    ${caps.has("level") && !caps.has("blind") ? `<label class="field"><span>Fan speed <b id="f-level-v">${d.level ?? "Auto"}</b></span>
      <input type="range" id="f-level" min="1" max="${d.level_max ?? 10}" value="${d.level ?? 5}"></label>` : ""}
    ${d.details.length ? `<div class="field"><span>${d.kind === "sprinkler" ? "Programs on the controller" : "Readings"}</span><div class="card">${d.details.map((x) => `
      <div class="row"><span class="main"><span class="name small">${esc(x.label)}</span></span><span class="sub-value">${esc(x.value)}</span></div>`).join("")}</div></div>` : ""}
    ${d.controls?.length ? `<div class="field"><span>Controls</span><div class="card">${d.controls.map((c) => `
      <div class="row"><span class="main"><span class="name small">${esc(c.label)}</span></span>${
        c.type === "select" ? `<select data-ctl="${esc(c.id)}" aria-label="${esc(c.label)}">${c.options.map((o) => `<option ${o === c.value ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`
        : c.type === "number" ? `<input type="number" data-ctl="${esc(c.id)}" aria-label="${esc(c.label)}" value="${esc(c.value ?? "")}" ${c.min != null ? `min="${c.min}"` : ""} ${c.max != null ? `max="${c.max}"` : ""} ${c.step != null ? `step="${c.step}"` : ""}>${c.unit ? ` <span class="sub">${esc(c.unit)}</span>` : ""}`
        : c.type === "button" ? `<button class="pill" data-ctl-press="${esc(c.id)}">Press</button>`
        : `<span class="switch"><input type="checkbox" data-ctl="${esc(c.id)}" aria-label="${esc(c.label)}" ${c.value ? "checked" : ""}><span></span></span>`}</div>`).join("")}</div></div>` : ""}
    ${d.battery != null ? `<p class="note">Battery ${d.battery}%</p>` : ""}
    ${caps.has("brightness") ? `<label class="field"><span>Brightness <b id="f-bri-v">${d.brightness ?? 100}%</b></span>
      <input type="range" id="f-bri" min="1" max="100" value="${d.brightness ?? 100}"></label>` : ""}
    ${caps.has("color") ? `<label class="field"><span>Color</span><input type="color" id="f-color" value="${esc(d.color || "#ffffff")}"></label>` : ""}
    ${caps.has("color_temp") ? `<label class="field"><span>White: cool to warm</span>
      <input class="temp-range" type="range" id="f-ct" min="${d.mirek_min ?? 153}" max="${d.mirek_max ?? 500}" value="${d.mirek ?? 366}"></label>` : ""}
    ${["light", "dimmer", "plug", "appliance", "pool", "tv", "purifier"].includes(d.kind) ? `<div class="field"><span>Power when on</span>
      <div class="inline"><span class="sub" id="f-watts">Not entered</span><button class="pill small" data-watts="${esc(d.id)}" data-watts-name="${esc(d.name)}" id="f-watts-btn">Set watts</button></div>
      <p class="note">Only needed for big loads the meter can't single out, such as incandescent fixtures. LED lights can be left alone.</p></div>` : ""}
    <p class="note">${esc(d.model || "")}</p>`);
  api("GET", "/api/energy/watts").then((r) => {
    const w = r.watts[d.id];
    const label = $("#f-watts", sheet), btn = $("#f-watts-btn", sheet);
    if (label && w) { label.textContent = `${w} W`; btn.textContent = "Edit"; btn.dataset.wattsNow = w; }
  }).catch(() => {});

  const send = debounce(async (body) => {
    try { await api("POST", `/api/devices/${encodeURIComponent(id)}/state`, body); }
    catch (err) { toast(err.message); }
  }, 250);

  $("#f-name", sheet).addEventListener("change", async (e) => {
    const name = e.target.value.trim();
    if (!name || name === d.name) return;
    try { await api("PATCH", `/api/devices/${encodeURIComponent(id)}`, { name }); d.name = name; toast("Renamed"); }
    catch (err) { toast(err.message); e.target.value = d.name; }
  });
  $("#f-star", sheet).addEventListener("change", async (e) => {
    const on = e.target.checked;
    try {
      await api("PATCH", `/api/devices/${encodeURIComponent(id)}`, { favorite: on });
      state.favorites = on ? [...state.favorites, id] : state.favorites.filter((x) => x !== id);
      toast(on ? "Added to Favorites" : "Removed from Favorites");
    } catch (err) { e.target.checked = !on; toast(err.message); }
  });
  $("#f-room", sheet).addEventListener("change", async (e) => {
    const room_id = e.target.value ? Number(e.target.value) : null;
    try { await api("PATCH", `/api/devices/${encodeURIComponent(id)}`, { room_id }).then((r) => sentToast(r.sent)); d.room_id = room_id; }
    catch (err) { toast(err.message); }
  });
  $("#f-bri", sheet)?.addEventListener("input", (e) => {
    $("#f-bri-v", sheet).textContent = `${e.target.value}%`;
    send({ brightness: Number(e.target.value) });
  });
  $("#f-color", sheet)?.addEventListener("input", (e) => send({ color: e.target.value }));
  $("#f-ct", sheet)?.addEventListener("input", (e) => send({ mirek: Number(e.target.value) }));
  $("#f-vol", sheet)?.addEventListener("input", (e) => {
    $("#f-vol-v", sheet).textContent = e.target.value;
    send({ volume: Number(e.target.value) });
  });
  $("#f-mute", sheet)?.addEventListener("change", (e) => send({ muted: e.target.checked }));
  sheet.querySelectorAll("[data-ctl]").forEach((el) => el.addEventListener("change", () =>
    send({ control: el.dataset.ctl, value: el.type === "checkbox" ? el.checked : el.type === "number" ? Number(el.value) : el.value })));
  sheet.querySelectorAll("[data-ctl-press]").forEach((el) => el.addEventListener("click", () => send({ control: el.dataset.ctlPress })));
  const fav = $("#f-fav", sheet);
  if (fav) {
    api("GET", `/api/devices/${encodeURIComponent(id)}/favorites`).then((list) => {
      fav.innerHTML = `<option value="">${list.length ? "Choose…" : "No favorites in the Sonos app"}</option>` +
        list.map((f) => `<option>${esc(f)}</option>`).join("");
    }).catch(() => { fav.innerHTML = `<option value="">Couldn't load favorites</option>`; });
    fav.addEventListener("change", async () => {
      if (!fav.value) return;
      try { await api("POST", `/api/devices/${encodeURIComponent(id)}/state`, { favorite: fav.value }); toast(`Playing ${fav.value}`); }
      catch (err) { toast(err.message); }
    });
  }
  $("#f-pos", sheet)?.addEventListener("input", (e) => { $("#f-pos-v", sheet).textContent = `${e.target.value}% open`; });
  $("#f-pos", sheet)?.addEventListener("change", (e) => send({ position: Number(e.target.value) }));
  $("#f-level", sheet)?.addEventListener("input", (e) => {
    $("#f-level-v", sheet).textContent = e.target.value;
    send({ level: Number(e.target.value) });
  });
  const act = async (body, btn, done) => {
    if (btn) btn.disabled = true;
    try { await api("POST", `/api/devices/${encodeURIComponent(id)}/state`, body); toast(done); sheet.close(); }
    catch (err) { toast(err.message); if (btn) btn.disabled = false; }
  };
  $("#f-lock", sheet)?.addEventListener("click", (e) => act({ locked: true }, e.target, "Locking…"));
  $("#f-stop", sheet)?.addEventListener("click", (e) => act({ action: "stop" }, e.target, "Stopped"));
  sheet.querySelectorAll("[data-zone]").forEach((btn) => btn.addEventListener("click", () => {
    const z = d.zones.find((x) => x.id === btn.dataset.zone);
    if (z?.running) return act({ action: "stop" }, btn, "Stopped");
    const minutes = Number($("#f-minutes", sheet).value);
    act({ zone: Number(btn.dataset.zone), minutes }, btn, `Zone ${btn.dataset.zone}: ${minutes} min`);
  }));
  $("#f-raindelay", sheet)?.addEventListener("change", (e) =>
    act({ rain_delay_days: Number(e.target.value) }, null, Number(e.target.value) ? `Rain delay: ${e.target.value} day(s)` : "Rain delay off"));
  sheet.querySelectorAll("[data-zone-area]").forEach((input) => input.addEventListener("change", async () => {
    try { await api("PUT", `/api/rainbird/zones/${input.dataset.zoneArea}`, { area_sqft: Number(input.value) || null }); toast("Zone area saved"); }
    catch (err) { toast(err.message); }
  }));
  sheet.querySelectorAll("[data-zone-sched]").forEach((btn) => btn.addEventListener("click", () =>
    openZoneSchedule(d, d.zones.find((z) => z.id === btn.dataset.zoneSched))));
  if (caps.has("zones")) loadPrograms(d);
  if (caps.has("thermostat")) bindThermostat(d, act);
  if (caps.has("events")) loadRingEvents(d);
  $("#f-snap", sheet)?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    e.target.textContent = "Asking the camera…";
    try {
      const res = await fetch(`/api/ring/${encodeURIComponent(d.id)}/snapshot`, { credentials: "same-origin" });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
      const url = URL.createObjectURL(await res.blob());
      $("#f-snap-img", sheet).innerHTML = `<img class="snapshot" src="${url}" alt="Snapshot from ${esc(d.name)}">`;
    } catch (err) { toast(err.message); }
    e.target.disabled = false;
    e.target.textContent = "Take another";
  });
  sheet.querySelectorAll("[data-zone-name]").forEach((input) => input.addEventListener("change", async () => {
    try { await api("PUT", `/api/rainbird/zones/${input.dataset.zoneName}`, { name: input.value.trim() }); toast("Zone renamed"); }
    catch (err) { toast(err.message); }
  }));
  const unlock = $("#f-unlock", sheet);
  let armed = null;
  unlock?.addEventListener("click", () => {
    if (!armed) {
      unlock.textContent = "Tap again to unlock";
      armed = setTimeout(() => { armed = null; unlock.textContent = "Unlock"; }, 4000);
      return;
    }
    clearTimeout(armed); armed = null;
    act({ locked: false }, unlock, "Unlocking…");
  });
  sheet.querySelectorAll("[data-action]").forEach((btn) => btn.addEventListener("click",
    () => act({ action: btn.dataset.action }, btn, `${btn.textContent}: sent`)));
  $("#f-delay-go", sheet)?.addEventListener("click", (e) =>
    act({ delay_start_hours: Number($("#f-delay", sheet).value) }, e.target, "Delayed start set"));
  $("#f-src", sheet)?.addEventListener("change", (e) => e.target.value && send({ source: e.target.value }));
  sheet.querySelectorAll("[data-play]").forEach((btn) => btn.addEventListener("click", async () => {
    const playback = btn.dataset.play;
    try {
      await api("POST", `/api/devices/${encodeURIComponent(id)}/state`, { playback });
      if (playback === "play" || playback === "pause") {
        d.playing = playback === "play";
        btn.dataset.play = d.playing ? "pause" : "play";
        btn.textContent = d.playing ? "⏸" : "▶";
      } else {
        // Skipping changes the track: show the new title.
        await loadDevices();
        const fresh = state.devices.find((x) => x.id === id);
        if (fresh?.media) $("#f-media", sheet).textContent = fresh.media;
      }
    } catch (err) { toast(err.message); }
  }));
}

// ---------- scenes ----------
function sceneHue(name) {
  let h = 0;
  for (const c of name) h = (h * 31 + c.charCodeAt(0)) % 360;
  return h;
}

function renderScenes() {
  if (!state.scenes.length) {
    setView(`<p class="empty">No scenes yet. Hue scenes come from Home Assistant once it's connected in Settings.</p>`);
    return;
  }
  const groups = {};
  for (const s of state.scenes) (groups[s.group || "Other"] ||= []).push(s);
  const names = Object.keys(groups);
  if (!state.sceneGroup || !groups[state.sceneGroup]) {
    state.sceneGroup = names.find((g) => groups[g].some((s) => s.active)) || names[0];
  }
  const scenes = groups[state.sceneGroup];
  setView(`
    <button class="back-link" data-back="rooms">${icon("chevron", "ic back")} Home</button>
    <div class="filter-chips" role="tablist" aria-label="Room">${names.map((g) => `
      <button role="tab" class="fchip ${g === state.sceneGroup ? "on" : ""}" aria-selected="${g === state.sceneGroup}" data-scene-group="${esc(g)}">${esc(g)}${groups[g].some((s) => s.active) ? ' <span class="live-dot" aria-label="a scene is on"></span>' : ""}</button>`).join("")}
    </div>
    <div class="scene-grid">${scenes.map((s) => `
      <div class="stile ${s.active ? "active" : ""}" style="--h:${sceneHue(s.name)}">
        <button class="stile-main" data-scene="${esc(s.id)}">
          <span class="swatch" aria-hidden="true"></span>
          <span class="stile-name">${esc(s.name)}</span>
          ${s.active ? `<span class="stile-state">On</span>` : ""}
        </button>
        ${s.dynamic ? `<button class="stile-dyn" data-scene="${esc(s.id)}" data-dynamic="1" aria-label="${esc(s.name)}, dynamic: colors slowly shift" title="Dynamic: colors slowly shift">${icon("sparkle")}</button>` : ""}
      </div>`).join("")}</div>`);
}

view.addEventListener("click", (e) => {
  const chip = e.target.closest("[data-scene-group]");
  if (!chip) return;
  state.sceneGroup = chip.dataset.sceneGroup;
  renderScenes();
});

view.addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-scene]");
  if (!btn) return;
  try {
    await api("POST", `/api/scenes/${encodeURIComponent(btn.dataset.scene)}/activate`, { dynamic: !!btn.dataset.dynamic });
    const sc = state.scenes.find((x) => x.id === btn.dataset.scene);
    toast(`${sc?.name || "Scene"} on`);
    state.scenes = await api("GET", "/api/scenes");
    if (state.tab === "scenes") renderScenes();
    else if (onTiles()) { await loadDevices(); renderRooms(); }
  } catch (err) { toast(err.message); }
});

// ---------- schedules ----------
function fmtTime(hhmm) {
  const [h, m] = hhmm.split(":").map(Number);
  return new Date(2000, 0, 1, h, m).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}
function fmtTrigger(t) {
  if (!t) return "";
  if (t.type === "time") return fmtTime(t.time);
  const label = t.type === "sunset" ? "Sunset" : "Sunrise";
  if (!t.offset_min) return label;
  return `${Math.abs(t.offset_min)} min ${t.offset_min < 0 ? "before" : "after"} ${label.toLowerCase()}`;
}
function fmtDays(days) {
  if (days.length === 7) return "Every day";
  if (days.join() === "mon,tue,wed,thu,fri") return "Weekdays";
  if (days.join() === "sat,sun") return "Weekends";
  return days.map((d) => DAY_LABEL[d]).join(" ");
}
function fmtAction(a) {
  if (!a) return "";
  if (a.on && a.volume && !a.brightness) return `Play at volume ${a.volume}`;
  return a.on ? (a.brightness ? `On at ${a.brightness}%` : "Turn on") : "Turn off";
}

function renderSchedules() {
  const rows = state.schedules.map((s) => {
    const what = s.action ? `${fmtAction(s.action)} · ${fmtTrigger(s.trigger)} · ${fmtDays(s.days)}`
      : [s.summary, fmtTrigger(s.trigger), s.days.length ? fmtDays(s.days) : ""].filter(Boolean).join(" · ");
    return `
      <div class="row">
        <div class="main">
          <span class="name">${esc(s.device_names.join(", ") || s.name)}</span>
          <span class="sub">${esc(what)}</span>
          <span class="sub"><span class="badge">${esc(s.runs_on)}</span><span class="badge ${s.origin === "app" ? "app" : ""}">${s.origin === "app" ? `Made in ${esc(BRAND[s.brand] || s.brand)} app` : "Made here"}</span></span>
        </div>
        ${s.can_delete ? `<button class="pill danger" data-del-sched="${esc(s.id)}" aria-label="Delete">Delete</button>` : ""}
        ${s.can_toggle ? `<label class="switch" aria-label="Schedule on or off"><input type="checkbox" data-toggle-sched="${esc(s.id)}" ${s.enabled ? "checked" : ""}><span></span></label>` : ""}
      </div>`;
  }).join("");
  view.innerHTML = `
    <div class="section-title"><span>All schedules</span>
      <span class="actions"><button class="pill primary" id="new-sched">New schedule</button></span></div>
    ${rows ? `<div class="card">${rows}</div>` : `<p class="empty">No schedules yet.</p>`}
    <p class="note">Schedules here run in the hub, so the Mac must be awake. For schedules that run without the Mac, or at sunrise and sunset, use automations in Home Assistant.</p>
    ${errorsHtml()}`;
  $("#new-sched").addEventListener("click", openNewSchedule);
}

view.addEventListener("change", async (e) => {
  const id = e.target.dataset.toggleSched;
  if (!id) return;
  try { await api("PATCH", `/api/schedules/${encodeURIComponent(id)}`, { enabled: e.target.checked }); }
  catch (err) { e.target.checked = !e.target.checked; toast(err.message); }
});
view.addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-del-sched]");
  if (!btn) return;
  if (!(await ask("Delete this schedule? It is removed from the device too.", { ok: "Delete", danger: true }))) return;
  try {
    await api("DELETE", `/api/schedules/${encodeURIComponent(btn.dataset.delSched)}`);
    toast("Deleted"); render(true);
  } catch (err) { toast(err.message); }
});

function openNewSchedule() {
  // Every on/off device can be scheduled; the hub runs the schedule.
  const devices = state.devices.filter((d) => d.online && d.kind !== "lock"
    && (d.capabilities.includes("schedule") || d.capabilities.includes("onoff")));
  openSheet("New schedule", `
    <label class="field"><span>Name</span><input type="text" id="s-name" value="Schedule" maxlength="32"></label>
    <div class="field"><span>Devices</span><div class="chips">${devices.map((d) => `
      <label class="chip"><input type="checkbox" name="s-dev" value="${esc(d.id)}"><span>${esc(d.name)}</span></label>`).join("")}</div></div>
    <div class="field"><span>Action</span><div class="inline">
      <select id="s-on"><option value="1">Turn on</option><option value="0">Turn off</option></select>
      <input type="number" id="s-bri" min="1" max="100" placeholder="Brightness or volume % (optional)"></div></div>
    <div class="field"><span>When</span><div class="inline">
      <select id="s-type"><option value="time">At a time</option></select>
      <input type="time" id="s-time" value="07:00">
      <input type="number" id="s-offset" value="0" min="-180" max="180" title="Minutes after (negative for before)" hidden></div></div>
    <div class="field"><span>Days</span><div class="chips">${DAYS.map((d) => `
      <label class="chip"><input type="checkbox" name="s-day" value="${d}" checked><span>${DAY_LABEL[d]}</span></label>`).join("")}</div></div>
    <p class="note">Runs in the hub at the set time, so the Mac must be awake. Locks can't be scheduled. For sunrise and sunset, use a Home Assistant automation.</p>
    <button class="pill primary" id="s-save">Save schedule</button>`);

  const type = $("#s-type", sheet);
  type.addEventListener("change", () => {
    $("#s-time", sheet).hidden = type.value !== "time";
    $("#s-offset", sheet).hidden = type.value === "time";
  });
  $("#s-save", sheet).addEventListener("click", async (e) => {
    const checked = (name) => [...sheet.querySelectorAll(`input[name=${name}]:checked`)].map((i) => i.value);
    const on = $("#s-on", sheet).value === "1";
    const bri = Number($("#s-bri", sheet).value) || null;
    const picked = checked("s-dev").map((id) => state.devices.find((d) => d.id === id)).filter(Boolean);
    const body = {
      name: $("#s-name", sheet).value.trim() || "Schedule",
      device_ids: checked("s-dev"),
      action: { on, brightness: on && picked.some((d) => d.kind !== "speaker") ? bri : null,
                volume: on && picked.some((d) => d.kind === "speaker") ? bri : null },
      trigger: type.value === "time"
        ? { type: "time", time: $("#s-time", sheet).value }
        : { type: type.value, offset_min: Number($("#s-offset", sheet).value) || 0 },
      days: checked("s-day"),
      enabled: true,
    };
    if (!body.device_ids.length) return toast("Pick at least one device");
    if (!body.days.length) return toast("Pick at least one day");
    e.target.disabled = true;
    try {
      const r = await api("POST", "/api/schedules", body);
      toast(`Saved on ${r.created.length} device(s)`);
      sheet.close();
    } catch (err) { toast(err.message); e.target.disabled = false; }
  });
}

// ---------- settings ----------
function renderSettings() {
  const count = (brand) => state.status?.[brand]?.devices ?? 0;
  const govee = state.status?.govee || {};
  const dyson = state.status?.dyson || {};
  const pentair = state.status?.pentair || {};
  const smt = state.status?.smt || {};
  const water = state.status?.water || {};
  const atmos = state.status?.atmos || {};
  const leviton = state.status?.leviton || {};
  const rainbird = state.status?.rainbird || {};
  const ring = state.status?.ring || {};
  const nest = state.status?.nest || {};
  const lennox = state.status?.lennox || {};
  const accountCard = (name, st, form, about, connectedText, key = name.toLowerCase(), extra = "") => `
    <div class="section-title"><span>${esc(name)}</span></div>
    <div class="card">${st.available === false ? `
      <div class="row"><div class="main"><span class="name">Not available</span>
        <span class="sub wrap">${name === "Ecovacs" ? "Needs Python 3.13 on the hub Mac." : "Its library isn't installed."} See the README.</span></div></div>`
      : st.connected ? `
      <div class="row"><div class="main"><span class="name">Connected</span><span class="sub wrap">${connectedText}</span></div>
        ${extra}<button class="pill danger" id="${key}-off">Disconnect</button></div>` : `
      <div class="row"><div class="main"><span class="name">Not connected</span><span class="sub wrap">${about}</span></div></div>${form}`}
    </div>`;
  const thinq = state.status?.thinq || {};
  const fmtDate = (s) => s ? new Date(s * 1000).toLocaleDateString() : "never";
  const keys = state.passkeys.map((p) => `
      <div class="row"><div class="main">
        <span class="name">${esc(p.label)}</span>
        <span class="sub">Added ${esc(fmtDate(p.created))} · last used ${esc(fmtDate(p.last_used))}</span></div>
        <button class="pill danger" data-del-passkey="${esc(p.id)}">Remove</button></div>`).join("");
  const account = state.me?.email ? `
    <div class="section-title"><span>Account</span></div>
    <div class="card">
      <div class="row"><div class="main"><span class="name">${esc(state.me.email)}</span>
        <span class="sub">Signed in with ${state.me.method === "passkey" ? "Face ID" : "Google"}</span></div>
        <button class="pill" id="sign-out">Sign out</button></div>
      ${keys}
      <div class="row"><div class="main"><span class="name">Face ID on this device</span>
        <span class="sub">${hint.get() ? "Turned on" : "Sign in with one tap next time"}</span></div>
        ${hint.get() ? "" : `<button class="pill primary" id="add-passkey">Turn on</button>`}</div>
    </div>` : "";
  view.innerHTML = account + haSettingsCard() + `
    <div class="section-title"><span>Govee account</span></div>
    <div class="card">${govee.account ? `
      <div class="row"><div class="main"><span class="name">Connected</span>
        <span class="sub">${count("govee")} Govee device(s), ${govee.lan ?? 0} controlled over the local network</span></div>
        <button class="pill danger" id="govee-off">Disconnect</button></div>` : `
      <div class="row"><div class="main"><span class="name">Not connected</span>
        <span class="sub wrap">Adds Govee devices without LAN Control, plugs, and the names from the Govee app. In the Govee Home app: <b>Profile → Settings (gear) → Apply for API Key</b>. The key arrives by email.</span></div></div>
      <div class="row key-row"><input type="password" id="govee-key" placeholder="Govee API key" autocomplete="off" spellcheck="false">
        <button class="pill primary" id="govee-on">Connect</button></div>`}
    </div>

    <div class="section-title"><span>LG ThinQ appliances</span></div>
    <div class="card">${thinq.connected ? `
      <div class="row"><div class="main"><span class="name">Connected (${esc(thinq.country)})</span>
        <span class="sub wrap">${count("thinq")} appliance(s). Washers and dryers start only after Remote Start is pressed on the machine.</span></div>
        <button class="pill danger" id="thinq-off">Disconnect</button></div>` : `
      <div class="row"><div class="main"><span class="name">Not connected</span>
        <span class="sub wrap">Sign in at <b>connect-pat.lgthinq.com</b> (choose the same sign-in you use in the ThinQ app, such as Continue with Google, if it's offered), choose <b>Add new token</b>, tick every permission, and paste the token here. If the page only takes an LG email and password, see the README.</span></div></div>
      <div class="row key-row"><input type="password" id="thinq-token" placeholder="Personal access token" autocomplete="off" spellcheck="false">
        <input type="text" id="thinq-country" value="US" maxlength="2" aria-label="Country code" class="country">
        <button class="pill primary" id="thinq-on">Connect</button></div>`}
    </div>

    ${accountCard("Dyson", dyson, dyson.waiting_for_code ? `
      <div class="row key-row"><input type="text" inputmode="numeric" id="dyson-code" placeholder="Code from Dyson's email" autocomplete="one-time-code">
        <input type="password" id="dyson-pw" placeholder="MyDyson password" autocomplete="off">
        <button class="pill primary" id="dyson-verify">Connect</button></div>` : `
      ${dysonStickerForm()}
      <div class="row"><span class="sub wrap">Or, if your Dyson account has a password: enter its email and Dyson emails you a code.</span></div>
      <div class="row key-row"><input type="email" id="dyson-email" placeholder="MyDyson email" autocomplete="off">
        <input type="text" id="dyson-country" class="country" value="US" maxlength="2" aria-label="Country code">
        <button class="pill" id="dyson-send">Email me a code</button></div>`,
      "Purifiers and fans, controlled directly on your Wi‑Fi. If you sign in to Dyson with Google or Apple you have no password: use the sticker on the device (its Wi‑Fi name and password). Nothing from your Dyson account is needed or stored.",
      `${dyson.online ?? 0} of ${count("dyson")} on the network`, "dyson",
      `<button class="pill" id="dyson-add">Add device</button>`)}
    ${accountCard("Ring", ring, ring.waiting_for_code ? `
      <div class="row key-row"><input type="text" inputmode="numeric" id="ring-code" placeholder="Code Ring sent you" autocomplete="one-time-code">
        <button class="pill primary" id="ring-verify">Connect</button></div>` : `
      <div class="row key-row"><input type="email" id="ring-email" placeholder="Ring email" autocomplete="off">
        <input type="password" id="ring-pw" placeholder="Password" autocomplete="off">
        <button class="pill primary" id="ring-on">Continue</button></div>`,
      "Doorbells and cameras: latest ring and motion, event history, snapshots, motion detection, lights and siren. Ring then texts or emails a code. The hub keeps Ring's token, not your password.",
      `${count("ring")} doorbell(s) and camera(s)${ring.error ? ` · ${esc(ring.error)}` : ""}`)}
    ${accountCard("Lennox iComfort", lennox, `
      <div class="row key-row"><input type="email" id="lennox-email" placeholder="iComfort email" autocomplete="off">
        <input type="password" id="lennox-pw" placeholder="Password" autocomplete="off">
        <input type="text" id="lennox-ip" placeholder="Thermostat IP (optional, local)" inputmode="decimal" autocomplete="off" spellcheck="false">
        <button class="pill primary" id="lennox-on">Connect</button></div>`,
      "iComfort S30, E30, M30 and S40 thermostats: temperature, humidity, heating or cooling now, mode, set temperatures and fan. Sign in with the iComfort app's email and password (kept on this Mac, since Lennox asks for it at every reconnect), or give the thermostat's IP address to connect on your Wi‑Fi without the account.",
      `${count("lennox")} zone(s) · ${lennox.local ? "local connection" : "iComfort account"}${lennox.error ? ` · ${esc(lennox.error)}` : lennox.online === false ? " · connecting…" : ""}`, "lennox")}
    <div class="section-title"><span>Nest thermostat</span></div>
    <div class="card">${nest.connected ? `
      <div class="row"><div class="main"><span class="name">Connected</span>
        <span class="sub wrap">${count("nest")} thermostat(s)${nest.error ? ` · ${esc(nest.error)}` : ""}${nest.subscription ? ` · live events ${nest.events_error ? `stopped: ${esc(nest.events_error)}` : nest.last_event_at ? `on, last ${esc(new Date(nest.last_event_at).toLocaleTimeString())}` : nest.events_running ? "on, waiting for the first one" : "off"}` : " · live events off"}</span></div>
        <button class="pill" id="nest-link">Link again</button><button class="pill danger" id="nest-off">Disconnect</button></div>` : `
      <div class="row"><div class="main"><span class="name">Not connected</span>
        <span class="sub wrap">Uses Google's Device Access (a one-time US$5 fee to Google). Follow README → <b>Nest thermostat</b> to get the three values below, then link your Google account and tick the thermostat.</span></div></div>
      ${nest.configured ? `<div class="row"><span class="sub wrap">Project ${esc(nest.project_id || "")} is saved.</span><button class="pill primary" id="nest-link">Link Google account</button></div>` : ""}
      <div class="row key-row"><input type="text" id="nest-project" placeholder="Device Access project ID" autocomplete="off" spellcheck="false">
        <input type="text" id="nest-client" placeholder="OAuth client ID" autocomplete="off" spellcheck="false">
        <input type="password" id="nest-secret" placeholder="OAuth client secret" autocomplete="off">
        <input type="text" id="nest-sub" placeholder="Pub/Sub subscription (optional, for live events)" autocomplete="off" spellcheck="false">
        <button class="pill ${nest.configured ? "" : "primary"}" id="nest-save">Save and link</button></div>
      <p class="note">Redirect URI to add on the OAuth client: <b>${esc(location.origin)}/</b></p>`}
    </div>
    ${accountCard("Pentair", pentair, `
      <div class="row key-row"><input type="email" id="pentair-email" placeholder="Pentair Home email" autocomplete="off">
        <input type="password" id="pentair-pw" placeholder="Password" autocomplete="off">
        <button class="pill primary" id="pentair-on">Connect</button></div>`,
      "Pool equipment from the Pentair Home app: readings, and turning IntelliFlo pumps on and off.",
      `${count("pentair")} device(s). Pumps turn on and off; schedules for them run in the hub.`, "pentair",
      `<button class="pill" id="pentair-raw">Pump data</button>`)}
    ${accountCard("Rain Bird", rainbird, `
      <div class="row key-row"><input type="text" inputmode="decimal" id="rainbird-host" placeholder="Controller IP, e.g. 192.168.1.40" autocomplete="off">
        <input type="password" id="rainbird-pw" placeholder="Controller password" autocomplete="off">
        <button class="pill" id="rainbird-test">Test connection</button>
        <button class="pill primary" id="rainbird-on">Connect</button></div>`,
      "Sprinklers with the Rain Bird LNK Wi‑Fi module, controlled directly on your Wi‑Fi. Use the controller password from the Rain Bird app (not your account password). Find the IP in the Rain Bird app's controller settings or your router's device list.",
      `${rainbird.paused ? "Paused: " + esc(rainbird.watch_error || "") : `${esc(rainbird.host || "")} · ${rainbird.zones ?? 0} zone(s)`}`, "rainbird",
      `<button class="pill" id="rainbird-test">Test</button>`)}
    ${chatSettingsCard()}
    ${localAiCard()}
    ${cameraCard()}
    <div class="section-title"><span>Photo analysis (optional)</span></div>
    <div class="card">${state.status?.claude?.connected ? `
      <div class="row"><div class="main"><span class="name">Claude is on</span>
        <span class="sub wrap">Zone photos are also sent to Claude (Anthropic) to look for signs of too much or too little water. Each photo costs a few cents of API use.</span></div>
        <button class="pill danger" id="claude-off">Turn off</button></div>${photoModelRow()}` : `
      <div class="row"><div class="main"><span class="name">Greenness only</span>
        <span class="sub wrap">The hub measures how green each zone photo is, on the Mac. To also have Claude assess photos, paste an Anthropic API key from <b>console.anthropic.com → API keys</b>. Photos are then sent to Anthropic.</span></div></div>
      <div class="row key-row"><input type="password" id="claude-key" placeholder="sk-ant-…" autocomplete="off" spellcheck="false">
        <button class="pill primary" id="claude-on">Turn on</button></div>`}
    </div>
    ${accountCard("Smart Meter Texas", smt, `
      <div class="row key-row"><input type="text" id="smt-user" placeholder="Smart Meter Texas username" autocomplete="off">
        <input type="password" id="smt-pw" placeholder="Password" autocomplete="off">
        <button class="pill primary" id="smt-on">Connect</button></div>`,
      "TXU electricity usage, from the state's smart meter portal that TXU reads. Make a free account at <b>smartmetertexas.com</b> (it's separate from your TXU login). The hub reads the meter hourly and yesterday's usage daily.",
      `${count("smt")} meter(s)`, "smt")}
    ${accountCard("McKinney water", water, `
      <div class="row key-row"><input type="email" id="water-user" placeholder="My Water Advisor email" autocomplete="off">
        <input type="password" id="water-pw" placeholder="Password" autocomplete="off">
        <button class="pill primary" id="water-on">Connect</button></div>`,
      "Daily water use from <b>My Water Advisor 2</b>, the City of McKinney's meter portal. Read only.",
      `${count("water")} meter(s)`, "water")}
    ${accountCard("Atmos Energy gas", atmos, `
      <div class="row key-row"><input type="email" id="atmos-user" placeholder="Atmos Energy email or username" autocomplete="off">
        <input type="password" id="atmos-pw" placeholder="Password" autocomplete="off">
        <input type="text" id="atmos-acct" placeholder="Account number (only if your login has several)" inputmode="numeric" autocomplete="off">
        <button class="pill primary" id="atmos-on">Connect</button></div>`,
      "Daily gas use from the <b>Atmos Energy Account Center</b>, for the Gas insights. The hub signs in like the website and only reads. Daily figures need a wireless meter.",
      `${atmos.days ?? 0} day(s) of gas${atmos.error ? ` · ${esc(atmos.error)}` : ""}`, "atmos")}

    ${accountCard("Leviton switches", leviton, `
      <div class="row key-row"><input type="email" id="leviton-email" placeholder="My Leviton email" autocomplete="off">
        <input type="password" id="leviton-pw" placeholder="Password" autocomplete="off">
        <input type="text" id="leviton-code" placeholder="Verification code (if Leviton sent one)" inputmode="numeric" autocomplete="one-time-code" maxlength="12">
        <button class="pill primary" id="leviton-on">Connect</button></div>`,
      "Each Decora Smart switch and dimmer's energy use (kWh), the figures the My Leviton app shows under Energy Trends. Home Assistant keeps controlling the switches; the hub only reads energy.",
      `${leviton.switches ?? 0} switch(es)${leviton.error ? ` · ${esc(leviton.error)}` : ""}`, "leviton")}

    ${govee.account ? "" : `<div class="section-title"><span>Found automatically</span></div>
    <div class="card"><div class="row"><div class="main"><span class="name">Govee</span><span class="sub wrap">${count("govee")} light(s). Without the account, a light only shows up after you turn on <b>LAN Control</b> for it in the Govee app.</span></div></div></div>`}

    <div class="section-title"><span>Backup to your S3 bucket</span></div>
    <div class="card" id="backup-card"><div class="row"><span class="sub">Loading…</span></div></div>

    <div class="section-title"><span>Replica hubs</span></div>
    <div class="card" id="sync-card"><div class="row"><span class="sub">Loading…</span></div></div>

    <div class="section-title"><span>Stored on this Mac</span></div>
    <div class="card" id="storage-card"><div class="row"><span class="sub">Loading…</span></div></div>

    <div class="section-title"><span>Rooms</span></div>
    <div class="card">${state.rooms.map((r) => `
      <div class="row">
        <div class="main"><span class="name">${esc(r.name)}</span>
          <span class="sub">${state.devices.filter((d) => d.room_id === r.id).length} device(s)</span></div>
        <button class="pill" data-rename-room="${r.id}">Rename</button>
        <button class="pill danger" data-del-room="${r.id}">Delete</button>
      </div>`).join("") || `<div class="row"><span class="sub">No rooms yet.</span></div>`}
    </div>
    <div class="field inline"><input type="text" id="new-room" placeholder="New room name" maxlength="40">
      <button class="pill primary" id="add-room" style="flex:none">Add room</button></div>
    <button class="pill" data-rooms-suggest>${icon("sparkle", "ic")} Sort devices into rooms</button>
    <button class="pill" data-rooms-out>Send rooms to Home Assistant and Hue</button>
    <p class="note">Setting a room here also sets the device's area in Home Assistant. The Hue app's rooms change only when you send them.</p>`;

  panelizeSettings();
  loadStorage();
  loadBackup();
  loadSync();
  $("#sign-out")?.addEventListener("click", signOut);
  $("#add-passkey")?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    if (await registerPasskey()) render(true); else e.target.disabled = false;
  });
  const accountButton = (btnId, run, done) => $(btnId)?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    e.target.classList.add("busy");
    try {
      const r = await run();
      toast(done(r));
      // The typed values have been used: clear them, or Settings won't redraw (it waits while a password box holds
      // unsaved text) and the next step, such as the box for Ring's or Dyson's code, never appears.
      e.target.closest(".card")?.querySelectorAll("input").forEach((i) => { i.value = i.defaultValue; });
      document.activeElement?.blur?.();
      render(true);
    }
    catch (err) { toast(err.message); e.target.disabled = false; e.target.classList.remove("busy"); }
  });
  accountButton("#govee-on", () => api("POST", "/api/govee/account", { api_key: val("#govee-key") }),
    (r) => `Govee connected: ${r.devices} device(s)`);
  accountButton("#thinq-on", () => api("POST", "/api/thinq/account", { token: $("#thinq-token").value.trim(), country: $("#thinq-country").value.trim().toUpperCase() || "US" }),
    (r) => `LG ThinQ connected: ${r.devices} appliance(s)`);
  const val = (sel) => $(sel)?.value.trim();
  bindDysonSticker(view, () => render(true));
  $("#dyson-add")?.addEventListener("click", () => {
    openSheet("Add a Dyson", `<p class="note">Find the sticker on the device or in its manual. The Wi‑Fi name starts with DYSON-. Your Dyson account isn't needed.</p>${dysonStickerForm()}`);
    bindDysonSticker(sheet, () => { sheet.close(); });
  });
  accountButton("#dyson-send", () => api("POST", "/api/dyson/code", { email: val("#dyson-email"), country: (val("#dyson-country") || "US").toUpperCase() }),
    () => "Check your email for Dyson's code");
  accountButton("#dyson-verify", () => api("POST", "/api/dyson/account", { code: val("#dyson-code"), password: $("#dyson-pw").value }),
    (r) => `Dyson connected: ${r.devices} device(s)`);
  accountButton("#pentair-on", () => api("POST", "/api/pentair/account", { email: val("#pentair-email"), password: $("#pentair-pw").value }),
    (r) => `Pentair connected: ${r.devices} device(s)`);
  accountButton("#smt-on", () => api("POST", "/api/smt/account", { username: val("#smt-user"), password: $("#smt-pw").value }),
    (r) => `Smart Meter Texas connected: ${r.devices} meter(s)`);
  accountButton("#atmos-on", () => api("POST", "/api/atmos/account", { username: val("#atmos-user"), password: $("#atmos-pw").value, account: val("#atmos-acct") || null }),
    (r) => `Atmos Energy connected: ${r.days} day(s) this billing period. Fetching about two years of history…`);
  accountButton("#leviton-on", () => api("POST", "/api/leviton/account", { email: val("#leviton-email"), password: $("#leviton-pw").value, code: val("#leviton-code") || null }),
    (r) => `Leviton connected: ${r.switches} switch(es). Fetching about two months of energy…`);
  accountButton("#water-on", () => api("POST", "/api/water/account", { username: val("#water-user"), password: $("#water-pw").value }),
    (r) => `My Water Advisor connected: ${r.devices} meter(s)`);
  $("#pentair-raw")?.addEventListener("click", async () => {
    try {
      const pumps = await api("GET", "/api/pentair/fields");
      openSheet("Pentair data", pumps.map((p) => `
        <div class="field"><span>${esc(p.name || p.deviceType)} (${esc(p.deviceType)})</span><div class="card">${Object.entries(p.fields).map(([k, f]) => `
          <div class="row"><span class="main"><span class="name small">${esc(k)} · ${esc(f?.name ?? "")}</span></span>
          <span class="sub-value">${esc(f?.value ?? f)} ${esc(f?.unit ?? "")}</span></div>`).join("")}</div></div>`).join("")
        + `<p class="note">Secret fields (security key, Wi‑Fi details) are left out. Sharing this helps work out how the Pentair app stores the pump's own schedules.</p>`);
    } catch (err) { toast(err.message); }
  });
  $("#rainbird-test")?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    const label = e.target.textContent;
    e.target.textContent = "Testing…";
    try {
      const r = await api("POST", "/api/rainbird/test", { host: val("#rainbird-host") || null, password: $("#rainbird-pw") ? $("#rainbird-pw").value : null });
      openSheet("Rain Bird connection test", r.steps.map((st) => `
        <div class="row rec"><span class="status ${st.ok ? "status-good" : "status-warning"}" aria-hidden="true">${st.ok ? "✓" : "!"}</span>
          <div class="main"><span class="name">${esc(st.title)}</span><span class="sub wrap">${esc(st.detail)}</span></div></div>`).join(""));
    } catch (err) { toast(err.message); }
    e.target.disabled = false;
    e.target.textContent = label;
  });
  accountButton("#rainbird-on", () => api("POST", "/api/rainbird/account", { host: val("#rainbird-host"), password: $("#rainbird-pw").value }),
    (r) => `Rain Bird connected: ${r.zones} zone(s)`);
  accountButton("#gemini-on", () => api("PUT", "/api/settings/chat", { gemini_key: val("#gemini-key") }),
    () => "Gemini added");
  accountButton("#gemini-off", () => api("DELETE", "/api/settings/gemini"), () => "Gemini key removed");
  accountButton("#openai-on", () => api("PUT", "/api/settings/chat", { openai_key: val("#openai-key") }),
    (r) => `OpenAI added: ${r.available.filter((m) => m.id.startsWith("openai:")).length} chat models`);
  accountButton("#openai-off", () => api("DELETE", "/api/settings/openai"), () => "OpenAI key removed");
  for (const [sel, field] of [["#model-quick", "quick"], ["#model-thorough", "thorough"], ["#photo-model", "photo_model"]]) {
    $(sel)?.addEventListener("change", async (e) => {
      try { await api("PUT", "/api/settings/chat", { [field]: e.target.value }); toast("Model saved"); }
      catch (err) { toast(err.message); }
    });
  }
  accountButton("#claude-on", () => api("PUT", "/api/settings/claude", { api_key: val("#claude-key") }), () => "Claude photo analysis is on");
  accountButton("#claude-off", () => api("DELETE", "/api/settings/claude"), () => "Claude photo analysis is off");
  accountButton("#ring-on", async () => {
    const r = await api("POST", "/api/ring/account", { email: val("#ring-email"), password: $("#ring-pw").value });
    return r;
  }, (r) => r.needs_code ? "Enter the code Ring sent you" : `Ring connected: ${r.devices} device(s)`);
  bindHaSettings(accountButton);
  accountButton("#lennox-on", () => api("POST", "/api/lennox/account", { email: val("#lennox-email"), password: $("#lennox-pw").value, ip: val("#lennox-ip") || null }),
    (r) => `Lennox connected: ${r.devices} zone(s)`);
  accountButton("#ring-verify", () => api("POST", "/api/ring/account", { code: val("#ring-code") }),
    (r) => `Ring connected: ${r.devices} device(s)`);
  $("#nest-save")?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try {
      const r = await api("PUT", "/api/nest/config", { project_id: val("#nest-project"), client_id: val("#nest-client"), client_secret: $("#nest-secret").value.trim(), subscription: val("#nest-sub") || null });
      location.href = r.url;
    } catch (err) { toast(err.message); e.target.disabled = false; }
  });
  $("#nest-link")?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try { location.href = (await api("POST", "/api/nest/link")).url; }
    catch (err) { toast(err.message); e.target.disabled = false; }
  });
  for (const b of ["dyson", "pentair", "smt", "water", "atmos", "leviton", "rainbird", "ring", "nest", "lennox"]) accountButton(`#${b}-off`, () => api("DELETE", `/api/${b}/account`), () => `${BRAND[b]} disconnected`);
  accountButton("#govee-off", () => api("DELETE", "/api/govee/account"), () => "Govee account disconnected");
  accountButton("#thinq-off", () => api("DELETE", "/api/thinq/account"), () => "LG ThinQ disconnected");
  $("#add-room").addEventListener("click", async () => {
    const name = $("#new-room").value.trim();
    if (!name) return;
    try { await api("POST", "/api/rooms", { name }); render(true); } catch (err) { toast(err.message); }
  });
}

// Settings as a short grouped list: each card opens on its own page. The cards are drawn as before (so their buttons
// keep working); this sorts them into pages by their section title and shows one page at a time.
let settingsPanel = null;
const SETTINGS_GROUPS = [
  ["Account", ["Account"]],
  ["Home", ["Home Assistant", "Rooms"]],
  ["Devices", ["Govee account", "Found automatically", "LG ThinQ appliances", "Dyson", "Ring", "Lennox iComfort", "Nest thermostat", "Pentair", "Rain Bird", "Camera"]],
  ["Utilities", ["Smart Meter Texas", "McKinney water", "Atmos Energy gas", "Leviton switches"]],
  ["Assistant and AI", ["Ask Home (chat)", "Local AI", "Photo analysis (optional)"]],
  ["Data", ["Backup to your S3 bucket", "Replica hubs", "Stored on this Mac"]],
];
const SETTINGS_LABEL = { "Govee account": "Govee", "Found automatically": "Govee (found on the network)", "LG ThinQ appliances": "LG ThinQ",
  "Nest thermostat": "Nest", "Photo analysis (optional)": "Photo analysis", "Backup to your S3 bucket": "Backup", "Ask Home (chat)": "Ask Home",
  "Stored on this Mac": "Stored on this Mac", "McKinney water": "McKinney water", "Atmos Energy gas": "Atmos Energy gas" };
const SETTINGS_ERR = { Ring: "ring", "Lennox iComfort": "lennox", "Nest thermostat": "nest", "Atmos Energy gas": "atmos", "Leviton switches": "leviton", "Rain Bird": "rainbird" };
const GROUP_HUE = { Account: 210, Home: 28, Devices: 265, Utilities: 145, "Assistant and AI": 320, Data: 190, Hub: 0 };

function panelStatus(title, panel) {
  const names = [...panel.querySelectorAll(".card .name")].map((n) => n.textContent.trim());
  const first = names[0] || "";
  const sub = panel.querySelector(".card .sub")?.textContent.trim() || "";
  const err = SETTINGS_ERR[title] && state.status?.[SETTINGS_ERR[title]]?.error;
  if (err) return { cls: "warn", text: "Problem", sub: err };
  if (/^Connected|is on$|^Turned on/.test(first)) return { cls: "ok", text: "On", sub: sub.split(". ")[0] };
  if (first === "Not connected" || first === "Not available") return { cls: "off", text: first === "Not available" ? "Unavailable" : "Off", sub: "" };
  if (title === "Rooms") return { cls: "", text: String(state.rooms.length), sub: `${state.devices.filter((d) => d.room_id != null).length} devices in rooms` };
  if (title === "Account") return { cls: "", text: "", sub: state.me?.email || "" };
  return { cls: "", text: "", sub: "" };
}

function panelizeSettings() {
  const panels = new Map();
  let cur = null;
  for (const el of [...view.children]) {
    if (el.classList.contains("section-title")) {
      const title = el.textContent.trim();
      cur = document.createElement("div");
      cur.className = "set-panel";
      cur.dataset.panel = title;
      el.before(cur);
      panels.set(title, cur);
    }
    if (cur) cur.appendChild(el);
  }
  const known = new Set(SETTINGS_GROUPS.flatMap(([, t]) => t));
  const groups = SETTINGS_GROUPS.map(([g, titles]) => [g, titles.filter((t) => panels.has(t))]);
  const other = [...panels.keys()].filter((t) => !known.has(t));
  if (other.length) groups.push(["Other", other]);
  const row = (g, t) => {
    const st = panelStatus(t, panels.get(t));
    const label = SETTINGS_LABEL[t] || t;
    return `<button class="row set-row" data-panel-open="${esc(t)}">
      <span class="set-ic" style="--h:${GROUP_HUE[g] ?? 220}" aria-hidden="true">${esc(label[0])}</span>
      <span class="main"><span class="name">${esc(label)}</span>${st.sub ? `<span class="sub">${esc(st.sub)}</span>` : ""}</span>
      ${st.text ? `<span class="st-badge ${st.cls}">${esc(st.text)}</span>` : ""}${icon("chevron", "ic chev")}</button>`;
  };
  const index = document.createElement("div");
  index.className = "set-index";
  index.innerHTML = `<div class="set-cols">` + groups.filter(([, t]) => t.length).map(([g, titles]) => `<div class="set-group">
    <div class="section-title"><span>${esc(g)}</span></div>
    <div class="card">${titles.map((t) => row(g, t)).join("")}</div></div>`).join("") + `
    <div class="set-group"><div class="section-title"><span>Hub</span></div>
    <div class="card">
      <button class="row set-row" data-go-admin><span class="set-ic" style="--h:0" aria-hidden="true">${icon("heart", "ic")}</span>
        <span class="main"><span class="name">Health and tools</span><span class="sub">Status, refresh, logs, restart</span></span>${icon("chevron", "ic chev")}</button>
      <button class="row set-row" data-update-open><span class="set-ic" style="--h:0" aria-hidden="true">${icon("upload", "ic")}</span>
        <span class="main"><span class="name">Update the hub</span><span class="sub" id="live-line">${esc(liveLine())}</span></span>${icon("chevron", "ic chev")}</button>
    </div</div></div>`;
  view.prepend(index);
  showSettingsPanel(panels.has(settingsPanel) ? settingsPanel : null);
}

function showSettingsPanel(title) {
  settingsPanel = title;
  view.querySelector(".set-index").hidden = !!title;
  view.querySelectorAll(".set-panel").forEach((p) => { p.hidden = p.dataset.panel !== title; });
  view.querySelector(".back-link")?.remove();
  if (title) view.insertAdjacentHTML("afterbegin", `<button class="back-link" data-back="settings">${icon("chevron", "ic back")} More</button>`);
  setTitle(title ? (SETTINGS_LABEL[title] || title) : TITLES.settings);
}

view.addEventListener("click", (e) => {
  const open = e.target.closest("[data-panel-open]");
  if (open) { showSettingsPanel(open.dataset.panelOpen); window.scrollTo(0, 0); return; }
  const back = e.target.closest("[data-back]");
  if (back) {
    if (state.tab === "settings") { showSettingsPanel(null); window.scrollTo(0, 0); }
    else switchTab(back.dataset.back);
    return;
  }
  if (e.target.closest("[data-go-admin]")) switchTab("admin");
});

view.addEventListener("click", async (e) => {
  const ren = e.target.closest("[data-rename-room]");
  const del = e.target.closest("[data-del-room]");
  const delKey = e.target.closest("[data-del-passkey]");
  try {
    if (delKey && (await ask("Remove this Face ID passkey? You can sign in with Google and add it again.", { ok: "Remove", danger: true }))) {
      await api("DELETE", `/api/auth/passkeys/${encodeURIComponent(delKey.dataset.delPasskey)}`);
      if (state.passkeys.length <= 1) hint.set(false);
      render(true);
    }
    if (ren) {
      const room = state.rooms.find((r) => r.id === Number(ren.dataset.renameRoom));
      const name = await askText("Room name", room?.name || "");
      if (name && name.trim()) { await api("PATCH", `/api/rooms/${ren.dataset.renameRoom}`, { name: name.trim() }); render(true); }
    }
    if (del && (await ask("Delete this room? Its devices move to “No room yet”.", { ok: "Delete", danger: true }))) {
      await api("DELETE", `/api/rooms/${del.dataset.delRoom}`); render(true);
    }
  } catch (err) { toast(err.message); }
});

// ---------- sign-in: Google + Face ID (passkeys) ----------
const b64ToBuf = (s) => {
  const b = s.replace(/-/g, "+").replace(/_/g, "/");
  return Uint8Array.from(atob(b + "=".repeat((4 - (b.length % 4)) % 4)), (c) => c.charCodeAt(0)).buffer;
};
const bufToB64 = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const canPasskey = () => !!window.PublicKeyCredential;

// Safari only allows Face ID straight from a tap, so challenges are fetched ahead of time.
let loginChallenge = null;
async function prefetchLoginChallenge() {
  try { loginChallenge = await api("POST", "/api/auth/passkey/login/options"); } catch { loginChallenge = null; }
}

async function passkeySignIn() {
  if (!loginChallenge) await prefetchLoginChallenge();
  const { challenge_id, options } = loginChallenge || {};
  loginChallenge = null;
  if (!options) return toast("Couldn't reach the hub");
  try {
    const cred = await navigator.credentials.get({
      publicKey: {
        ...options,
        challenge: b64ToBuf(options.challenge),
        allowCredentials: (options.allowCredentials || []).map((c) => ({ ...c, id: b64ToBuf(c.id) })),
      },
    });
    const r = cred.response;
    await api("POST", "/api/auth/passkey/login", {
      challenge_id,
      credential: {
        id: cred.id, rawId: bufToB64(cred.rawId), type: cred.type,
        authenticatorAttachment: cred.authenticatorAttachment,
        clientExtensionResults: cred.getClientExtensionResults(),
        response: {
          clientDataJSON: bufToB64(r.clientDataJSON), authenticatorData: bufToB64(r.authenticatorData),
          signature: bufToB64(r.signature), userHandle: r.userHandle ? bufToB64(r.userHandle) : null,
        },
      },
    });
    hint.set(true);
    await afterSignIn(false);
  } catch (err) {
    prefetchLoginChallenge();
    if (err.name !== "NotAllowedError") toast(err.message);
  }
}

let registerChallenge = null;
async function registerPasskey() {
  const prepared = registerChallenge || await api("POST", "/api/auth/passkey/register/options");
  registerChallenge = null;
  const { challenge_id, options } = prepared;
  try {
    const cred = await navigator.credentials.create({
      publicKey: {
        ...options,
        challenge: b64ToBuf(options.challenge),
        user: { ...options.user, id: b64ToBuf(options.user.id) },
        excludeCredentials: (options.excludeCredentials || []).map((c) => ({ ...c, id: b64ToBuf(c.id) })),
      },
    });
    const r = cred.response;
    const label = /iPhone|iPad/.test(navigator.userAgent) ? "iPhone" : /Mac/.test(navigator.userAgent) ? "Mac" : "This device";
    await api("POST", "/api/auth/passkey/register", {
      challenge_id, label,
      credential: {
        id: cred.id, rawId: bufToB64(cred.rawId), type: cred.type,
        authenticatorAttachment: cred.authenticatorAttachment,
        clientExtensionResults: cred.getClientExtensionResults(),
        response: {
          clientDataJSON: bufToB64(r.clientDataJSON), attestationObject: bufToB64(r.attestationObject),
          transports: r.getTransports ? r.getTransports() : [],
        },
      },
    });
    hint.set(true);
    toast("Face ID is on for this device");
    return true;
  } catch (err) {
    if (err.name === "InvalidStateError") { hint.set(true); toast("Face ID is already on for this device"); return true; }
    if (err.name !== "NotAllowedError") toast(err.message);
    return false;
  }
}

async function googleSignIn() {
  try { location.href = (await api("POST", "/api/auth/google/start")).url; }
  catch (err) { toast(err.message); }
}

// Google sends the user back to "/" with the result in the URL fragment.
async function finishGoogleRedirect() {
  const params = new URLSearchParams(location.hash.slice(1));
  if (!params.has("id_token") && !params.has("error")) return false;
  history.replaceState(null, "", location.pathname);
  if (params.has("error")) { toast("Google sign-in was cancelled"); return false; }
  try {
    await api("POST", "/api/auth/google", { id_token: params.get("id_token"), state: params.get("state") });
    await afterSignIn(true);
    return true;
  } catch (err) { showLogin(); toast(err.message); return false; }
}

// Nest: Google sends the user back to "/?code=…&state=nest.…" after they pick the thermostats to share.
const nestReturn = (() => {
  const q = new URLSearchParams(location.search);
  const st = q.get("state") || "";
  if (!st.startsWith("nest.")) return null;
  history.replaceState(null, "", location.pathname);
  return q.get("error") ? { error: q.get("error") } : { code: q.get("code"), state: st };
})();
async function finishNestLink() {
  if (!nestReturn) return;
  if (nestReturn.error) { toast("Nest linking was cancelled"); return; }
  try {
    const r = await api("POST", "/api/nest/code", { code: nestReturn.code, state: nestReturn.state });
    toast(`Nest connected: ${r.devices} thermostat(s)`);
    state.tab = "settings";
    render(true);
  } catch (err) { toast(err.message); }
}

// The iPhone app opens /?app_challenge=… in a sign-in sheet; after signing in here,
// a tap hands it a one-time code through its smarthome:// link.
const APP_KEY = "hub-app-challenge";
(() => {
  const c = new URLSearchParams(location.search).get("app_challenge");
  if (c) { try { sessionStorage.setItem(APP_KEY, c); } catch {} history.replaceState(null, "", "/"); }
})();
function offerAppConnect() {
  let challenge = null;
  try { challenge = sessionStorage.getItem(APP_KEY); } catch {}
  if (!challenge) return false;
  openSheet("Connect the iPhone app", `
    <p>Let the Smart Home app on this iPhone control your home? It will ask for Face ID each time it opens.</p>
    <button class="pill primary big" id="app-connect">Connect the iPhone app</button>`);
  $("#app-connect", sheet).addEventListener("click", async (e) => {
    e.target.disabled = true;
    try {
      const r = await api("POST", "/api/auth/app/code", { code_challenge: challenge });
      try { sessionStorage.removeItem(APP_KEY); } catch {}
      location.href = r.redirect;
    } catch (err) { toast(err.message); e.target.disabled = false; }
  });
  return true;
}

async function afterSignIn(offerPasskey) {
  state.me = await api("GET", "/api/auth/me");
  state.signedIn = state.me.signed_in;
  document.querySelector(".tabs").hidden = false;
  switchTab(state.tab);
  loadVersion();
  if (offerAppConnect()) return;
  if (offerPasskey && canPasskey() && !hint.get()) offerFaceId();
}

async function offerFaceId() {
  try {
    if (!(await PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable())) return;
    registerChallenge = await api("POST", "/api/auth/passkey/register/options");
  } catch { return; }
  openSheet("Use Face ID next time?", `
    <p>Sign in with one tap instead of Google. Your face or fingerprint never leaves this device.</p>
    <div class="inline"><button class="pill" data-close>Not now</button>
      <button class="pill primary" id="faceid-on">Turn on Face ID</button></div>`);
  $("#faceid-on", sheet).addEventListener("click", async () => {
    if (await registerPasskey()) sheet.close();
  });
}

async function signOut() {
  try { await api("POST", "/api/auth/logout"); } catch {}
  state.signedIn = false; state.me = null; drawVersion();
  showLogin();
}

function showLogin() {
  document.querySelector(".tabs").hidden = true;
  $("#title").textContent = "Home";
  setSync("");
  const faceId = canPasskey() && hint.get();
  shown = { tab: null, html: null };
  view.innerHTML = `
    <div class="login">
      <p class="note">Sign in to control your home.</p>
      ${faceId ? `<button class="pill primary big" id="login-passkey">Sign in with Face ID</button>` : ""}
      <button class="pill ${faceId ? "" : "primary"} big" id="login-google">Sign in with Google</button>
      ${canPasskey() && !faceId ? `<button class="pill big" id="login-passkey">Use a passkey</button>` : ""}
    </div>`;
  $("#login-google").addEventListener("click", googleSignIn);
  $("#login-passkey")?.addEventListener("click", passkeySignIn);
  if (canPasskey()) prefetchLoginChallenge();
}

// ---------- start ----------
async function boot() {
  if (await finishGoogleRedirect()) return;
  try {
    state.me = await api("GET", "/api/auth/me");
    state.signedIn = state.me.signed_in;
  } catch { state.signedIn = false; }
  if (state.signedIn) { await afterSignIn(false); await finishNestLink(); } else { showLogin(); }
}
boot();

// Keep Rooms (and Admin) in step with changes made in brand apps, wall switches or voice.
// Never overlaps a refresh in flight, never while a sheet is open or the app is in the background.
let backgroundBusy = false;
setInterval(async () => {
  if (backgroundBusy || document.hidden || sheet.open || !state.signedIn || !["rooms", "admin"].includes(state.tab)) return;
  if (typeof touching !== "undefined" && touching) return;  // never redraw under a finger
  backgroundBusy = true;
  try { await render(true); } finally { backgroundBusy = false; }
}, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden && state.signedIn) render(true); });

// Header refresh: go back to the devices themselves, skipping the hub's cache.
$("#refresh").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  if (btn.classList.contains("spin")) return;
  btn.classList.add("spin");
  try { await render(true, { fresh: true }); setSync("Refreshed " + new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })); }
  finally { btn.classList.remove("spin"); }
});


// ---------- sprinklers: smart programs and zone schedules ----------
const dysonStickerForm = () => `
  <div class="row key-row"><input type="text" id="dyson-ssid" placeholder="Wi‑Fi name, e.g. DYSON-AB1-US-ABC1234A-438" autocomplete="off" autocapitalize="characters" spellcheck="false">
    <input type="text" id="dyson-wifipw" placeholder="Wi‑Fi password from the sticker" autocomplete="off" spellcheck="false">
    <input type="text" id="dyson-name" placeholder="Name, e.g. Bedroom purifier" maxlength="32">
    <button class="pill primary" id="dyson-sticker">Add from sticker</button></div>`;
function bindDysonSticker(root, done) {
  $("#dyson-sticker", root)?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try {
      const r = await api("POST", "/api/dyson/sticker", { ssid: $("#dyson-ssid", root).value.trim(), wifi_password: $("#dyson-wifipw", root).value.trim(), name: $("#dyson-name", root).value.trim() });
      toast(`Added ${r.name}. It appears in Rooms once the hub finds it on your Wi‑Fi.`); done();
    } catch (err) { toast(err.message); e.target.disabled = false; }
  });
}

const dayChips = (name, chosen) => `<div class="chips">${DAYS.map((x) => `
  <label class="chip"><input type="checkbox" name="${name}" value="${x}" ${chosen.includes(x) ? "checked" : ""}><span>${DAY_LABEL[x]}</span></label>`).join("")}</div>`;
const checkedDays = (name) => [...sheet.querySelectorAll(`input[name=${name}]:checked`)].map((i) => i.value);

async function loadPrograms(device) {
  const box = $("#f-programs", sheet);
  try {
    const { programs, decisions } = await api("GET", "/api/irrigation/programs");
    if (!box.isConnected) return;
    const zoneName = (id) => device.zones.find((z) => z.id === String(id))?.label || `Zone ${id}`;
    box.innerHTML = `${programs.length ? `<div class="card">${programs.map((p) => `
      <div class="row prog"><div class="main"><span class="name">${esc(p.name)}</span>
        <span class="sub wrap" title="${esc(p.zones.filter((z) => z.minutes).map((z) => `${zoneName(z.zone)} ${z.minutes} min`).join(", "))}">${esc(p.starts.map(fmtTime).join(", "))} · ${esc(fmtDays(p.days))} · ${p.zones.filter((z) => z.minutes).length} zones, ${fmtDuration(p.zones.reduce((a, z) => a + z.minutes, 0))}${p.smart ? " · adjusts for weather" : ""}</span></div>
        <button class="pill" data-prog-run="${p.id}">Run now</button>
        <button class="pill" data-prog-edit="${p.id}">Edit</button>
        <label class="switch" aria-label="Program on or off"><input type="checkbox" data-prog-toggle="${p.id}" ${p.enabled ? "checked" : ""}><span></span></label>
      </div>`).join("")}</div>` : `<p class="note">None yet. A smart program skips watering after rain and shortens it in cool weather. If you use one, turn the controller's own programs off in the Rain Bird app so the lawn isn't watered twice.</p>`}
      <button class="pill primary" id="prog-new">New smart program</button>
      ${decisions.length ? `<p class="note">Recent: ${decisions.slice(0, 3).map((x) => `${esc(x.at.replace("T", " "))}: ${esc(x.reason)}`).join("<br>")}</p>` : ""}`;
    $("#prog-new", sheet).addEventListener("click", () => openProgramEditor(device, null));
    box.querySelectorAll("[data-prog-edit]").forEach((b) => b.addEventListener("click", () =>
      openProgramEditor(device, programs.find((p) => p.id === Number(b.dataset.progEdit)))));
    box.querySelectorAll("[data-prog-run]").forEach((b) => b.addEventListener("click", async () => {
      b.disabled = true;
      try { const r = await api("POST", `/api/irrigation/programs/${b.dataset.progRun}/run`, { smart: true }); toast(r.reason); }
      catch (err) { toast(err.message); }
      b.disabled = false;
    }));
    box.querySelectorAll("[data-prog-toggle]").forEach((t) => t.addEventListener("change", async () => {
      const p = programs.find((x) => x.id === Number(t.dataset.progToggle));
      try { await api("PUT", `/api/irrigation/programs/${p.id}`, { ...p, enabled: t.checked }); }
      catch (err) { toast(err.message); t.checked = !t.checked; }
    }));
  } catch (err) { box.innerHTML = `<p class="note">${esc(err.message)}</p>`; }
}

function openProgramEditor(device, program) {
  const p = program || { name: "Lawn", starts: ["05:00"], days: ["mon", "wed", "fri"], smart: true, enabled: true,
    zones: device.zones.map((z) => ({ zone: Number(z.id), minutes: 10 })) };
  const minutesFor = (id) => p.zones.find((z) => String(z.zone) === String(id))?.minutes ?? 0;
  openSheet(program ? `Edit ${program.name}` : "New smart program", `
    <label class="field"><span>Name</span><input type="text" id="pg-name" value="${esc(p.name)}" maxlength="32"></label>
    <div class="field"><span>Start times</span><div class="inline">
      <input type="time" id="pg-start1" value="${esc(p.starts[0] || "05:00")}">
      <input type="time" id="pg-start2" value="${esc(p.starts[1] || "")}" aria-label="Second start time (optional)"></div></div>
    <div class="field"><span>Days</span>${dayChips("pg-day", p.days)}</div>
    <div class="field"><span>Minutes per zone at peak summer (0 skips the zone)</span><div class="card">${device.zones.map((z) => `
      <div class="row"><span class="main"><span class="name small">${esc(z.label)}</span></span>
        <input type="number" class="zone-area" data-pg-zone="${esc(z.id)}" min="0" max="120" value="${minutesFor(z.id)}" aria-label="Minutes for ${esc(z.label)}"></div>`).join("")}</div></div>
    <label class="field inline"><span>Adjust for weather (skip after rain, shorten when cool)</span>
      <span class="switch"><input type="checkbox" id="pg-smart" ${p.smart ? "checked" : ""}><span></span></span></label>
    <div class="inline"><button class="pill primary" id="pg-save">Save</button>
      ${program ? `<button class="pill danger" id="pg-del">Delete</button>` : ""}</div>
    <p class="note">Runs one zone after another. Like other hub schedules, it needs the Mac awake.</p>`);
  $("#pg-save", sheet).addEventListener("click", async (e) => {
    const body = {
      name: $("#pg-name", sheet).value.trim() || "Smart program",
      starts: [$("#pg-start1", sheet).value, $("#pg-start2", sheet).value].filter(Boolean),
      days: checkedDays("pg-day"),
      zones: [...sheet.querySelectorAll("[data-pg-zone]")].map((i) => ({ zone: Number(i.dataset.pgZone), minutes: Number(i.value) || 0 })),
      smart: $("#pg-smart", sheet).checked, enabled: program ? program.enabled : true,
    };
    if (!body.days.length) return toast("Pick at least one day");
    e.target.disabled = true;
    try {
      await api(program ? "PUT" : "POST", program ? `/api/irrigation/programs/${program.id}` : "/api/irrigation/programs", body);
      toast("Program saved"); sheet.close();
    } catch (err) { toast(err.message); e.target.disabled = false; }
  });
  $("#pg-del", sheet)?.addEventListener("click", async (e) => {
    if (e.target.dataset.armed !== "1") { e.target.dataset.armed = "1"; e.target.textContent = "Tap again to delete"; return; }
    try { await api("DELETE", `/api/irrigation/programs/${program.id}`); toast("Program deleted"); sheet.close(); }
    catch (err) { toast(err.message); }
  });
}

function openZoneSchedule(device, zone) {
  const sc = zone.schedule || { minutes: 10, starts: ["05:00"], days: [] };
  openSheet(`${zone.label}: schedule`, `
    <p class="note">This is saved on the controller itself, so it runs even when the Mac is off.</p>
    <label class="field"><span>Minutes</span><input type="number" id="zs-min" min="0" max="199" value="${sc.minutes}"></label>
    <label class="field"><span>Start times (up to 6, comma-separated, 10-minute steps)</span>
      <input type="text" id="zs-starts" value="${esc(sc.starts.join(", "))}" placeholder="05:00, 18:30"></label>
    <div class="field"><span>Days</span>${dayChips("zs-day", sc.days)}</div>
    <button class="pill primary" id="zs-save">Save to controller</button>`);
  $("#zs-save", sheet).addEventListener("click", async (e) => {
    const starts = $("#zs-starts", sheet).value.split(",").map((x) => x.trim()).filter(Boolean);
    e.target.disabled = true;
    try {
      await api("PUT", `/api/rainbird/zones/${zone.id}/schedule`, { minutes: Number($("#zs-min", sheet).value) || 0, starts, days: checkedDays("zs-day") });
      toast("Saved and confirmed on the controller"); sheet.close();
    } catch (err) { toast(err.message); e.target.disabled = false; }
  });
}


async function loadStorage() {
  const box = $("#storage-card");
  if (!box) return;
  try {
    const s = await api("GET", "/api/storage");
    const kb = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);
    const plain = s.saved.filter((x) => x.kind === "password");
    box.innerHTML = `
      <div class="row"><div class="main"><span class="name small">Folder</span><span class="sub wrap">${esc(s.folder)} (only your Mac user can open it)</span></div></div>
      <div class="row"><div class="main"><span class="name small">Settings and logins</span>
        <span class="sub wrap">${esc(s.settings_file.name)}, ${kb(s.settings_file.bytes)}. Kept in memory and saved to disk on every change, with a backup copy.</span></div></div>
      <div class="row"><div class="main"><span class="name small">History and rooms</span>
        <span class="sub wrap">${esc(s.database.name)}, ${kb(s.database.bytes)}, crash-safe. ${s.data.filter((d) => d.rows).map((d) => `${esc(d.group)}: ${d.rows.toLocaleString()}`).join(" · ") || "Nothing yet."}</span></div></div>
      <div class="row"><div class="main"><span class="name small">Zone photos</span><span class="sub wrap">${s.photos.count} photo(s), ${kb(s.photos.bytes)}</span></div></div>
      <div class="row"><div class="main"><span class="name small">Saved settings (${s.saved.length})</span>
        <span class="sub wrap">${s.saved.map((x) => esc(x.label)).join(" · ") || "None yet."}</span></div></div>
      ${plain.length ? `<div class="row"><div class="main"><span class="name small">Plain-text passwords</span>
        <span class="sub wrap">${plain.map((x) => esc(x.label)).join("; ")}. These services only accept a password, so it is stored as is, readable by your Mac user. Use a separate account for the hub where you can, and keep the Mac's disk encrypted (FileVault) and backups private.</span></div></div>` : ""}`;
  } catch (err) { box.innerHTML = `<div class="row"><span class="sub">${esc(err.message)}</span></div>`; }
}


// What the user has typed into the backup form, kept in memory (never stored) so a redraw of
// Settings, e.g. on coming back from the AWS console, doesn't wipe it.
let backupDraft = {};
const BACKUP_FIELDS = ["bk-bucket", "bk-region", "bk-prefix", "bk-akid", "bk-secret", "bk-photos"];

async function loadBackup() {
  const box = $("#backup-card");
  if (!box) return;
  let b;
  try { b = await api("GET", "/api/backup"); } catch (err) { box.innerHTML = `<div class="row"><span class="sub">${esc(err.message)}</span></div>`; return; }
  if (!box.isConnected) return;   // Settings was redrawn while this loaded; the new card loads itself
  const when = (iso) => new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  const mb = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);
  if (b.configured) {
    const ok = b.last_ok, bad = b.last && !b.last.ok ? b.last : null;
    box.innerHTML = `
      <div class="row"><div class="main"><span class="name">s3://${esc(b.bucket)}/${esc(b.prefix || "")}</span>
        <span class="sub wrap">Encrypted on this Mac before upload, every night at ${esc(b.runs_at)}. ${ok ? `Last backup ${esc(when(ok.at))}, ${mb(ok.bytes)}.` : "No backup yet."}</span></div></div>
      ${bad ? `<div class="row"><div class="main"><span class="name small">Last attempt failed</span><span class="sub wrap">${esc(when(bad.at))}: ${esc(bad.note)}</span></div></div>` : ""}
      <div class="row"><div class="inline" style="width:100%">
        <button class="pill primary" id="backup-run">Back up now</button>
        <button class="pill" id="backup-key">Recovery key</button>
        <button class="pill danger" id="backup-off">Turn off</button></div></div>`;
    $("#backup-run").addEventListener("click", async (e) => {
      e.target.disabled = true; e.target.textContent = "Backing up…";
      try { const r = await api("POST", "/api/backup/run"); toast(`Backed up ${mb(r.bytes)}`); } catch (err) { toast(err.message); }
      loadBackup();
    });
    $("#backup-key").addEventListener("click", showRecoveryKey);
    $("#backup-off").addEventListener("click", async (e) => {
      if (e.target.dataset.armed !== "1") { e.target.dataset.armed = "1"; e.target.textContent = "Tap again to turn off"; return; }
      try { await api("DELETE", "/api/backup"); toast("Backups turned off. Existing backups in S3 are untouched."); loadBackup(); } catch (err) { toast(err.message); }
    });
  } else {
    box.innerHTML = `
      <div class="row"><div class="main"><span class="name">Not set up</span>
        <span class="sub wrap">Nightly encrypted backup of your settings, logins, history and photos. The backup is encrypted on this Mac with a key that never leaves it, so S3 only holds ciphertext. The AWS key needs only <b>s3:PutObject</b> on the folder below.</span></div></div>
      <div class="row key-row"><input type="text" id="bk-bucket" placeholder="Bucket name" autocapitalize="none" spellcheck="false">
        <input type="text" id="bk-region" value="us-east-1" aria-label="AWS region" style="flex:0 0 9em">
        <input type="text" id="bk-prefix" value="smarthome" aria-label="Folder in the bucket" style="flex:0 0 9em"></div>
      <div class="row key-row"><input type="text" id="bk-akid" placeholder="AWS access key ID (blank: use the Mac's AWS login)" autocomplete="off" spellcheck="false">
        <input type="password" id="bk-secret" placeholder="AWS secret access key" autocomplete="off" spellcheck="false"></div>
      <div class="row"><label class="inline"><span>Include zone photos</span><span class="switch"><input type="checkbox" id="bk-photos" checked><span></span></span></label>
        <button class="pill primary" id="bk-connect" style="flex:none">Connect and back up now</button></div>`;
    for (const id of BACKUP_FIELDS) {
      const el = $("#" + id);
      if (id in backupDraft) el[el.type === "checkbox" ? "checked" : "value"] = backupDraft[id];
      el.addEventListener("input", () => { backupDraft[id] = el.type === "checkbox" ? el.checked : el.value; });
    }
    $("#bk-connect").addEventListener("click", async (e) => {
      e.target.disabled = true; e.target.textContent = "Backing up…";
      try {
        const r = await api("PUT", "/api/backup", { bucket: $("#bk-bucket").value.trim(), region: $("#bk-region").value.trim(), prefix: $("#bk-prefix").value.trim(),
          access_key_id: $("#bk-akid").value.trim(), secret_access_key: $("#bk-secret").value.trim(), include_photos: $("#bk-photos").checked });
        backupDraft = {};
        toast(`First backup uploaded (${mb(r.bytes)})`);
        await loadBackup();
        showRecoveryKey();
      } catch (err) { toast(err.message); e.target.disabled = false; e.target.textContent = "Connect and back up now"; }
    });
  }
}

// ---------- replica hubs (hub/sync.py) ----------
let syncDraft = {};
const SYNC_FIELDS = ["sy-peer", "sy-key", "sy-name", "sy-addr"];

async function loadSync() {
  const box = $("#sync-card");
  if (!box) return;
  let s;
  try { s = await api("GET", "/api/sync"); } catch (err) { box.innerHTML = `<div class="row"><span class="sub">${esc(err.message)}</span></div>`; return; }
  if (!box.isConnected) return;
  const ago = (t) => { if (!t) return "never"; const m = Math.round((Date.now() / 1000 - t) / 60); return m < 1 ? "just now" : m < 60 ? `${m} min ago` : `${Math.round(m / 60)} h ago`; };
  if (s.enabled) {
    const lead = s.role === "leader";
    box.innerHTML = `
      <div class="row"><div class="main"><span class="name">${esc(s.name)} · ${lead ? "leader" : "replica"}</span>
        <span class="sub wrap">${esc(s.address || "")}<br>${lead ? "This hub runs the schedules, sprinkler programs, flow tests, backups and data collection." :
          `${esc(s.leader?.name || "Another hub")} runs the schedules and collection; this hub serves the app and takes over if it stops.`}</span></div></div>
      ${s.peers.map((p) => `<div class="row"><div class="main"><span class="name small">${esc(p.name || p.hub)}${p.leader ? " · leader" : ""}</span>
        <span class="sub wrap">${esc(p.address)} · ${p.error ? `<b>${esc(p.error)}</b>` : `in step, ${ago(p.last_ok)}`}</span></div></div>`).join("") ||
        `<div class="row"><span class="sub wrap">No other hub yet. On the other Mac: Settings → Replica hubs → Join, with this hub's address and sync key.</span></div>`}
      ${s.lease_error ? `<div class="row"><span class="sub wrap"><b>Leader lease:</b> ${esc(s.lease_error)}</span></div>` : ""}
      ${s.error ? `<div class="row"><span class="sub wrap"><b>Sync:</b> ${esc(s.error)}</span></div>` : ""}
      ${s.waiting ? `<div class="row"><span class="sub">${s.waiting} change(s) not yet taken by every hub</span></div>` : ""}
      <div class="row"><div class="inline" style="width:100%">
        <button class="pill primary" id="sync-now">Sync now</button>
        ${lead ? "" : `<button class="pill" id="sync-lead">Take the lead</button>`}
        <button class="pill" id="sync-key">Sync key</button>
        <button class="pill danger" id="sync-leave">Leave</button></div></div>`;
    $("#sync-now").addEventListener("click", async (e) => {
      e.target.disabled = true;
      try { const r = await api("POST", "/api/sync/now", undefined, { timeout: 120000 }); toast(r.error ? r.error : `In step: ${r.received} change(s) received`); } catch (err) { toast(err.message); }
      loadSync();
    });
    $("#sync-lead")?.addEventListener("click", async (e) => {
      e.target.disabled = true;
      try { await api("POST", "/api/sync/leader"); toast("This hub now runs the automations"); } catch (err) { toast(err.message); }
      loadSync();
    });
    $("#sync-key").addEventListener("click", showSyncKey);
    $("#sync-leave").addEventListener("click", async (e) => {
      if (e.target.dataset.armed !== "1") { e.target.dataset.armed = "1"; e.target.textContent = "Tap again to leave"; return; }
      try { await api("DELETE", "/api/sync"); toast("This hub left. Its data stays; the other hubs carry on."); loadSync(); } catch (err) { toast(err.message); }
    });
    return;
  }
  box.innerHTML = `
    <div class="row"><div class="main"><span class="name">Not set up</span>
      <span class="sub wrap">Run the hub on two Macs that keep each other in step: rooms, names, schedules, history, settings, logins and sign-ins.
      Either one answers the app; only one (the leader) runs the automations, and the other takes over if it stops.
      ${s.s3_ready ? "" : "<b>To start here, set up the S3 backup first:</b> the bucket decides which hub leads. A hub that joins gets the S3 settings from the other one."}</span></div></div>
    <div class="row key-row"><input type="text" id="sy-name" placeholder="Name for this hub (e.g. Office Mac)" maxlength="40">
      <input type="text" id="sy-addr" value="${esc(s.address || "")}" placeholder="This Mac's https://….ts.net address" autocapitalize="none" spellcheck="false"></div>
    <div class="row"><div class="main"><span class="name small">This hub has the data</span>
      <span class="sub wrap">Start here; the other Macs join it and copy everything from it.</span></div>
      <button class="pill primary" id="sy-start" style="flex:none" ${s.s3_ready ? "" : "disabled"}>Start</button></div>
    <div class="row key-row"><input type="text" id="sy-peer" placeholder="Other hub's address (https://….ts.net)" autocapitalize="none" spellcheck="false">
      <input type="password" id="sy-key" placeholder="Its sync key" autocomplete="off" spellcheck="false"></div>
    <div class="row"><div class="main"><span class="name small">Join another hub</span>
      <span class="sub wrap">Replaces this hub's rooms, schedules, history and settings with the other hub's. Its own sign-in address stays.</span></div>
      <button class="pill" id="sy-join" style="flex:none">Join</button></div>`;
  for (const id of SYNC_FIELDS) {
    const el = $("#" + id);
    if (id in syncDraft) el.value = syncDraft[id];
    el.addEventListener("input", () => { syncDraft[id] = el.value; });
  }
  const mine = () => ({ name: $("#sy-name").value.trim(), address: $("#sy-addr").value.trim() });
  $("#sy-start").addEventListener("click", async (e) => {
    e.target.disabled = true;
    const start = (force) => api("POST", "/api/sync/start", { ...mine(), force });
    try {
      try { await start(false); } catch (err) {
        if (!/start anyway/.test(err.message) || !(await ask(`${err.message}\n\nStart anyway?`))) throw err;
        await start(true);
      }
      syncDraft = {};
      await loadSync();
      showSyncKey();
    } catch (err) { toast(err.message); e.target.disabled = false; }
  });
  $("#sy-join").addEventListener("click", async (e) => {
    if (e.target.dataset.armed !== "1") { e.target.dataset.armed = "1"; e.target.textContent = "Tap again: replace this hub's data"; return; }
    e.target.disabled = true; e.target.textContent = "Joining…";
    try {
      const r = await api("POST", "/api/sync/join", { peer: $("#sy-peer").value.trim(), key: $("#sy-key").value.trim(), ...mine() }, { timeout: 600000 });
      syncDraft = {};
      toast(`Joined ${r.from}: ${r.rows} rows copied`);
      state.devices = [];
      loadSync();
    } catch (err) { toast(err.message); e.target.disabled = false; e.target.textContent = "Join"; e.target.dataset.armed = ""; }
  });
}

async function showSyncKey() {
  try {
    const { key } = await api("GET", "/api/sync/key");
    openSheet("Sync key", `
      <p>Enter this, with this hub's address, on the other Mac (Settings → Replica hubs → Join). Anyone with it and access to your tailnet can read the hub's data: keep it in your password manager.</p>
      <div class="card pad"><code style="word-break:break-all;user-select:all">${esc(key)}</code></div>
      <div class="inline"><button class="pill" id="sk-copy">Copy</button><button class="pill primary" data-close>Done</button></div>`);
    $("#sk-copy", sheet).addEventListener("click", async () => { try { await navigator.clipboard.writeText(key); toast("Copied"); } catch { toast("Select the key and copy it"); } });
  } catch (err) { toast(err.message); }
}

async function showRecoveryKey() {
  try {
    const { key } = await api("GET", "/api/backup/key");
    openSheet("Recovery key", `
      <p><b>Save this in your password manager now.</b> Without it a backup can't be opened, and if this Mac is lost the key goes with it.</p>
      <div class="card pad"><code id="rk" style="word-break:break-all;user-select:all">${esc(key)}</code></div>
      <div class="inline"><button class="pill" id="rk-copy">Copy</button><button class="pill primary" data-close>I've saved it</button></div>
      <p class="note">To restore on a new Mac: download the .enc file from S3, then run <code>python -m hub.backup restore FILE.enc --key KEY --to ~/.smarthome</code> (hub stopped).</p>`);
    $("#rk-copy", sheet).addEventListener("click", async () => { try { await navigator.clipboard.writeText(key); toast("Copied"); } catch { toast("Select the key and copy it"); } });
  } catch (err) { toast(err.message); }
}

// ---------- thermostats ----------
const MODE_LABEL = { HEAT: "Heat", COOL: "Cool", HEATCOOL: "Heat · Cool", OFF: "Off" };
function thermostatHtml(t) {
  const stepper = (id, label, value) => `
    <div class="row"><span class="main"><span class="name">${label}</span></span>
      <button class="pill" data-step="${id}" data-delta="-1" aria-label="${label} down">−</button>
      <b class="setpoint" id="f-${id}">${value ?? "–"}°</b>
      <button class="pill" data-step="${id}" data-delta="1" aria-label="${label} up">+</button></div>`;
  const heat = ["HEAT", "HEATCOOL"].includes(t.mode) && !t.eco;
  const cool = ["COOL", "HEATCOOL"].includes(t.mode) && !t.eco;
  return `<div class="field"><span>${t.current ?? "–"}° inside${t.humidity != null ? ` · ${t.humidity}% humidity` : ""} · ${t.hvac === "HEATING" ? "heating" : t.hvac === "COOLING" ? "cooling" : "idle"}</span>
    <label class="field"><span>Mode</span><select id="f-tmode">${(t.modes.length ? t.modes : ["HEAT", "COOL", "HEATCOOL", "OFF"]).map((m) =>
      `<option value="${m}" ${m === t.mode ? "selected" : ""}>${MODE_LABEL[m] || m}</option>`).join("")}</select></label>
    <div class="card">${heat ? stepper("heat", "Heat to", t.heat) : ""}${cool ? stepper("cool", "Cool to", t.cool) : ""}
      ${t.eco != null ? `<label class="row"><span class="main"><span class="name">Eco</span><span class="sub">${t.eco ? "Holding eco temperatures" : "Off"}</span></span>
        <span class="switch"><input type="checkbox" id="f-eco" ${t.eco ? "checked" : ""}><span></span></span></label>` : ""}
      ${t.fan != null ? `<div class="row"><span class="main"><span class="name">Fan</span><span class="sub">${t.fan === "ON" ? "Running on a timer" : "Auto"}</span></span>
        ${t.fan === "ON" ? `<button class="pill" data-fan="0">Stop</button>` : `<button class="pill" data-fan="15">15 min</button><button class="pill" data-fan="60">1 hour</button>`}</div>` : ""}
    </div>${t.eco ? `<p class="note">Eco is on, so the temperature can't be changed. Turn Eco off first.</p>` : ""}</div>`;
}
function bindThermostat(d, act) {
  const t = d.thermostat;
  const target = { heat: t.heat, cool: t.cool };
  const push = debounce(async () => {
    const body = {};
    if (["HEAT", "HEATCOOL"].includes(t.mode)) body.heat_f = target.heat;
    if (["COOL", "HEATCOOL"].includes(t.mode)) body.cool_f = target.cool;
    try { await api("POST", `/api/devices/${encodeURIComponent(d.id)}/state`, body); toast("Temperature set"); }
    catch (err) { toast(err.message); }
  }, 1200);   // one call after the taps stop: Google limits how often a thermostat can be changed
  sheet.querySelectorAll("[data-step]").forEach((btn) => btn.addEventListener("click", () => {
    const key = btn.dataset.step;
    if (target[key] == null) return;
    target[key] += Number(btn.dataset.delta);
    $(`#f-${key}`, sheet).textContent = `${target[key]}°`;
    push();
  }));
  $("#f-tmode", sheet)?.addEventListener("change", (e) => act({ thermostat_mode: e.target.value }, null, `Mode: ${MODE_LABEL[e.target.value]}`));
  $("#f-eco", sheet)?.addEventListener("change", (e) => act({ eco: e.target.checked }, null, e.target.checked ? "Eco on" : "Eco off"));
  sheet.querySelectorAll("[data-fan]").forEach((btn) => btn.addEventListener("click", () =>
    act({ fan_minutes: Number(btn.dataset.fan) }, btn, Number(btn.dataset.fan) ? `Fan on for ${btn.dataset.fan} min` : "Fan back to auto")));
}

// ---------- Ring ----------
async function loadRingEvents(d) {
  const box = $("#f-events", sheet);
  try {
    const r = await api("GET", `/api/ring/${encodeURIComponent(d.id)}/events`);
    if (!box.isConnected) return;
    box.innerHTML = r.events.map((e) => `
      <div class="row"><span class="main"><span class="name small">${esc(e.label)}</span>${e.kind === "ding" ? `<span class="sub">${e.answered ? "Answered" : "Not answered"}</span>` : ""}</span>
        <span class="sub-value">${esc(e.when)}</span></div>`).join("") || `<div class="row"><span class="sub">No events in Ring's history.</span></div>`;
  } catch (err) { box.innerHTML = `<div class="row"><span class="sub wrap">${esc(err.message)}</span></div>`; }
}

// ---------- settings: Ask Home (chat) ----------
const PHOTO_MODEL_LABELS = { "claude-haiku-5-5": "Claude Haiku 5.5 · cheapest", "claude-sonnet-5-5": "Claude Sonnet 5.5", "claude-opus-5-5": "Claude Opus 5.5 · most careful" };
function modelSelect(id, value, available) {
  return `<select id="${id}" class="model-select">${available.map((m) =>
    `<option value="${esc(m.id)}" ${m.id === value ? "selected" : ""}>${esc(m.label)}</option>`).join("")}</select>`;
}
function chatSettingsCard() {
  const c = state.status?.chat || {};
  const available = c.available || [];
  const usesGemini = Object.values(c.models || {}).some((m) => (m || "").startsWith("gemini:"));
  return `
    <div class="section-title"><span>Ask Home (chat)</span></div>
    <div class="card">
      ${available.length ? `
      <label class="row stack"><span class="main"><span class="name small">Everyday commands</span><span class="sub">“Turn off the kitchen”, “set 70°”</span></span>
        ${modelSelect("model-quick", c.models?.quick, available)}</label>
      <label class="row stack"><span class="main"><span class="name small">Reviews and questions</span><span class="sub">“Review my names”, “why is power high?”</span></span>
        ${modelSelect("model-thorough", c.models?.thorough, available)}</label>
      <div class="row"><span class="sub wrap">The chat picks by what you ask; you can also choose a model for one message in the chat.${usesGemini ? " On Gemini's free tier Google may use what's sent (your device names and rooms) to improve its products." : ""}</span></div>` : `
      <div class="row"><div class="main"><span class="name">Not set up</span>
        <span class="sub wrap">Get a free Gemini key at <b>aistudio.google.com → Get API key</b>, an OpenAI key at <b>platform.openai.com → API keys</b>, or add an Anthropic key under Photo analysis below.</span></div></div>`}
      ${c.gemini ? `<div class="row"><span class="sub">Gemini key saved.</span><button class="pill danger" id="gemini-off">Remove</button></div>` : `
      <div class="row key-row"><input type="password" id="gemini-key" placeholder="Gemini API key (AIza…), free" autocomplete="off" spellcheck="false">
        <button class="pill primary" id="gemini-on">Add Gemini</button></div>`}
      ${c.openai ? `<div class="row"><span class="sub">OpenAI key saved (${(c.available || []).filter((m) => m.id.startsWith("openai:")).length} chat models).</span><button class="pill danger" id="openai-off">Remove</button></div>` : `
      <div class="row key-row"><input type="password" id="openai-key" placeholder="OpenAI API key (sk-…), paid" autocomplete="off" spellcheck="false">
        <button class="pill" id="openai-on">Add OpenAI</button></div>`}
    </div>`;
}
function photoModelRow() {
  const m = state.status?.chat?.photo_model || "claude-opus-5-5";
  return `<label class="row stack"><span class="main"><span class="name small">Model for photos</span></span>
    <select id="photo-model" class="model-select">${Object.entries(PHOTO_MODEL_LABELS).map(([id, label]) =>
      `<option value="${id}" ${id === m ? "selected" : ""}>${label}</option>`).join("")}</select></label>`;
}


// ---------- sort devices without a room into rooms: one plan to check, edit and apply ----------
async function openRoomSuggest() {
  let r;
  try { r = await api("POST", "/api/rooms/suggest"); } catch (err) { toast(err.message); return; }
  const plan = r.plan;
  const unsure = r.unsure || [];
  const dev = (id) => state.devices.find((d) => d.id === id);
  openSheet("Sort into rooms", `
    ${plan ? `<div class="row-btns"><button class="pill primary" id="rooms-apply">Approve all ${plan.changes.length}</button></div>
    <p class="note">Proposed from each device's name. To adjust first, type another room or untick a device. Rooms marked new are created.</p>
    <datalist id="room-names">${[...new Set([...(r.rooms || []), ...plan.changes.map((c) => c.room)])].map((n) => `<option value="${esc(n)}">`).join("")}</datalist>
    <div class="card room-plan">${plan.changes.map((c, i) => `
      <label class="row room-move"><input type="checkbox" data-i="${i}" checked>
        <span class="main"><span class="name">${esc(dev(c.device_id)?.name || c.device_id)}</span><span class="sub">${esc(c.reason)}</span></span>
        <span class="room-pick"><input type="text" list="room-names" data-room="${i}" value="${esc(c.room)}" maxlength="40" aria-label="Room">
          ${c.new_room ? `<span class="st-badge ok" data-new="${i}">new</span>` : ""}</span></label>`).join("")}</div>`
    : `<p class="note">${unsure.length ? "No name points to a room." : "Every device has a room."}</p>`}
    ${unsure.length ? `<div class="section-title"><span>Couldn't tell</span></div>
      <p class="note">Pick a room and it's saved straight away.</p>
      <div class="card">${unsure.map((u) => `<label class="row"><span class="main"><span class="name">${esc(u.name)}</span></span>
        <select data-place="${esc(u.device_id)}" aria-label="Room for ${esc(u.name)}"><option value="">Choose a room</option>${state.rooms.map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("")}</select></label>`).join("")}</div>` : ""}`);
  sheet.querySelectorAll("[data-place]").forEach((sel) => sel.addEventListener("change", async () => {
    const room_id = sel.value ? Number(sel.value) : null;
    try { await api("PATCH", `/api/devices/${encodeURIComponent(sel.dataset.place)}`, { room_id }).then((r) => sentToast(r.sent)); const d = dev(sel.dataset.place); if (d) d.room_id = room_id; }
    catch (err) { toast(err.message); }
  }));
  if (!plan) return;
  const known = new Set((r.rooms || []).map((n) => n.toLowerCase()));
  sheet.querySelectorAll("[data-room]").forEach((inp) => inp.addEventListener("input", () => {
    const i = inp.dataset.room, isNew = inp.value.trim() && !known.has(inp.value.trim().toLowerCase());
    let b = sheet.querySelector(`[data-new="${i}"]`);
    if (isNew && !b) inp.insertAdjacentHTML("afterend", `<span class="st-badge ok" data-new="${i}">new</span>`);
    if (!isNew && b) b.remove();
  }));
  const btn = $("#rooms-apply", sheet);
  const count = () => { const n = sheet.querySelectorAll("[data-i]:checked").length; btn.textContent = n === plan.changes.length ? `Approve all ${n}` : `Approve ${n}`; btn.disabled = !n; };
  sheet.querySelectorAll("[data-i]").forEach((c) => c.addEventListener("change", count));
  btn.addEventListener("click", async () => {
    const only = [...sheet.querySelectorAll("[data-i]:checked")].map((c) => Number(c.dataset.i));
    const rooms = {};
    sheet.querySelectorAll("[data-room]").forEach((inp) => { const v = inp.value.trim(); if (v && v !== plan.changes[inp.dataset.room].room) rooms[inp.dataset.room] = v; });
    btn.disabled = true; btn.textContent = "Moving…";
    try {
      const res = await api("POST", `/api/chat/plans/${encodeURIComponent(plan.id)}/apply`, { only, rooms });
      const failed = res.results.filter((x) => !x.ok).length;
      const had = new Set(state.rooms.map((x) => x.id)), moved = only.filter((_, k) => res.results[k]?.ok).map((i) => plan.changes[i].device_id);
      state.rooms = await api("GET", "/api/rooms");
      const idOf = Object.fromEntries(state.rooms.map((x) => [x.name.toLowerCase(), x.id]));
      only.forEach((i, k) => {
        if (!res.results[k]?.ok) return;
        const d = dev(plan.changes[i].device_id);
        if (d) d.room_id = idOf[(rooms[i] || plan.changes[i].room).toLowerCase()] ?? d.room_id;
      });
      sheet.close();
      const missed = res.sent?.failed.length ? `. Home Assistant didn't take ${res.sent.failed.length}` : res.sent?.sent["Home Assistant"] ? ", here and in Home Assistant" : "";
      toastUndo((failed ? `${moved.length} placed, ${failed} failed` : `${moved.length} placed in rooms`) + missed, async () => {
        try {
          if (res.sent?.undo) await api("POST", `/api/rooms/out/${res.sent.undo}/undo`);
          for (const id of moved) await api("PATCH", `/api/devices/${encodeURIComponent(id)}`, { room_id: null });
          await loadDevices();
          for (const x of state.rooms) if (!had.has(x.id) && !state.devices.some((d) => d.room_id === x.id)) await api("DELETE", `/api/rooms/${x.id}`);
          await loadDevices(); render(false);
          toast("Put back as they were");
        } catch (err) { toast(err.message); }
      });
    } catch (err) { toast(err.message); count(); }
  });
}
document.addEventListener("click", (e) => { if (e.target.closest("[data-rooms-suggest]")) openRoomSuggest(); });

// ---------- the hub's rooms in other apps ----------
function sentToast(s) {
  if (s?.failed.length) toast(`Saved here. ${s.failed[0].app} didn't take it: ${s.failed[0].error}`);
  else toast(s?.sent["Home Assistant"] ? "Saved, also in Home Assistant" : "Saved");
}

async function openRoomsOut() {
  openSheet("Rooms in your other apps", `<p class="note">Comparing with Home Assistant and Hue…</p>`);
  const body = $(".sheet-body", sheet);
  let r;
  try { r = await api("GET", "/api/rooms/out", undefined, { timeout: 30000 }); } catch (err) { body.innerHTML = `<p class="note">${esc(err.message)}</p>`; return; }
  const part = (app, note) => {
    const list = r.moves.map((m, i) => [m, i]).filter(([m]) => m.app === app);
    const err = r.errors[app];
    if (!list.length) return `<div class="section-title"><span>${app}</span></div><p class="note">${err ? esc(err) : "Already matches your rooms here."}</p>`;
    return `<div class="section-title"><span>${app}</span></div>${note ? `<p class="note">${note}</p>` : ""}
      <div class="card">${list.map(([m, i]) => `<label class="row room-move"><input type="checkbox" data-out="${i}" checked>
        <span class="main"><span class="name">${esc(m.name)}</span><span class="sub wrap">${esc(m.from || "No room")} → <b>${esc(m.to)}</b>${m.new ? ` <span class="st-badge ok">new</span>` : ""}</span></span></label>`).join("")}</div>`;
  };
  const brands = r.own_app_only.map((b) => BRAND[b] || b);
  body.innerHTML = `${r.moves.length ? `<div class="row-btns"><button class="pill primary" id="out-go"></button><button class="pill" id="out-keep">Keep them different</button></div>` : ""}
    ${part("Home Assistant", "")}
    ${part("Hue", "This changes the rooms in the Hue app. A light that moves leaves its old room's scenes, and a wall dimmer set to a room controls the lights now in it.")}
    ${brands.length ? `<div class="section-title"><span>Only in their own apps</span></div><p class="note">${esc(brands.join(", "))}: the hub can't change the rooms in these apps. Devices that come from Home Assistant still get their area there.</p>` : ""}`;
  if (!r.moves.length) return;
  const btn = $("#out-go", body), picked = () => [...body.querySelectorAll("[data-out]:checked")].map((c) => r.moves[c.dataset.out]);
  const count = () => { const n = picked().length; btn.textContent = n === r.moves.length ? `Approve all ${n}` : `Approve ${n}`; btn.disabled = !n; };
  count();
  body.addEventListener("change", count);
  $("#out-keep", body).onclick = async () => { try { await api("POST", "/api/rooms/out/keep"); await loadGlance(); sheet.close(); toast("Kept as they are"); } catch (err) { toast(err.message); } };
  btn.onclick = async () => {
    const list = picked(), ids = (app) => list.filter((m) => m.app === app).map((m) => m.device_id);
    btn.disabled = true; btn.textContent = "Sending…";
    try {
      const res = await api("POST", "/api/rooms/out", { ha: ids("Home Assistant"), hue: ids("Hue") }, { timeout: 120000 });
      const done = Object.entries(res.sent).map(([app, n]) => `${n} in ${app}`).join(", ");
      if (res.failed.length) await openRoomsOut(); else sheet.close();
      if (res.failed.length) $(".sheet-body", sheet).insertAdjacentHTML("afterbegin", `<div class="card"><div class="row rec"><span class="status status-serious" aria-hidden="true">!</span><div class="main"><span class="name">${done ? `Changed ${esc(done)}, but not everything` : "Nothing was changed"}</span>
        <span class="sub wrap">${res.failed.slice(0, 5).map((f) => esc(`${f.app}, ${f.name}: ${f.error}`)).join("<br>")}</span></div></div></div>`);
      if (done) toastUndo(`Changed ${done}`, async () => {
        try { for (const u of res.undo) await api("POST", `/api/rooms/out/${u}/undo`, undefined, { timeout: 120000 }); toast("Put back as they were"); } catch (err) { toast(err.message); }
      });
      loadGlance().then(() => { if (state.tab === "rooms" && !sheet.open) renderRooms(); }).catch(() => {});
    } catch (err) { toast(err.message); count(); }
  };
}
document.addEventListener("click", (e) => { if (e.target.closest("[data-rooms-out]")) openRoomsOut(); });
