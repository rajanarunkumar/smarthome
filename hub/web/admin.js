"use strict";
// Admin tab: hub health, brands, caches, background jobs, requests, logs, and manual refreshes.

let adminData = null;
let adminResult = null;          // { ok, text } from the last manual action
let adminLogBrand = "";
const adminBusy = new Map();     // action key -> start time (ms)
let touching = false;            // don't redraw under a finger
// Sections start folded so the page fits on a screen; the ones you open stay open (per device).
const adminOpen = new Set((() => { try { return JSON.parse(localStorage.getItem("adminOpen") || "[]"); } catch { return []; } })());

document.addEventListener("pointerdown", () => { touching = true; }, { passive: true });
["pointerup", "pointercancel"].forEach((t) => document.addEventListener(t, () => { setTimeout(() => { touching = false; }, 150); }, { passive: true }));

const fmtMs = (v) => v == null ? "–" : v >= 10000 ? `${(v / 1000).toFixed(0)} s` : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`;
const fmtBytes = (b) => b == null ? "–" : b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : b >= 1e6 ? `${(b / 1e6).toFixed(1)} MB` : b >= 1e3 ? `${(b / 1e3).toFixed(0)} KB` : `${b} B`;
function fmtDur(s) {
  if (s == null) return "–";
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d ? `${d} d ${h} h` : h ? (m ? `${h} h ${m} min` : `${h} h`) : m ? `${m} min` : `${Math.round(s)} s`;
}
function ago(t) {
  if (!t) return "never";
  const at = typeof t === "string" ? Date.parse(t) / 1000 : t;
  const s = Date.now() / 1000 - at;
  if (s < 0) return `in ${fmtDur(-s)}`;
  return s < 5 ? "just now" : `${fmtDur(s)} ago`;
}
const lvl = (v, warn, bad) => v == null ? "off" : v >= bad ? "bad" : v >= warn ? "warn" : "ok";
const dot = (cls, label = "") => `<span class="dot ${cls}" ${label ? `role="img" aria-label="${esc(label)}"` : 'aria-hidden="true"'}></span>`;

function spark(series, key) {
  const pts = series.map((p) => p[key]).filter((v) => v != null);
  if (pts.length < 2) return "";
  const max = Math.max(...pts) || 1, n = pts.length;
  const xy = pts.map((v, i) => `${((i / (n - 1)) * 100).toFixed(2)},${(30 - (v / max) * 28).toFixed(2)}`);
  return `<svg class="adm-spark" viewBox="0 0 100 30" preserveAspectRatio="none" aria-hidden="true">
    <path class="area" d="M0,30 L${xy.join(" L")} L100,30 Z"/><path d="M${xy.join(" L")}"/></svg>`;
}

function busyButton(key, label, attrs, cls = "pill") {
  const start = adminBusy.get(key);
  if (start) return `<button class="${cls}" disabled>${label}… <span class="elapsed" data-since="${start}">${Math.round((Date.now() - start) / 1000)} s</span></button>`;
  return `<button class="${cls}" ${attrs}>${label}</button>`;
}

// A folded section: the header line keeps a one-line summary so a closed section still says how it's doing.
function fold(key, title, sub, body) {
  return `<details class="adm-fold" data-fold="${key}" ${adminOpen.has(key) ? "open" : ""}>
    <summary class="adm-section"><h2>${title}</h2>${sub ? `<span class="adm-sub">${sub}</span>` : ""}</summary>${body}</details>`;
}
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

function mcpClientsHtml(m) {
  if (!m?.clients.length) {
    return `<div class="card"><div class="adm-row"><span class="adm-sub">No MCP client has used the hub since it started.
      Claude Code and Claude Desktop appear here once they connect (on this Mac or over the tailnet at /mcp).</span></div></div>`;
  }
  return `<div class="card">${m.clients.map((c) => `<div class="adm-row">
      ${dot(c.connected ? "ok" : "off", c.connected ? "connected" : "not connected")}
      <div class="main"><div class="name">${esc(c.client || c.user_agent || "Unknown client")}${c.version ? ` <span class="adm-sub">${esc(c.version)}</span>` : ""}</div>
        <div class="adm-sub">${[
          c.transport === "stdio" ? `this Mac · stdio · pid ${c.pid}` : `${esc(c.device || c.ip || "unknown device")} · HTTP /mcp`,
          c.user ? esc(c.user) : "",
          c.connected ? (c.transport === "stdio" ? "running" : `active ${ago(c.last_seen)}`) : `last seen ${ago(c.last_seen)}`,
          c.tool_calls ? `${plural(c.tool_calls, "tool call")}, last ${esc(c.last_tool)}` : "no tool calls yet",
        ].filter(Boolean).join(" · ")}</div></div></div>`).join("")}</div>`;
}

async function renderAdmin({ fetch = true, signal, live = () => true } = {}) {
  if (adminData) drawAdmin(); else setView(skeleton(6));
  if (!fetch) return;
  const data = await api("GET", "/api/admin/telemetry", undefined, { signal });
  adminData = data;
  if (live() && !touching) drawAdmin();
}

function brandHealth(b) {
  if (!b.active) return "off";
  const op = b.ops.devices || {};
  if (b.cache?.stale || (op.last_error_at && (!op.last_ok || op.last_error_at > op.last_ok))) return "bad";
  if ((op.p95_ms || 0) > 4000 || (b.cache && b.cache.age_s > 120)) return "warn";
  if (!b.cache) return "warn";  // connected but no answer yet
  return "ok";
}

function drawAdmin() {
  const d = adminData;
  if (!d) return;
  const p = d.process, h = d.host, L = d.loop, S = d.series || [];
  const dbSize = (h.files?.["hub.db"] || 0) + (h.files?.["hub.db-wal"] || 0);
  const devRoute = d.requests.routes.find((r) => r.route === "GET /api/devices");
  const activeBrands = d.brands.filter((b) => b.active && b.brand !== "hub");
  const badBrands = activeBrands.filter((b) => brandHealth(b) === "bad").length;
  const label = Object.fromEntries(d.brands.map((b) => [b.brand, b.label]));
  const logBrands = [...new Set(d.logs.map((l) => l.logger.split(".").pop().replace(/_adapter$/, "")))].sort();
  const logs = d.logs.filter((l) => !adminLogBrand || l.logger.includes(adminLogBrand));
  const mcp = d.mcp;
  const staleCaches = d.caches.filter((c) => c.entries.some((e) => e.stale)).length;
  const failedJobs = Object.values(d.jobs).filter((j) => j.ok === false).length;

  const problems = [
    ...activeBrands.filter((b) => brandHealth(b) === "bad").map((b) => `${esc(b.label)} isn't answering`),
    ...Object.entries(d.jobs).filter(([, j]) => j.ok === false).map(([n]) => `Background job “${esc(n)}” failed`),
    d.backup?.overdue ? `No good backup to S3 since ${d.backup.last_ok_at ? esc(new Date(d.backup.last_ok_at).toLocaleDateString()) : "it was set up"}` : "",
    (p.cpu_pct ?? 0) >= 90 ? `CPU at ${p.cpu_pct}%` : "",
    h.disk_free_gb != null && h.disk_free_gb < 10 ? `Only ${h.disk_free_gb} GB free on disk` : "",
  ].filter(Boolean);
  const tool = (attrs, ic, title, sub) => `<button class="row tool-row" ${attrs}>
      <span class="set-ic" aria-hidden="true">${icon(ic)}</span><span class="main"><span class="name">${title}</span>${sub ? `<span class="sub">${sub}</span>` : ""}</span>${icon("chevron", "ic chev")}</button>`;
  const busyTool = (key, label, attrs, sub) => {
    const t0 = adminBusy.get(key);
    return t0 ? `<div class="row tool-row busy"><span class="spinner" aria-hidden="true"></span><span class="main"><span class="name">${label}…</span>
        <span class="sub"><span class="elapsed" data-since="${t0}">${Math.round((Date.now() - t0) / 1000)} s</span></span></span></div>`
      : `<button class="row tool-row" ${attrs}><span class="set-ic" aria-hidden="true">${icon("refresh")}</span><span class="main"><span class="name">${label}</span><span class="sub">${sub}</span></span></button>`;
  };

  setView(`
    <button class="back-link" data-back="settings">${icon("chevron", "ic back")} More</button>
    <div class="health ${problems.length ? "bad" : "ok"}" role="status">
      <span class="health-dot" aria-hidden="true">${problems.length ? "!" : "✓"}</span>
      <div class="main"><span class="name">${problems.length ? plural(problems.length, "problem") : "Everything's running"}</span>
        <span class="sub wrap">${problems.length ? problems.join(" · ") : `Up ${fmtDur(p.uptime_s)} · ${activeBrands.length} brands answering · ${esc(p.commit || "")}`}</span></div>
    </div>
    ${adminResult ? `<div class="adm-result ${adminResult.ok ? "" : "bad"}" role="status">${adminResult.html}</div>` : ""}

    <div class="adm-grid">
      <div class="adm-card"><div class="adm-label">${dot(lvl(p.cpu_pct, 50, 90))} CPU</div><div class="adm-value">${p.cpu_pct ?? "–"}%</div>
        <div class="adm-sub">${d.in_use ? "app in use: screens kept current" : `idle${d.idle_for_s != null ? ` for ${fmtDur(d.idle_for_s)}` : ""}: background work minimal`} · load ${h.load_avg.join(" · ")}</div>${spark(S, "cpu_pct")}</div>
      <div class="adm-card"><div class="adm-label">${dot(lvl(p.rss_mb, 600, 1200))} Memory</div><div class="adm-value">${p.rss_mb ?? "–"} MB</div>
        <div class="adm-sub">peak ${p.peak_rss_mb} MB</div>${spark(S, "rss_mb")}</div>
      <div class="adm-card"><div class="adm-label">${dot(badBrands ? "bad" : "ok")} Brands</div><div class="adm-value">${activeBrands.length - badBrands}/${activeBrands.length}</div>
        <div class="adm-sub">${badBrands ? `${badBrands} with problems` : "all answering"}</div></div>
      <div class="adm-card"><div class="adm-label">${dot(lvl(h.disk_free_gb == null ? null : 100 - h.disk_free_gb, 90, 95))} Disk free</div><div class="adm-value">${h.disk_free_gb ?? "–"} GB</div>
        <div class="adm-sub">of ${h.disk_total_gb ?? "–"} GB</div></div>
    </div>

    <div class="section-title"><span>Tools</span></div>
    <div class="card">
      ${tool("data-update-open", "upload", "Update the hub", "Releases, branches, restart")}
      ${tool("data-ha-admin", "house", "Home Assistant", "Start, stop, restart")}
      ${tool("data-data-open", "database", "Data", "What's stored, export, backup check")}
      ${tool("data-log-open", "list", "Log", "The hub's log file")}
      ${tool("data-jobs-open", "sparkle", "AI jobs", "Local AI queue")}
      ${tool("data-profile", "cpu", "What's using CPU?", "Profile the hub for a few seconds")}
    </div>
    <div class="section-title"><span>Refresh</span></div>
    <div class="card">
      ${busyTool("raw", "Read every brand now", 'data-adm="raw"', "Skips the caches and collects history")}
      ${busyTool("backfill", "Fetch the last 4 weeks", 'data-adm="backfill"', "Water, electricity and weather history")}
      ${busyTool("cache-reload", "Reload caches", 'data-adm="cache" data-reload="1"', "Read everything again in the background")}
      ${busyTool("cache-clear", "Clear caches", 'data-adm="cache" data-reload="0"', "Start empty; the next screen waits for the devices")}
    </div>
    <div class="card danger-card"><button class="row tool-row danger" data-restart><span class="set-ic" aria-hidden="true">${icon("power")}</span>
      <span class="main"><span class="name">Restart the hub</span><span class="sub">Back in a few seconds</span></span></button></div>

    ${fold("system", "System details", `${p.threads} threads · ${d.requests.per_min} requests/min`, `<div class="adm-grid">
      <div class="adm-card"><div class="adm-label">${dot("ok")} Hub up</div><div class="adm-value">${fmtDur(p.uptime_s)}</div>
        <div class="adm-sub">${esc(p.commit || "")} · Python ${esc(p.python)} · pid ${p.pid}</div></div>
      <div class="adm-card"><div class="adm-label">${dot(lvl(L.lag_p95_ms, 50, 250))} Event loop lag</div><div class="adm-value">${fmtMs(L.lag_p95_ms)}</div>
        <div class="adm-sub">p95 over 5 min · max ${fmtMs(L.lag_max_ms)}</div>${spark(S, "lag_p95_ms")}</div>
      <div class="adm-card"><div class="adm-label">${dot("ok")} Requests</div><div class="adm-value">${d.requests.per_min}/min</div>
        <div class="adm-sub">${d.requests.slow.length} slow (over 1 s) recently</div>${spark(S, "req_per_min")}</div>
      <div class="adm-card"><div class="adm-label">${dot(lvl(devRoute?.p95_ms, 1000, 4500))} Device list</div><div class="adm-value">${fmtMs(devRoute?.p95_ms)}</div>
        <div class="adm-sub">p95 · ${devRoute?.count ?? 0} calls</div>${spark(S, "devices_p95_ms")}</div>
      <div class="adm-card"><div class="adm-label">${dot("ok")} Database</div><div class="adm-value">${fmtBytes(dbSize)}</div>
        <div class="adm-sub">log ${fmtBytes(h.files?.["logs/hub.log"])} · photos ${fmtBytes(h.files?.["photos/"])}</div></div>
      <div class="adm-card"><div class="adm-label">${dot("ok")} Process</div><div class="adm-value">${p.threads} thr</div>
        <div class="adm-sub">${p.asyncio_tasks ?? "–"} tasks · ${p.open_fds ?? "–"} files open</div></div>
    </div>`)}

    ${fold("mcp", "MCP clients", mcp?.clients.length ? `${mcp.connected} connected · ${mcp.clients.length} seen` : "none yet", mcpClientsHtml(mcp))}

    ${fold("brands", "Brands", badBrands ? `${badBrands} with problems` : `${activeBrands.length} answering`, `<div class="card">${d.brands.filter((b) => b.brand !== "hub").map((b) => {
      const op = b.ops.devices || {}, set = b.ops.set_state;
      const health = brandHealth(b);
      const err = b.cache?.stale ? b.cache.error : (op.last_error_at && (!op.last_ok || op.last_error_at > op.last_ok)) ? op.last_error : null;
      return `<div class="adm-row">
        ${dot(health, health)}
        <div class="main"><div class="name">${esc(b.label)}</div>
          <div class="adm-sub">${b.active ? [
            b.cache ? `${b.cache.devices} device${b.cache.devices === 1 ? "" : "s"}, read ${fmtDur(b.cache.age_s)} ago` : "not read yet",
            op.calls ? `last ${fmtMs(op.last_ms)}, p95 ${fmtMs(op.p95_ms)}` : "",
            op.errors ? `${op.errors} error${op.errors === 1 ? "" : "s"} of ${op.calls}` : "",
            set?.calls ? `${set.calls} change${set.calls === 1 ? "" : "s"}, p95 ${fmtMs(set.p95_ms)}` : "",
          ].filter(Boolean).join(" · ") : "not connected"}</div>
          ${err ? `<div class="adm-err">${esc(err)}</div>` : ""}</div>
        ${b.active ? busyButton(`brand:${b.brand}`, "Refresh", `data-adm="brand" data-brand="${esc(b.brand)}"`, "pill small") : ""}
      </div>`;
    }).join("")}</div>`)}

    ${fold("caches", "Caches", `${d.caches.length} in memory${staleCaches ? ` · ${staleCaches} stale` : ""}`, `<div class="card">${d.caches.map((c) => `<div class="adm-row">
        ${dot(c.load_failures && c.entries.some((e) => e.stale) ? "warn" : "ok")}
        <div class="main"><div class="name">${esc(c.name)}</div>
          <div class="adm-sub">${c.size} entr${c.size === 1 ? "y" : "ies"} · hit rate ${c.hit_rate == null ? "–" : Math.round(c.hit_rate * 100) + "%"}
            · ${c.loads} loads, ${c.load_failures} failed · p95 load ${fmtMs(c.load_ms_p95)} · oldest ${c.oldest_s == null ? "–" : fmtDur(c.oldest_s)}
            · refresh ${c.refresh_after_s} s / expire ${fmtDur(c.expire_after_s)}${c.timeouts ? ` · ${c.timeouts} timeouts` : ""}${c.stale_serves ? ` · ${c.stale_serves} stale serves` : ""}</div></div>
        ${busyButton(`cache:${c.name}:1`, "Reload", `data-adm="cache" data-cache="${esc(c.name)}" data-reload="1"`, "pill small")}
        ${busyButton(`cache:${c.name}:0`, "Clear", `data-adm="cache" data-cache="${esc(c.name)}" data-reload="0"`, "pill small")}
      </div>`).join("")}</div>`)}

    ${fold("jobs", "Background jobs", failedJobs ? `${failedJobs} failing` : `${Object.keys(d.jobs).length} ok`, `<div class="card">${Object.keys(d.jobs).length ? Object.entries(d.jobs).map(([name, j]) => `<div class="adm-row">
        ${dot(j.ok === false ? "bad" : "ok")}
        <div class="main"><div class="name">${esc(name)}</div>
          <div class="adm-sub">${[j.last_start ? `ran ${ago(j.last_start)}` : j.last_at ? `ran ${ago(j.last_at)}` : "",
            j.last_ms != null ? `took ${fmtMs(j.last_ms)}` : "", j.runs ? `${j.runs} runs${j.failures ? `, ${j.failures} failed` : ""}` : "",
            j.next_run ? `next ${ago(j.next_run)}` : ""].filter(Boolean).join(" · ")}</div>
          ${j.detail ? `<div class="${j.ok === false ? "adm-err" : "adm-sub"}">${esc(j.detail)}</div>` : ""}</div></div>`).join("")
      : `<div class="adm-row"><span class="adm-sub">No runs yet since the hub started.</span></div>`}</div>`)}

    ${fold("requests", "Requests", `${d.requests.routes.length} routes since start`, `<div class="adm-scroll"><table class="adm-table">
      <thead><tr><th>Route</th><th>Calls</th><th>p50</th><th>p95</th><th>Max</th><th>Errors</th></tr></thead>
      <tbody>${d.requests.routes.slice(0, 25).map((r) => `<tr><td>${esc(r.route)}</td><td>${r.count}</td><td>${fmtMs(r.p50_ms)}</td>
        <td>${fmtMs(r.p95_ms)}</td><td>${fmtMs(r.max_ms)}</td><td>${r.err5 ? `<b class="adm-err">${r.err5}</b>` : ""}${r.err5 && r.err4 ? " / " : ""}${r.err4 || (r.err5 ? "" : "0")}</td></tr>`).join("")}</tbody>
    </table></div>`)}
    ${d.requests.slow.length ? fold("slow", "Slow requests", `${d.requests.slow.length} over 1 s`, `<div class="card">${d.requests.slow.slice(0, 10).map((r) => `<div class="adm-row"><div class="main">
      <div class="adm-log">${esc(r.route)} → ${r.status}</div><div class="adm-sub">${ago(r.t)}</div></div><b>${fmtMs(r.ms)}</b></div>`).join("")}</div>`) : ""}

    ${fold("activity", "Recent activity", d.activity.length ? `${plural(d.activity.length, "manual refresh", "manual refreshes")}` : "none", `<div class="card">${d.activity.length ? d.activity.map((a) => `<div class="adm-row">${dot(a.ok ? "ok" : "bad")}
      <div class="main"><div class="name small">${esc(a.what)}</div><div class="adm-sub">${ago(a.t)} · ${fmtMs(a.ms)} · ${esc(a.result)}</div></div></div>`).join("")
      : `<div class="adm-row"><span class="adm-sub">Nothing yet.</span></div>`}</div>`)}

    ${fold("logs", "Warnings and errors", d.logs.length ? plural(d.logs.length, "entry", "entries") : "none", `
    <select id="adm-log-brand" aria-label="Filter by source" class="adm-sub adm-filter">
      <option value="">All sources</option>${logBrands.map((b) => `<option value="${esc(b)}" ${b === adminLogBrand ? "selected" : ""}>${esc(label[b] || b)}</option>`).join("")}
    </select>
    <div class="card">${logs.length ? logs.slice(0, 50).map((l) => `<div class="adm-row"><div class="main adm-log">
      <span class="lv ${esc(l.level)}">${esc(l.level)}</span> ${esc(l.logger)} · <span class="adm-sub">${ago(l.t)}</span><br>${esc(l.msg)}</div></div>`).join("")
      : `<div class="adm-row"><span class="adm-sub">No warnings since the hub started.</span></div>`}</div>`)}
    <p class="note">Telemetry lives in memory and starts over when the hub restarts. Raw refresh reads each brand directly (at most once every 10 s per brand).</p>`);
}

// Elapsed timers on busy buttons
setInterval(() => {
  if (state.tab !== "admin") return;
  view.querySelectorAll(".elapsed[data-since]").forEach((el) => { el.textContent = `${Math.round((Date.now() - Number(el.dataset.since)) / 1000)} s`; });
}, 1000);

// Remember which sections are open ("toggle" doesn't bubble, so listen in the capture phase).
view.addEventListener("toggle", (e) => {
  const key = e.target.dataset?.fold;
  if (!key) return;
  if (e.target.open) adminOpen.add(key); else adminOpen.delete(key);
  try { localStorage.setItem("adminOpen", JSON.stringify([...adminOpen])); } catch { /* private mode */ }
}, true);

view.addEventListener("change", (e) => {
  if (e.target.id !== "adm-log-brand") return;
  adminLogBrand = e.target.value;
  drawAdmin();
});

function rawResultHtml(r) {
  const label = Object.fromEntries((adminData?.brands || []).map((b) => [b.brand, b.label]));
  const lines = Object.entries(r.brands || {}).map(([b, x]) => x.ok
    ? `${esc(label[b] || b)}: ${x.devices} device${x.devices === 1 ? "" : "s"}, ${fmtMs(x.ms)}`
    : `<b>${esc(label[b] || b)}</b>: ${x.skipped ? "" : "failed, "}${esc(x.error)}`);
  if (r.history) {
    const h = r.history;
    lines.push(h.ok ? `History: ${[h.water_days != null && `${h.water_days} water days`, h.energy_slots != null && `${h.energy_slots} electricity slots`, h.weather_days != null && `${h.weather_days} weather days`].filter(Boolean).join(", ") || "nothing new"}, ${fmtMs(h.ms)}`
      : `<b>History</b>: ${esc(h.error || (h.problems || []).join("; "))}`);
  }
  return `Done in ${fmtMs(r.ms)}<br>` + lines.join("<br>");
}

async function adminAction(key, run) {
  if (adminBusy.has(key)) return;
  adminBusy.set(key, Date.now());
  drawAdmin();
  try {
    adminResult = await run();
  } catch (err) {
    adminResult = { ok: false, html: esc(err.message) };
  } finally {
    adminBusy.delete(key);
  }
  try { adminData = await api("GET", "/api/admin/telemetry"); } catch {}
  if (state.tab === "admin") drawAdmin();
}

view.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-adm]");
  if (!btn || state.tab !== "admin") return;
  const kind = btn.dataset.adm;
  if (kind === "raw" || kind === "backfill" || kind === "brand") {
    const body = kind === "raw" ? { collect: true } : kind === "backfill" ? { backfill_days: 28 } : { brands: [btn.dataset.brand] };
    const key = kind === "brand" ? `brand:${btn.dataset.brand}` : kind;
    adminAction(key, async () => {
      const r = await api("POST", "/api/admin/refresh/raw", body, { timeout: kind === "backfill" ? 600000 : 180000 });
      state.devices = [];  // Rooms reloads with what was just read
      const ok = Object.values(r.brands).every((x) => x.ok) && (!r.history || r.history.ok);
      return { ok, html: rawResultHtml(r) };
    });
  } else if (kind === "cache") {
    const reload = btn.dataset.reload === "1";
    const name = btn.dataset.cache || null;
    adminAction(name ? `cache:${name}:${reload ? 1 : 0}` : `cache-${reload ? "reload" : "clear"}`, async () => {
      const r = await api("POST", "/api/admin/cache/refresh", { cache: name, reload }, { timeout: 120000 });
      const parts = Object.entries(r.caches).map(([n, c]) => `${esc(n)}: ${c.before.size} → ${c.after.size} entries${c.errors.length ? ` (<b>${esc(c.errors.join("; "))}</b>)` : ""}`);
      return { ok: Object.values(r.caches).every((c) => !c.errors.length), html: `${reload ? "Reloaded" : "Cleared"} in ${fmtMs(r.ms)}<br>${parts.join("<br>")}` };
    });
  }
});

// ---------- update the hub: branch, pull, restart ----------
let updatePoll = null;
view.addEventListener("click", (e) => { if (e.target.closest("[data-update-open]")) openUpdate(); });

async function openUpdate() {
  for (const k of Object.keys(branchInfo)) delete branchInfo[k];
  openSheet("Update the hub", `<p class="note">Checking GitHub…</p>`);
  let st;
  try { st = await api("GET", "/api/admin/update"); } catch (err) { $(".sheet-body", sheet).innerHTML = `<p class="note">${esc(err.message)}</p>`; return; }
  drawUpdate(st);
}

// Release notes are small Markdown: headings, bullets, bold, italics and code.
function mdNotes(text) {
  const inline = (t) => esc(t).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/(^|[^*])\*([^*]+)\*/g, "$1<i>$2</i>").replace(/`([^`]+)`/g, "<code>$1</code>");
  const out = [];
  let list = false, item = null, subs = [];
  const flush = () => { if (item !== null) { out.push(`<li>${inline(item)}${subs.length ? `<ul>${subs.map((x) => `<li>${inline(x)}</li>`).join("")}</ul>` : ""}</li>`); item = null; subs = []; } };
  for (const raw of (text || "").split("\n")) {
    const line = raw.trimEnd();
    if (/^- /.test(line)) { if (!list) { out.push("<ul>"); list = true; } flush(); item = line.slice(2); continue; }
    if (item !== null && /^\s+- /.test(line)) { subs.push(line.trim().slice(2)); continue; }
    if (item !== null && /^\s+\S/.test(line)) { if (subs.length) subs[subs.length - 1] += " " + line.trim(); else item += " " + line.trim(); continue; }
    flush();
    if (list) { out.push("</ul>"); list = false; }
    const h = line.match(/^#{2,4}\s+(.*)/);
    if (h) out.push(`<h4>${inline(h[1])}</h4>`);
    else if (line.trim()) out.push(`<p>${inline(line)}</p>`);
  }
  flush();
  if (list) out.push("</ul>");
  return out.join("");
}

// A section of the Update sheet that folds; which ones are folded is remembered.
const updFold = (key, title, count, html) => `<details class="adm-fold" data-upd-fold="${key}" ${localStorage.getItem(`upd-fold-${key}`) === "closed" ? "" : "open"}>
  <summary class="adm-section section-title"><span>${title}${count ? ` (${count})` : ""}</span></summary>${html}</details>`;

function releasesCard(st, running) {
  const rels = st.releases || [];
  if (!rels.length) return `<div class="card"><div class="row"><span class="sub wrap">No releases yet. Each merge into main becomes one (v0.1.0, v0.2.0, …) with notes.</span></div></div>`;
  const newer = rels.filter((r) => r.newer);
  return updFold("releases", "Releases", 0, `
    <div class="card">
      <div class="row"><span class="sub wrap">${st.release ? `Running release <b>${esc(st.release)}</b>.` : `Running ${esc(versionFull(st))} from ${esc(st.branch)}${newer.length < rels.length ? ` (includes ${esc(rels.find((r) => !r.newer)?.tag || "")})` : ""}.`}
        ${newer.length ? `${newer.length} newer release${newer.length === 1 ? "" : "s"}. Tap one to read its notes.` : "Nothing newer."}</span></div>
      ${rels.map((r) => `
        <details class="release" data-release="${esc(r.tag)}">
          <summary class="row"><span class="main"><span class="name small">${esc(r.title)}</span><span class="sub">${esc(r.date)}</span></span>
            <span class="sub-value">${r.running ? "running" : r.newer ? "<b>new</b>" : "older"}</span>${icon("chevron", "ic chev")}</summary>
          <div class="release-notes">${mdNotes(r.notes)}</div>
          ${r.running ? "" : `<div class="inline"><button class="pill ${r.newer ? "primary" : ""}" data-install="${esc(r.tag)}" ${running ? "disabled" : ""}>${r.newer ? "Install" : "Go back to"} ${esc(r.tag)} and restart</button></div>`}
        </details>`).join("")}
    </div>`);
}

// Branches read like releases: tap one for its notes, its changes and what installing it means.
const branchInfo = {};
const isPreview = (b) => b.new > 0 && b.name !== "main";
function branchesCard(st, running, list = st.branches) {
  const rows = [...list].sort((a, b) => (b.name === st.branch) - (a.name === st.branch) || (b.name === "main") - (a.name === "main"));
  return `<div class="card">${rows.map((b) => {
    const on = b.name === st.branch;
    return `<details class="release" data-branch="${esc(b.name)}">
      <summary class="row"><span class="main"><span class="name small">${esc(isPreview(b) && b.version ? b.version : b.name)}</span><span class="sub wrap">${isPreview(b) && b.version ? `${esc(b.name)}<br>` : ""}${esc(b.subject)} · ${esc(b.updated)}</span></span>
        <span class="sub-value">${b.new ? `<b>${b.new} new</b>` : on ? "running" : ""}</span>${icon("chevron", "ic chev")}</summary>
      <div data-branch-body>${branchInfo[b.name] ? branchHtml(branchInfo[b.name], st, running) : `<p class="note">Loading…</p>`}</div></details>`;
  }).join("")}</div>`;
}

function branchHtml(b, st, running) {
  const on = b.name === st.branch, plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
  const facts = [b.release ? `Includes ${b.release}` : "", b.base ? `${plural(b.count, "change")} since ${b.base}${b.files ? `, ${plural(b.files, "file")}` : ""}` : plural(b.count, "change"),
    b.behind_base && b.name !== "main" ? `misses ${plural(b.behind_base, "change")} that main has` : "",
    b.to_install ? `${plural(b.to_install, "change")} you don't run yet` : "nothing you don't already run",
    b.dropped && !on ? `leaves out ${plural(b.dropped, "change")} you run now` : "", b.packages ? "installs other packages (a few minutes)" : ""].filter(Boolean);
  const same = on && !b.to_install;
  return `<p class="note">${esc(facts.join(" · "))}.</p>
    <div class="release-notes">${b.notes ? `<h4>${esc(b.title || "What's new")}</h4>${mdNotes(b.notes)}` : ""}</div>
    ${b.commits.length ? `<details class="why" ${b.notes ? "" : "open"}><summary>${b.count > b.commits.length ? `Latest ${b.commits.length} of ${b.count} changes` : plural(b.count, "change")}</summary>
      <ul class="update-list">${b.commits.map((c) => `<li>${esc(c.subject)} <span class="sub">${esc(c.commit)}, ${esc(c.date)}</span></li>`).join("")}</ul></details>` : ""}
    ${same ? "" : `<div class="inline"><button class="pill primary" data-branch-go="${esc(b.name)}" ${running ? "disabled" : ""}>${on ? "Pull" : "Switch to it"} and restart</button>
      <button class="pill" data-branch-pull="${esc(b.name)}" ${running ? "disabled" : ""}>${on ? "Pull" : "Switch"} only</button></div>`}`;
}

function lastUpdateHtml(last) {
  if (!last || last.ok) return "";
  return `<div class="card"><div class="row rec"><span class="status status-serious" aria-hidden="true">!</span><div class="main"><span class="name">The update to ${esc(last.label)} didn't start</span>
    <span class="sub wrap">${esc(last.reason || "")} ${last.back_to ? `The hub went back to ${esc(last.back_to)}.` : "Check the hub on the Mac."} ${esc(new Date(last.at * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }))}</span></div></div></div>`;
}

// The version answering right now, and what an update in progress means for the person looking at it.
function liveCard(st) {
  const v = st.live, waiting = v.commit && st.commit !== v.commit;
  const [level, mark, text] = v.state === "trying" ? ["warning", "…", "An update is being tried in a separate copy. You stay on this version until it passes."]
    : v.state === "switching" ? ["warning", "…", "Switching to the new version now. This page reloads when it's live."]
    : waiting ? ["warning", "!", `${versionFull(st)} is downloaded but not running yet. Restart to use it.`]
    : v.state === "checking" ? ["good", "✓", "You're on the new version. For its first 20 seconds the hub goes back by itself if it stops."]
    : ["good", "✓", "You're on this one. No other copy is running."];
  return `<div class="card"><div class="row rec"><span class="status status-${level}" aria-hidden="true">${mark}</span>
    <div class="main"><span class="name">Live now: ${esc(versionFull(v))}</span>
      <span class="sub wrap">${esc(text)}</span>
      <span class="sub wrap">${esc([v.subject, v.label, `since ${sinceText(v.started)}`].filter(Boolean).join(" · "))}</span></div></div></div>`;
}

// ---------- what's new: the live version's notes, then the version before it, then older ones ----------
async function openNotes() {
  openSheet("What's new", `<p class="note">Loading…</p>`);
  const body = $(".sheet-body", sheet);
  let r;
  try { r = await api("GET", "/api/version/notes"); } catch (err) { body.innerHTML = `<p class="note">${esc(err.message)}</p>`; return; }
  const v = r.live, [now, prev, ...older] = r.versions;
  const date = (d) => new Date(`${d}T12:00`).toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
  const section = (x, tag, open, extra = "") => `<details class="release" data-version="${esc(x.version)}" ${open ? "open" : ""}>
      <summary class="row"><span class="main"><span class="sub">${esc([tag, x.released ? `released ${date(x.released)}` : x === now ? "not released yet" : ""].filter(Boolean).join(" · "))}</span><span class="name wrap">${esc(x.title)}</span></span>${icon("chevron", "ic chev")}</summary>
      ${extra}<div class="release-notes">${mdNotes(x.notes) || "<p>No notes.</p>"}</div></details>`;
  const latest = r.commits.length ? `<details class="why notes-commits"><summary>Latest changes in this build</summary>
      <ul class="update-list">${r.commits.map((c) => `<li>${esc(c.subject)} <span class="sub">${esc(c.commit)}, ${esc(c.date)}</span></li>`).join("")}</ul></details>` : "";
  body.innerHTML = `
    <div class="card"><div class="row"><span class="main"><span class="name">${esc(versionName(v))}</span>
      <span class="sub wrap">${v.commit && v.commit !== v.name ? `Build ${esc(v.commit)} · live` : "Live"} since ${esc(sinceText(v.started))}</span></span>
      <button class="pill small" id="notes-update">Update the hub</button></div></div>
    ${prev ? `<div class="inline notes-jump"><button class="chip-btn" id="notes-prev">Jump to the previous version, ${esc(prev.version)}</button></div>` : ""}
    ${now ? `<div class="card notes-card">${section(now, "This version", true, latest)}</div>` : `<p class="note">This build has no release notes.</p>`}
    ${prev ? `<div class="card notes-card">${section(prev, "Previous version", true)}</div>` : ""}
    ${older.length ? `<div class="section-title"><span>Older versions</span></div><div class="card">${older.map((x) => section(x, "", false)).join("")}</div>` : ""}`;
  $("#notes-update", body).onclick = () => openUpdate();
  const jump = $("#notes-prev", body);
  if (jump) jump.onclick = () => $(`[data-version="${CSS.escape(prev.version)}"]`, body).scrollIntoView({ block: "start", behavior: "smooth" });
}

function drawUpdate(st) {
  state.version = st.live;
  drawVersion();
  const body = $(".sheet-body", sheet);
  if (!body) return;
  const job = st.job;
  const running = job && (job.state === "running" || job.state === "restarting");
  const opened = new Set([...body.querySelectorAll("details.release[open]")].map((d) => d.dataset.branch || d.dataset.release));
  body.innerHTML = `
    ${liveCard(st)}
    ${lastUpdateHtml(st.last)}
    ${st.branches.some(isPreview) ? updFold("previews", "Previews to try", st.branches.filter(isPreview).length, `
      ${branchesCard(st, running, st.branches.filter(isPreview))}
      <p class="note">Newer than what's running, and not released yet. Tap one to read its notes or switch to it.</p>`) : ""}
    ${releasesCard(st, running)}
    ${updFold("branches", "Branches", 0, `<div class="card">
      <div class="row"><span class="sub wrap">${st.fetch_error ? `Couldn't check GitHub: ${esc(st.fetch_error)}`
        : st.detached ? "Running a release, not a branch." : st.behind ? `${st.behind} new change(s) on GitHub:` : "Up to date with GitHub."}${st.ahead ? ` This Mac has ${st.ahead} commit(s) GitHub doesn't.` : ""}</span></div>
      ${st.incoming.length ? `<div class="row"><ul class="update-list">${st.incoming.map((l) => `<li>${esc(l)}</li>`).join("")}</ul></div>` : ""}
      ${st.dirty.length ? `<div class="row"><span class="sub wrap">Edited on this Mac (updating will stop until these are committed or discarded): ${esc(st.dirty.join(", "))}</span></div>` : ""}
    </div>
    ${branchesCard(st, running, st.branches.filter((b) => !isPreview(b)))}`)}
    <p class="note">An update is tried first as a second copy beside the running hub, with a copy of your data. The hub switches only if that copy answers, and goes back by itself if the new version then can't start.</p>
    <div class="inline">
      <button class="pill danger" id="upd-restart" ${running ? "disabled" : ""}>Restart</button>
    </div>
    ${st.service ? "" : `<p class="note">The hub isn't running as the background service, so a restart replaces its process. Run scripts/install-service.sh once to make restarts and start-at-login automatic.</p>`}
    ${job ? `<div class="card update-log"><div class="row"><span class="name small">${{ running: "Updating…", restarting: "Switching over…", done: "Done", failed: "Didn't update" }[job.state] || job.state} · ${esc(job.branch)}</span></div>
      <pre>${esc(job.log.join("\n"))}</pre></div>` : ""}`;
  const start = async (branch, restart) => {
    if (branch !== st.branch && !(await ask(`Switch the hub from ${st.detached ? st.release || st.name : st.branch} to ${branch}?`, { ok: "Switch" }))) return;
    try { updateFrom = state.version; await api("POST", "/api/admin/update", { branch, restart }); pollUpdate(); }
    catch (err) { toast(err.message); }
  };
  sheet.querySelectorAll("[data-install]").forEach((b) => b.addEventListener("click", async () => {
    const tag = b.dataset.install;
    if (!confirm(`Move the hub to ${tag} and restart? It's tried out first, then takes over in a few seconds.${(st.releases.find((r) => r.tag === tag) || {}).newer ? "" : " This goes back to an older release; newer data stays as it is."}`)) return;
    try { updateFrom = state.version; await api("POST", "/api/admin/update", { tag, restart: true }); pollUpdate(); }
    catch (err) { toast(err.message); }
  }));
  const wire = (root) => {
    root.querySelectorAll("[data-branch-go]").forEach((b) => b.addEventListener("click", () => start(b.dataset.branchGo, true)));
    root.querySelectorAll("[data-branch-pull]").forEach((b) => b.addEventListener("click", () => start(b.dataset.branchPull, false)));
  };
  wire(body);
  body.querySelectorAll("details[data-branch]").forEach((d) => {
    const name = d.dataset.branch, into = $("[data-branch-body]", d);
    d.addEventListener("toggle", async () => {
      if (!d.open || branchInfo[name]) return;
      try { branchInfo[name] = await api("GET", `/api/admin/update/branch?name=${encodeURIComponent(name)}`); into.innerHTML = branchHtml(branchInfo[name], st, running); wire(into); }
      catch (err) { into.innerHTML = `<p class="note">${esc(err.message)}</p>`; }
    });
  });
  body.querySelectorAll("details.release").forEach((d) => { if (opened.has(d.dataset.branch || d.dataset.release)) d.open = true; });
  body.querySelectorAll("[data-upd-fold]").forEach((d) => d.addEventListener("toggle", () => localStorage.setItem(`upd-fold-${d.dataset.updFold}`, d.open ? "open" : "closed")));
  $("#upd-restart", sheet).addEventListener("click", async (e) => {
    if (!(await ask("Restart the hub now? It's back in a few seconds.", { ok: "Restart", danger: true }))) return;
    e.target.disabled = true;
    try { updateFrom = state.version; await api("POST", "/api/admin/restart"); toast("Restarting…"); waitForHub(); }
    catch (err) { toast(err.message); e.target.disabled = false; }
  });
  if (running && !updatePoll) pollUpdate();
}

function pollUpdate() {
  clearTimeout(updatePoll);
  updatePoll = setTimeout(async () => {
    updatePoll = null;
    if (!sheet.open) return;
    try {
      const st = await api("GET", "/api/admin/update?fetch=false");
      drawUpdate(st);
      if (st.job?.state === "running") pollUpdate();
      else if (st.job?.state === "restarting") waitForHub("update");
    } catch { waitForHub("update"); }      // the hub went away mid-restart
  }, 1500);
}

// After a restart: wait for the new process, not just any answer (the old one keeps answering until it hands over),
// then reload so the new code and pages are used.
let updateFrom = null, waitingForHub = false;      // the version when the update or restart was asked for
async function waitForHub(kind = "restart") {
  if (waitingForHub) return;
  waitingForHub = true;
  const before = updateFrom || state.version;
  const body = $(".sheet-body", sheet);
  if (body) body.insertAdjacentHTML("beforeend", `<p class="note" id="upd-wait">Waiting for the hub to come back…</p>`);
  if (before?.commit) sessionStorage.setItem("updating", `${before.commit} ${kind}`);
  for (let i = 0; i < 90; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    try {
      const res = await fetch("/api/version", { cache: "no-store" });
      // 404: went to an older version that doesn't say which it is; 401: signed out, the page asks to sign in
      if (res.status === 404 || res.status === 401 || (res.ok && (await res.json()).started !== before?.started)) { location.reload(); return; }
    } catch {}
  }
  sessionStorage.removeItem("updating");
  waitingForHub = false;
  toast("The hub hasn't come back yet. Check the Mac.");
}

// ---------- restart straight from the Admin screen ----------
view.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-restart]");
  if (!b) return;
  if (!(await ask("Restart the hub now? It's back in a few seconds.", { ok: "Restart", danger: true }))) return;
  b.disabled = true;
  try {
    updateFrom = state.version;
    await api("POST", "/api/admin/restart");
    openSheet("Restarting the hub", `<p class="note">The hub is restarting. This page reloads when it's back.</p>`);
    waitForHub();
  } catch (err) { toast(err.message); b.disabled = false; }
});

// ---------- log viewer: the last 1000 lines, then follow new lines live ----------
let logTimer = null, logEnd = 0, logLines = [];
const LOG_MAX = 1000;
view.addEventListener("click", (e) => { if (e.target.closest("[data-log-open]")) openLog(); });

async function openLog() {
  sheet.classList.add("full");
  openSheet("Hub log", `
    <div class="log-bar">
      <input type="search" id="log-filter" placeholder="Search the log" autocomplete="off">
      <div class="log-chips" role="group" aria-label="Show">
        <button class="fchip on" data-log-level="all">All</button>
        <button class="fchip" data-log-level="warn">Warnings</button>
        <button class="fchip" data-log-level="error">Errors</button>
        <button class="fchip" data-log-http>HTTP requests</button>
        <select id="log-source" class="log-source" aria-label="Source"><option value="">All sources</option></select>
      </div>
    </div>
    <div id="log-view" class="log-view" role="log" aria-live="off">Loading…</div>
    <div class="log-foot">
      <span class="note" id="log-info"></span>
      <button class="pill small" id="log-copy">Copy shown</button>
      <label class="inline log-follow"><span class="sub">Follow</span><span class="switch"><input type="checkbox" id="log-follow" checked><span></span></span></label>
    </div>
    <button class="pill primary log-latest" id="log-latest" hidden>↓ Latest</button>`);
  sheet.addEventListener("close", () => { sheet.classList.remove("full"); clearTimeout(logTimer); }, { once: true });
  logLines = []; logEnd = 0; logLevel = "all"; logHttp = false;
  $("#log-filter", sheet).addEventListener("input", debounce(drawLog, 150));
  $("#log-source", sheet).addEventListener("change", drawLog);
  sheet.querySelectorAll("[data-log-level]").forEach((b) => b.addEventListener("click", () => {
    logLevel = b.dataset.logLevel;
    sheet.querySelectorAll("[data-log-level]").forEach((x) => x.classList.toggle("on", x === b));
    drawLog();
  }));
  $("[data-log-http]", sheet).addEventListener("click", (e) => { logHttp = !logHttp; e.currentTarget.classList.toggle("on", logHttp); drawLog(); });
  $("#log-follow", sheet).addEventListener("change", (e) => { if (e.target.checked) { followLog(); toBottom(); } else clearTimeout(logTimer); });
  $("#log-latest", sheet).addEventListener("click", toBottom);
  $("#log-copy", sheet).addEventListener("click", async () => {
    const text = logShown.map((e) => e.raw).join("\n");
    try { await navigator.clipboard.writeText(text); toast(`Copied ${logShown.length} entries`); } catch { toast("Couldn't copy"); }
  });
  $("#log-view", sheet).addEventListener("scroll", () => {
    const v = $("#log-view", sheet);
    $("#log-latest", sheet).hidden = v.scrollHeight - v.scrollTop - v.clientHeight < 60;
  });
  await loadLog(null);
  followLog();
}
let logLevel = "all", logHttp = false, logShown = [];
const LOG_RE = /^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)(?:,\d+)? (\S+) (DEBUG|INFO|WARNING|ERROR|CRITICAL) (.*)$/;

// Lines into entries: a traceback or other continuation belongs to the entry above it.
function logEntries(lines) {
  const out = [];
  for (const raw of lines) {
    const m = raw.match(LOG_RE);
    if (m) out.push({ day: m[1], time: m[2], src: m[3], level: m[4], msg: m[5], more: [], raw });
    else if (out.length) { out[out.length - 1].more.push(raw); out[out.length - 1].raw += "\n" + raw; }
    else out.push({ day: "", time: "", src: "", level: "INFO", msg: raw, more: [], raw });
  }
  return out;
}

async function loadLog(after) {
  try {
    const r = await api("GET", `/api/admin/logfile?lines=${LOG_MAX}` + (after != null ? `&after=${after}` : ""));
    if (r.missing) { $("#log-view", sheet).textContent = `No log file yet at ${r.path}.`; return; }
    const fresh = r.text.split("\n");
    if (fresh[fresh.length - 1] === "") fresh.pop();
    if (!fresh.length && !r.reset) return;
    logLines = r.reset ? fresh : logLines.concat(fresh);
    if (logLines.length > LOG_MAX) logLines = logLines.slice(-LOG_MAX);
    logEnd = r.end;
    drawLog();
  } catch (err) { const v = $("#log-view", sheet); if (v) v.textContent = err.message; }
}

const shortSrc = (s) => s.replace(/^hub\.adapters\./, "").replace(/^hub\./, "").replace(/_adapter$/, "");
function drawLog() {
  const v = $("#log-view", sheet);
  if (!v) return;
  const entries = logEntries(logLines);
  const sources = [...new Set(entries.map((e) => shortSrc(e.src)).filter(Boolean))].sort();
  const pick = $("#log-source", sheet);
  if (pick && pick.options.length - 1 !== sources.length) {
    const keep = pick.value;
    pick.innerHTML = `<option value="">All sources</option>` + sources.map((x) => `<option ${x === keep ? "selected" : ""}>${esc(x)}</option>`).join("");
  }
  const q = ($("#log-filter", sheet)?.value || "").toLowerCase(), src = pick?.value || "";
  const rank = { DEBUG: 0, INFO: 1, WARNING: 2, ERROR: 3, CRITICAL: 3 };
  const min = { all: 0, warn: 2, error: 3 }[logLevel];
  logShown = entries.filter((e) => rank[e.level] >= min && (logHttp || e.src !== "httpx" || rank[e.level] >= 2)
    && (!src || shortSrc(e.src) === src) && (!q || e.raw.toLowerCase().includes(q)));
  const hidden = entries.length - logShown.length;
  const atBottom = v.scrollHeight - v.scrollTop - v.clientHeight < 60;
  const today = new Date().toISOString().slice(0, 10);
  let lastDay = "";
  v.innerHTML = logShown.map((e) => {
    const dayBreak = e.day && e.day !== lastDay ? `<div class="log-day">${e.day === today ? "Today" : esc(e.day)}</div>` : "";
    lastDay = e.day || lastDay;
    const lv = e.level === "CRITICAL" ? "ERROR" : e.level;
    return `${dayBreak}<div class="log-row lv-${lv}">
      <span class="log-time">${esc(e.time)}</span><span class="log-lv">${lv === "WARNING" ? "WARN" : esc(lv)}</span>
      <span class="log-src">${esc(shortSrc(e.src))}</span><span class="log-msg">${esc(e.msg)}${e.more.length ? `<details><summary>${e.more.length} more line${e.more.length > 1 ? "s" : ""}</summary><pre>${esc(e.more.join("\n"))}</pre></details>` : ""}</span></div>`;
  }).join("") || `<p class="note">Nothing matches.</p>`;
  const errs = entries.filter((e) => rank[e.level] >= 3).length, warns = entries.filter((e) => e.level === "WARNING").length;
  $("#log-info", sheet).textContent = `${logShown.length} of ${entries.length} entries · ${errs} error${errs === 1 ? "" : "s"}, ${warns} warning${warns === 1 ? "" : "s"}`
    + (hidden && !logHttp && entries.some((e) => e.src === "httpx") ? " · HTTP requests hidden" : "");
  if ((atBottom && $("#log-follow", sheet)?.checked) || !v.dataset.seen) { v.scrollTop = v.scrollHeight; v.dataset.seen = "1"; }
  requestAnimationFrame(() => {
    if (!v.isConnected) return;
    if ($("#log-follow", sheet)?.checked && (atBottom || v.dataset.seen === "1")) { v.scrollTop = v.scrollHeight; v.dataset.seen = "2"; }
    $("#log-latest", sheet).hidden = v.scrollHeight - v.scrollTop - v.clientHeight < 60;
  });
}
function toBottom() { const v = $("#log-view", sheet); if (v) v.scrollTop = v.scrollHeight; $("#log-latest", sheet).hidden = true; }

function followLog() {
  clearTimeout(logTimer);
  logTimer = setTimeout(async () => {
    if (!sheet.open || !$("#log-view", sheet) || !$("#log-follow", sheet)?.checked) return;
    if (!document.hidden) await loadLog(logEnd);
    followLog();
  }, 2000);
}

// ---------- what's using CPU: a 15-second sampling profile ----------
view.addEventListener("click", async (e) => {
  if (!e.target.closest("[data-profile]")) return;
  openSheet("What's using CPU", `<p class="note">Watching the hub for 15 seconds…</p>`);
  try {
    const r = await api("POST", "/api/admin/profile?seconds=15");
    $(".sheet-body", sheet).innerHTML = `
      <p class="note">Over ${r.seconds} s the hub used ${r.cpu_pct}% of one CPU core (a little of that is this measurement).
        Busy means running rather than waiting for the network or a timer.</p>
      ${r.threads.length ? r.threads.map((t) => `
        <div class="section-title"><span>${esc(t.name)} · busy ${t.busy_pct}% of the time</span></div>
        <div class="card">${t.top.map((x) => `<div class="row"><span class="main"><span class="name small mono">${esc(x.where)}</span></span>
          <span class="sub-value">${x.pct}%</span></div>`).join("")}</div>`).join("")
        : `<p class="note">Nothing was busy while watching: the CPU figure comes from short bursts. Try again, or while the app is open on another device.</p>`}
      <button class="pill" id="profile-again">Measure again</button>`;
    $("#profile-again", sheet).addEventListener("click", () => view.querySelector("[data-profile]")?.click());
  } catch (err) { $(".sheet-body", sheet).innerHTML = `<p class="note">${esc(err.message)}</p>`; }
});

// ---------- Home Assistant: start, stop, restart (its UTM virtual machine on this Mac) ----------
view.addEventListener("click", (e) => { if (e.target.closest("[data-ha-admin]")) openHaAdmin(); });

async function openHaAdmin(message) {
  if (!sheet.open || !$(".ha-admin", sheet)) openSheet("Home Assistant", `<div class="ha-admin"><p class="note">Checking…</p></div>`);
  let st;
  try { st = await api("GET", "/api/admin/ha"); }
  catch (err) { $(".ha-admin", sheet).innerHTML = `<p class="note">${esc(err.message)}</p>`; return; }
  const vm = st.vm;
  const running = vm ? vm.status === "started" : st.connected;
  const state = st.busy ? `${st.busy === "stop" ? "Stopping" : st.busy === "start" ? "Starting" : "Restarting"}…`
    : st.connected ? `Running · ${esc(st.version || "")}` : running ? "Starting up, or not answering" : "Stopped";
  const named = st.machines.filter((m) => /home assistant/i.test(m.name));
  $(".ha-admin", sheet).innerHTML = `
    ${message ? `<div class="adm-result" role="status">${esc(message)}</div>` : ""}
    <div class="card">
      <div class="row"><div class="main"><span class="name">${dot(st.connected ? "ok" : running ? "warn" : "bad")} ${state}</span>
        <span class="sub wrap">${esc(st.url || "Not connected in Settings")}${st.connected ? ` · ${st.entities} entities` : ""}${vm ? ` · machine “${esc(vm.name)}” ${esc(vm.status)}` : ""}${st.error ? ` · ${esc(st.error)}` : ""}</span></div></div>
      ${st.machines.length > 1 ? `<div class="row"><label class="inline"><span class="sub">Home Assistant machine</span>
        <select id="ha-vm">${st.saved_vm ? "" : `<option value="">Automatic${vm ? ` (${esc(vm.name)})` : ""}</option>`}${st.machines.map((m) => `
          <option value="${esc(m.name)}" ${st.saved_vm === m.name ? "selected" : ""}>${esc(m.name)} · ${esc(m.status)}</option>`).join("")}</select></label></div>` : ""}
    </div>
    <div class="inline">
      <button class="pill primary" data-ha-act="start" ${running || st.busy || !st.utm ? "disabled" : ""}>Start</button>
      <button class="pill" data-ha-act="restart" ${!running || st.busy ? "disabled" : ""}>Restart</button>
      <button class="pill danger" data-ha-act="stop" ${!running || st.busy || !st.utm ? "disabled" : ""}>Stop</button>
      <a class="pill" href="${esc(st.url || "#")}" target="_blank" rel="noopener">Open Home Assistant</a>
    </div>
    <p class="note">Restart restarts Home Assistant itself (about a minute). Stop shuts Home Assistant down cleanly and powers its
      machine off; devices it runs stop responding until you start it again. Start boots the machine in UTM.
      ${named.length > 1 && !st.saved_vm ? " More than one machine has “Home Assistant” in its name: the running one is used." : ""}</p>`;
  $("#ha-vm", sheet)?.addEventListener("change", async (e) => {
    try { await api("PUT", "/api/admin/ha/vm", { name: e.target.value || null }); openHaAdmin("Saved."); } catch (err) { toast(err.message); }
  });
  sheet.querySelectorAll("[data-ha-act]").forEach((b) => b.addEventListener("click", async () => {
    const act = b.dataset.haAct;
    if (act === "stop" && !(await ask("Stop Home Assistant? Devices it runs won't respond until it's started again.", { ok: "Stop", danger: true }))) return;
    sheet.querySelectorAll("[data-ha-act]").forEach((x) => (x.disabled = true));
    b.textContent = { start: "Starting…", stop: "Stopping…", restart: "Restarting…" }[act];
    try { const r = await api("POST", `/api/admin/ha/${act}`); openHaAdmin(r.message); }
    catch (err) { toast(err.message); openHaAdmin(); }
  }));
}
