"use strict";
// Insights tab: water use, sprinkler runs and weather together. Charts are plain SVG.
// Colors come from --viz-* tokens in style.css (validated for color-blind separation in light and dark).

const SVGNS = "http://www.w3.org/2000/svg";
const photoUrl = (id) => `/api/photos/${encodeURIComponent(id)}`;
let insightRange = { days: 28, end: null };
RANGES.ins = { get: () => insightRange, set: (r) => { insightRange = r; renderInsights(true).catch((err) => toast(err.message)); } };
let insightView = "water";

function fmtNum(n, digits = 0) {
  if (n == null) return "–";
  return Number(n).toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: digits });
}
function compact(n) {
  if (n == null) return "–";
  return Math.abs(n) >= 10000 ? `${fmtNum(n / 1000, 1)}K` : fmtNum(n);
}
function shortDay(iso) {
  const d = new Date(iso + "T12:00");
  return d.toLocaleDateString([], { month: "short", day: "numeric" });
}
function niceMax(v) {
  if (!v || v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  return [1, 2, 2.5, 5, 10].map((m) => m * p).find((m) => m >= v);
}
function el(tag, attrs = {}, parent) {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (parent) parent.appendChild(n);
  return n;
}
// Column with a 4px rounded top and a square base.
function columnPath(x, y, w, h) {
  const r = Math.min(4, w / 2, h);
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}

const tip = (() => {
  const t = document.createElement("div");
  t.className = "viz-tip"; t.hidden = true; t.setAttribute("role", "status");
  document.body.appendChild(t);
  return t;
})();
function showTip(evt, title, rows) {
  tip.replaceChildren();
  const h = document.createElement("div"); h.className = "viz-tip-title"; h.textContent = title; tip.appendChild(h);
  for (const [value, label, color] of rows) {
    const r = document.createElement("div"); r.className = "viz-tip-row";
    const key = document.createElement("span"); key.className = "viz-key-line"; key.style.background = color;
    const v = document.createElement("b"); v.textContent = value;
    const l = document.createElement("span"); l.textContent = label;
    r.append(key, v, l); tip.appendChild(r);
  }
  tip.hidden = false;
  const box = evt.target.getBoundingClientRect ? evt.target.getBoundingClientRect() : { left: evt.clientX, top: evt.clientY, width: 0 };
  const x = evt.clientX ?? box.left + box.width / 2, y = evt.clientY ?? box.top;
  tip.style.left = `${Math.min(window.innerWidth - tip.offsetWidth - 8, Math.max(8, x - tip.offsetWidth / 2))}px`;
  tip.style.top = `${Math.max(8, y - tip.offsetHeight - 12)}px`;
}
function hideTip() { tip.hidden = true; }

// Daily columns: stacked (sprinkler on household) or single, plus an optional line on the same unit.
function columnChart(container, { days, stacks, line, unit, digits = 0, forecast = () => false, label, note }) {
  // Drawn at the card's real width, so 11px text stays 11px on a phone.
  const W = Math.max(300, Math.round(container.getBoundingClientRect().width - 32)), H = 220, L = 40, R = 8, T = 12, B = 26;
  const totals = days.map((d, i) => stacks.reduce((s, st) => s + (st.values[i] || 0), 0));
  const maxV = niceMax(Math.max(...totals, ...(line ? line.values.map((v) => v || 0) : [0])));
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "viz", role: "img", "aria-label": label });
  const y = (v) => T + (H - T - B) * (1 - v / maxV);
  for (let k = 0; k <= 4; k++) {
    const v = (maxV / 4) * k;
    el("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "viz-grid" }, svg);
    const t = el("text", { x: L - 6, y: y(v) + 4, class: "viz-axis", "text-anchor": "end" }, svg);
    t.textContent = digits ? fmtNum(v, digits) : compact(v);
  }
  const band = (W - L - R) / days.length;
  const bw = Math.min(24, Math.max(3, band - 2));
  const step = Math.ceil(days.length / Math.max(3, Math.floor(W / 80)));
  days.forEach((day, i) => {
    const x = L + band * i + (band - bw) / 2;
    let base = 0;
    stacks.forEach((st, si) => {
      const v = st.values[i] || 0;
      if (v <= 0) return;
      const top = si === stacks.length - 1 || stacks.slice(si + 1).every((s2) => !(s2.values[i] > 0));
      const y0 = y(base), y1 = y(base + v);
      const h = Math.max(0, y0 - y1 - (base > 0 ? 2 : 0)); // 2px surface gap between segments
      el("path", { d: top ? columnPath(x, y1, bw, h) : `M${x},${y1}h${bw}v${h}h${-bw}Z`,
        fill: st.color, class: `viz-mark${forecast(day) ? " viz-forecast" : ""}` }, svg);
      base += v;
    });
    if (i % step === 0) {
      const t = el("text", { x: x + bw / 2, y: H - 8, class: "viz-axis", "text-anchor": "middle" }, svg);
      t.textContent = shortDay(day);
    }
    // Hit target: the whole day band, taller than the marks.
    const hit = el("rect", { x: L + band * i, y: T, width: band, height: H - T - B, class: "viz-hit", tabindex: 0 }, svg);
    const rows = stacks.map((st) => [st.values[i] == null ? "–" : `${fmtNum(st.values[i], digits)} ${unit}`, st.name, st.color]);
    if (line) rows.push([line.values[i] == null ? "–" : `${fmtNum(line.values[i], 2)} ${unit}`, line.name, line.color]);
    const title = `${shortDay(day)}${forecast(day) ? " (forecast)" : ""}${note ? note(day) : ""}`;
    hit.addEventListener("pointermove", (e) => showTip(e, title, rows));
    hit.addEventListener("focus", (e) => showTip(e, title, rows));
    hit.addEventListener("pointerleave", hideTip); hit.addEventListener("blur", hideTip);
  });
  if (line) {
    const pts = line.values.map((v, i) => (v == null ? null : [L + band * i + band / 2, y(v)]));
    let d = "";
    pts.forEach((p, i) => { if (p) d += `${d && pts[i - 1] ? "L" : "M"}${p[0]},${p[1]}`; });
    el("path", { d, class: "viz-line", stroke: line.color }, svg);
    const last = [...pts].reverse().find(Boolean);
    if (last) el("circle", { cx: last[0], cy: last[1], r: 4, fill: line.color, class: "viz-dot" }, svg);
  }
  svg.setAttribute("width", W); svg.setAttribute("height", H);
  container.appendChild(svg);
}

function legend(items) {
  return `<div class="viz-legend">${items.map(([name, color, kind]) =>
    `<span><i class="viz-swatch ${kind === "line" ? "line" : ""}" style="background:${color}"></i>${esc(name)}</span>`).join("")}</div>`;
}

const STATUS_ICON = { good: "✓", warning: "!", serious: "!!" };

// ---------- one Chart / Table switch for every section that shows numbers by day ----------
// vizSection() returns the section; mountViz() draws the charts that are showing. The choice is remembered per section.
const VIZ_DRAW = new Map();
function vizMode(key) { try { return localStorage.getItem(`viz:${key}`) || "chart"; } catch { return "chart"; } }
function vizSection(key, title, { chart, table, draw, note = "" }) {
  VIZ_DRAW.set(key, draw);
  const m = vizMode(key);
  return `<div class="viz-sec" data-viz="${key}">
    <div class="section-title"><span>${esc(title)}</span>
      <span class="segmented viz-seg" role="tablist" aria-label="Show as">
        <button class="${m === "chart" ? "on" : ""}" data-viz-mode="chart" role="tab">Chart</button>
        <button class="${m === "table" ? "on" : ""}" data-viz-mode="table" role="tab">Table</button></span></div>
    <div class="viz-chart" ${m === "table" ? "hidden" : ""}>${chart}</div>
    <div class="viz-tbl" ${m === "chart" ? "hidden" : ""}>${table}</div>${note}</div>`;
}
function mountViz(root = view) {
  root.querySelectorAll(".viz-sec").forEach((sec) => {
    if (vizMode(sec.dataset.viz) !== "chart" || sec.dataset.drawn) return;
    if (sec.closest("details:not([open])")) return;
    sec.dataset.drawn = "1";
    try { VIZ_DRAW.get(sec.dataset.viz)?.(sec); } catch (err) { console.error(err); }
  });
}
document.addEventListener("toggle", (e) => { if (e.target.open && e.target.querySelector?.(".viz-sec")) mountViz(e.target); }, true);
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-viz-mode]");
  if (!b) return;
  const sec = b.closest(".viz-sec"), m = b.dataset.vizMode;
  try { localStorage.setItem(`viz:${sec.dataset.viz}`, m); } catch {}
  sec.querySelectorAll("[data-viz-mode]").forEach((x) => x.classList.toggle("on", x === b));
  sec.querySelector(".viz-chart").hidden = m !== "chart";
  sec.querySelector(".viz-tbl").hidden = m !== "table";
  mountViz(sec.parentElement);
});

function insightControls() {
  return `
    <div class="filters">
      <span class="segmented" role="tablist">
        <button class="${insightView === "water" ? "on" : ""}" data-view="water" role="tab">Water</button>
        <button class="${insightView === "energy" ? "on" : ""}" data-view="energy" role="tab">Electricity</button>
        <button class="${insightView === "pool" ? "on" : ""}" data-view="pool" role="tab">Pool</button>
        <button class="${insightView === "hvac" ? "on" : ""}" data-view="hvac" role="tab">HVAC</button>
        <button class="${insightView === "gas" ? "on" : ""}" data-view="gas" role="tab">Gas</button>
      </span>
    </div>
    <div class="filters">${rangeBar("ins")}
      <button class="pill small" id="ins-backfill" title="Fetch the last 4 weeks of water, electricity, weather and sprinkler history">Fetch last 4 weeks</button>
    </div>`;
}

function bindInsightControls() {
  view.querySelectorAll("[data-view]").forEach((b) => b.addEventListener("click", () => { insightView = b.dataset.view; renderInsights(true); }));
  $("#ins-backfill")?.addEventListener("click", async (e) => {
    e.target.disabled = true; e.target.textContent = "Fetching… (about a minute)";
    try {
      const r = await api("POST", "/api/backfill");
      const got = [r.water_days && `${r.water_days} days of water`, r.energy_slots && `${Math.round(r.energy_slots / 96)} days of electricity`,
        r.weather_days && "weather", r.sprinkler_runs_reconstructed != null && `${r.sprinkler_runs_reconstructed} past sprinkler runs`].filter(Boolean);
      toast(r.problems.length ? r.problems.join("; ") : `Got ${got.join(", ") || "nothing new"}`);
      await renderInsights(true);
    } catch (err) { toast(err.message); e.target.disabled = false; e.target.textContent = "Fetch last 4 weeks"; }
  });
}

async function renderInsights(fetch = true) {
  if (insightView === "energy") return renderEnergy(fetch);
  if (insightView === "pool") return renderPool(fetch);
  if (insightView === "hvac") return renderHvac(fetch);
  if (insightView === "gas") return renderGas(fetch);
  if (fetch) [state.insights] = await Promise.all([api("GET", `/api/insights?${rangeQuery(insightRange)}`), loadTrials()]);
  if (state.tab !== "insights") return;  // the user moved on while this loaded
  const ins = state.insights;
  const css = getComputedStyle(document.documentElement);
  const color = (n) => css.getPropertyValue(`--viz-${n}`).trim();
  const C = { other: color(1), sprinkler: color(2), rain: color(3), et: color(4) };
  const s = ins.summary;
  const past = ins.series.filter((r) => !r.forecast);
  const nothing = !ins.has_water && !ins.has_weather && !ins.has_runs;

  view.innerHTML = `
    ${ins.location ? "" : `<div class="card pad"><b>Set your location for weather</b>
      <p class="note">Rain and evaporation come from Open‑Meteo, free and with no account.</p>
      <div class="row key-row"><input type="text" id="loc-q" placeholder="City, State (e.g. McKinney, TX)">
      <button class="pill primary" id="loc-save">Save</button></div></div>`}
    ${insightControls()}
    ${nothing ? insightRange.end ? `<p class="empty">No water or weather readings for these dates.</p>` : `<p class="empty">Nothing to show yet. Connect McKinney water and Rain Bird in Settings, set your location, then tap <b>Fetch last 4 weeks</b>.</p>` : `
    ${waterBrief(ins)}
    ${ins.winter && !insightRange.end ? winterHtml(ins.winter) : ""}
    ${trialsHtml("sprinkler")}
    <div id="ins-body"></div>`}`;

  $("#loc-save")?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try { const r = await api("PUT", "/api/location", { query: $("#loc-q").value.trim() }); toast(`Weather for ${r.name}`); renderInsights(true); }
    catch (err) { toast(err.message); e.target.disabled = false; }
  });
  bindInsightControls();
  const body = $("#ins-body");
  if (!body) return;

  body.innerHTML = vizSection("water", "Daily water", {
    chart: `<div class="card pad chart" data-c="water">${legend([["Everything else", C.other], ["Sprinklers (estimated)", C.sprinkler]])}</div>
      <div class="section-title"><span>Weather</span></div>
      <div class="card pad chart" data-c="weather">${legend([["Rain", C.rain], ["Evaporation", C.et, "line"]])}</div>
      <p class="note">Faded columns are the forecast. Evaporation is how much water a lawn loses to sun, heat and wind.</p>`,
    table: `<div class="table-wrap"><table class="viz-table"><thead><tr>
      <th>Day</th><th>Water (gal)</th><th>Sprinklers (gal)</th><th>Everything else (gal)</th><th>Sprinklers ran</th><th>Rain (in)</th><th>Evaporation (in)</th><th>High (°F)</th></tr></thead>
      <tbody>${ins.series.map((r) => `<tr><td>${esc(shortDay(r.day))}${r.forecast ? " (forecast)" : ""}</td><td>${fmtNum(r.total_gal)}</td><td>${fmtNum(r.sprinkler_gal)}</td><td>${fmtNum(r.other_gal)}</td><td>${fmtDuration(r.minutes)}</td><td>${fmtNum(r.rain_in, 2)}</td><td>${fmtNum(r.et0_in, 2)}</td><td>${fmtNum(r.tmax_f)}</td></tr>`).join("")}</tbody></table></div>`,
    draw: (sec) => {
      const w = sec.querySelector('[data-c="water"]'), wx = sec.querySelector('[data-c="weather"]');
      if (ins.has_water) {
        columnChart(w, { days: past.map((r) => r.day), unit: "gal", label: "Daily water use in gallons",
          stacks: [{ name: "Everything else", color: C.other, values: past.map((r) => r.other_gal ?? r.total_gal) },
                   { name: "Sprinklers (estimated)", color: C.sprinkler, values: past.map((r) => r.sprinkler_gal) }] });
      } else w.insertAdjacentHTML("beforeend", `<p class="note">Connect McKinney water in Settings.</p>`);
      if (ins.has_weather) {
        columnChart(wx, { days: ins.series.map((r) => r.day), unit: "in", digits: 2, label: "Daily rain and evaporation in inches",
          forecast: (d) => ins.series.find((r) => r.day === d)?.forecast,
          stacks: [{ name: "Rain", color: C.rain, values: ins.series.map((r) => r.rain_in) }],
          line: { name: "Evaporation", color: C.et, values: ins.series.map((r) => r.et0_in) } });
      } else wx.insertAdjacentHTML("beforeend", `<p class="note">Set your location above.</p>`);
    },
  });
  mountViz(body);
  const bad = ins.checks?.some((c) => c.ok === false);
  body.insertAdjacentHTML("beforeend", `
    ${splitHtml(ins)}
    <details class="ev" open><summary>Zones</summary><div class="ev-body">${zonesHtml(ins)}</div></details>
    <details class="ev"><summary>Measure gallons per minute</summary><div class="ev-body"><div id="flow-box"></div></div></details>
    ${ins.checks?.length ? `<details class="ev" ${bad ? "open" : ""}><summary>Data check${bad ? " (something to fix)" : ""}</summary><div class="ev-body">${checksHtml(ins)}</div></details>` : ""}`);
  body.insertAdjacentHTML("afterbegin", `<div id="water-events"></div>`);
  renderWaterEvents();
  bindZoneCards(ins);
  renderFlowTests(ins);
}

// ---------- data check: why the water-to-sprinkler link is or isn't captured ----------
function waterBrief(ins) {
  const s = ins.summary, recs = ins.recommendations || [];
  const acts = sortActions(recs.filter((r) => r.do));
  const w = ins.winter;
  if (w?.alert) acts.unshift({ level: "serious", do: "Turn the sprinkler controller's dial to OFF", title: "Sprinklers ran in winter mode.", text: w.alert.text });
  const share = s.sprinkler_share == null ? null : Math.round(s.sprinkler_share * 100);
  // most of the water goes to the lawn, but no zone's flow has been measured: a test finds which one
  if (share >= 30 && !w?.active && ins.has_runs && !trialOpen("sprinkler").length && !ins.zones.some((z) => z.flow_tests)) acts.push({ level: "neutral", do: "Find the zone that uses the most water",
    title: `Sprinklers are ${share}% of your water, but the zones haven't been measured one by one.`,
    text: "Each zone runs alone for 10 minutes, one every 2 hours after midnight, when the house uses almost no water. The meter's hourly readings then show each zone's gallons per minute and its share of a week's watering.",
    button: `<button class="pill primary" data-zone-test>Test each zone</button>` });
  const evidence = recs.filter((r) => !r.do);
  if (ins.leak && !ins.leak.suspect) evidence.push({ level: "good", title: `Overnight use is normal: about ${fmtNum(ins.leak.gallons_per_hour, 1)} gal/hour`,
    text: `1–5 AM with no watering, over ${ins.leak.nights} nights.` });
  return briefHtml({
    level: worstLevel(acts.map((a) => a.level)),
    headline: `${compact(s.total_gal)} gallons in ${ins.days} days${share != null ? `, ${share}% on sprinklers` : ""}`,
    sub: `${insightRange.end ? `${rangeText(insightRange)}. ` : ""}${s.watering_slots?.length ? `The meter shows watering at ${s.watering_slots.map((h) => `${h % 12 || 12} ${h < 12 ? "AM" : "PM"}`).join(" and ")}. ` : ""}`
      + `${fmtNum(s.rain_in, 2)} in of rain, ${fmtNum(s.et0_in, 2)} in of evaporation${w?.active && !insightRange.end ? ". The lawn is dormant and needs no regular watering." : ins.need_week_in != null ? `. The lawn needed ${fmtNum(ins.need_week_in, 2)} in ${insightRange.end ? "over the last 7 of those days" : "last week"}.` : "."}`,
    numbers: [["Per day", `${compact(s.total_gal / Math.max(ins.days, 1))} gal`], ["Sprinklers", share == null ? "–" : `${share}%`, `${compact(s.sprinkler_gal)} gal, ${fmtDuration(s.minutes)}`],
      ["Rain", `${fmtNum(s.rain_in, 2)} in`], ["Evaporation", `${fmtNum(s.et0_in, 2)} in`, "lawn loses about 70%"]],
    actions: acts,
  }) + evidenceHtml(evidence, []);
}

function checksHtml(ins) {
  if (!ins.checks?.length) return "";
  const missing = ins.checks.filter((c) => c.ok === false).length;
  return `<div class="section-title"><span>Data check</span><span class="muted small">${missing ? `${missing} to fix` : "all good"}</span></div>
    <div class="card">${ins.checks.map((c) => `
      <div class="row rec"><span class="status ${c.ok === true ? "status-good" : c.ok === false ? "status-warning" : "status-neutral"}" aria-hidden="true">${c.ok === true ? "✓" : c.ok === false ? "!" : "…"}</span>
        <div class="main"><span class="name">${esc(c.title)}</span><span class="sub wrap">${esc(c.detail)}</span></div></div>`).join("")}</div>`;
}

// ---------- zones: advice, flow and photos ----------
const ADVICE = {
  increase: ["Water more", "serious"], reduce: ["Water less", "warning"], keep: ["Keep as is", "good"],
  inspect: ["Check the heads", "warning"], wait: ["Take a photo", "neutral"],
};

function flowText(z) {
  if (z.gpm == null) return `<span class="muted">gal/min: learning</span>`;
  if (z.gpm_source === "flow test") return `${fmtNum(z.gpm, 1)} gal/min <span class="muted">(flow test${z.flow_tests > 1 ? `, ${z.flow_tests} runs` : ""})</span>`;
  return `${fmtNum(z.gpm, 1)}${z.plus_minus != null ? ` ± ${fmtNum(z.plus_minus, 1)}` : ""} gal/min <span class="muted">(estimated from ${z.samples} hours)</span>`;
}

// Where the sprinkler water goes, zone by zone; what no measured zone explains stays its own row.
function splitHtml(ins) {
  const sp = ins.split;
  if (!sp) return "";
  const rows = [...sp.zones.map((z) => ({ name: z.label, sub: z.tested ? "" : "flow estimated", ...z })),
    ...(sp.unassigned_gal ? [{ name: "Not matched to a zone", sub: sp.unmeasured.length ? `${sp.unmeasured.join(", ")} not measured yet` : "runs the hub didn't see", gallons: sp.unassigned_gal, share: sp.unassigned_share, rest: true }] : [])];
  const top = Math.max(...rows.map((r) => r.share));
  return `<div class="section-title"><span>Sprinkler water by zone</span></div>
    <div class="card">${rows.map((r) => `<div class="row power-row ${r.rest ? "rest" : ""}" style="--share:${Math.max(2, r.share / top * 100).toFixed(1)}%">
      <span class="tile-icon small">${icon("sprinkler")}</span>
      <span class="main"><span class="name">${esc(r.name)}</span>${r.sub ? `<span class="sub wrap">${esc(r.sub)}</span>` : ""}<span class="power-bar" aria-hidden="true"></span></span>
      <span class="sub-value">${compact(r.gallons)} gal · ${Math.round(r.share * 100)}%</span></div>`).join("")}</div>`;
}

function zonesHtml(ins) {
  if (!ins.zones.length) return `<div class="section-title"><span>Zones</span></div><p class="note">No sprinkler runs recorded yet.</p>`;
  return `<div class="section-title"><span>Zones</span>${ins.need_week_in != null ? `<span class="muted small">Lawn needed ${fmtNum(ins.need_week_in, 2)} in last week</span>` : ""}</div>
    <div class="card">${ins.zones.map((z) => {
      const a = z.advice || { action: "wait", change_pct: 0, reason: "" };
      const [label, level] = ADVICE[a.action] || ADVICE.wait;
      const pct = a.change_pct ? ` ${a.change_pct > 0 ? "+" : "−"}${Math.abs(a.change_pct)}%` : "";
      const photo = a.photo;
      return `
      <div class="row zone-card">
        ${photo ? `<img class="zone-thumb" src="${photoUrl(photo.id)}" alt="Latest photo of ${esc(z.label)}" data-zone-photos="${z.zone}">`
                : `<button class="zone-thumb empty" data-zone-photos="${z.zone}" aria-label="Photos of ${esc(z.label)}">📷</button>`}
        <div class="main">
          <span class="name">${esc(z.label)} <span class="chip-status status-${level}">${label}${pct}</span></span>
          <span class="sub wrap">${esc(a.reason)}</span>
          <span class="sub wrap">${flowText(z)} · last week ${z.week_in != null ? `${fmtNum(z.week_in, 2)} in` : `${fmtDuration(z.minutes)} in ${ins.days} days`}${photo && photo.green_share != null ? ` · ${Math.round(photo.green_share * 100)}% green` : ""}</span>
        </div>
        <label class="pill photo-btn" aria-label="Take a photo of ${esc(z.label)}">Photo
          <input type="file" accept="image/*" capture="environment" data-zone-upload="${z.zone}" hidden></label>
      </div>`; }).join("")}</div>
    <p class="note">Photos work best in daylight, from the same spot each time, aimed at the grass. The hub measures how green each one is on the Mac${state.status?.claude?.connected ? ", and Claude looks for signs of too much or too little water" : "; add an Anthropic API key in Settings to have Claude assess them too"}.</p>`;
}

// Photos from an iPhone can be large or HEIC: draw onto a canvas and send a JPEG.
async function photoToJpeg(file) {
  const bitmap = await createImageBitmap(file);
  const scale = Math.min(1, 2048 / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(bitmap.width * scale); canvas.height = Math.round(bitmap.height * scale);
  canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.88));
}

async function uploadZonePhoto(zone, file) {
  toast("Analysing the photo…");
  const blob = await photoToJpeg(file);
  const res = await fetch(`/api/rainbird/zones/${zone}/photos`, { method: "POST", body: blob, credentials: "same-origin", headers: { "Content-Type": "image/jpeg" } });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Error ${res.status}`);
  const p = data.photo;
  toast(p.green_share == null ? "Saved. No grass found in that photo; aim at the lawn." : `Saved: ${Math.round(p.green_share * 100)}% green${p.ai ? `. Claude: ${p.ai.summary}` : ""}${p.ai_error ? ` (${p.ai_error})` : ""}`);
}

function bindZoneCards(ins) {
  view.querySelectorAll("[data-zone-upload]").forEach((input) => input.addEventListener("change", async () => {
    const file = input.files?.[0];
    if (!file) return;
    try { await uploadZonePhoto(input.dataset.zoneUpload, file); await renderInsights(true); }
    catch (err) { toast(err.message); }
    input.value = "";
  }));
  view.querySelectorAll("[data-zone-photos]").forEach((el) => el.addEventListener("click", () =>
    openZonePhotos(ins.zones.find((z) => String(z.zone) === el.dataset.zonePhotos))));
}

async function openZonePhotos(zone) {
  const list = await api("GET", `/api/rainbird/zones/${zone.zone}/photos`);
  openSheet(`${zone.label}: photos`, `
    <label class="pill primary photo-btn">Take a photo<input type="file" accept="image/*" capture="environment" id="zp-new" hidden></label>
    ${list.length ? list.map((p) => `
      <div class="card photo-card">
        <img src="${photoUrl(p.id)}" alt="${esc(zone.label)} on ${esc(p.taken)}">
        <div class="pad">
          <span class="name small">${esc(new Date(p.taken).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }))}
            · ${p.green_share == null ? "no grass found" : `${Math.round(p.green_share * 100)}% green`}</span>
          ${p.ai ? `<p class="note"><b>Claude: ${esc(p.ai.verdict)}</b> (${esc(p.ai.confidence)} confidence${p.ai.dormant ? ", looks dormant" : ""}). ${esc(p.ai.summary)}
            ${p.ai.observations.length ? `<br>${p.ai.observations.map(esc).join(" · ")}` : ""}</p>` : ""}
          <div class="inline">
            ${state.status?.claude?.connected ? `<button class="pill" data-assess="${p.id}">${p.ai ? "Ask Claude again" : "Ask Claude"}</button>` : ""}
            <button class="pill danger" data-del-photo="${p.id}">Delete</button>
          </div>
        </div>
      </div>`).join("") : `<p class="note">No photos yet. Stand in the same spot each time so changes show up.</p>`}`);
  $("#zp-new", sheet).addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try { await uploadZonePhoto(zone.zone, file); openZonePhotos(zone); } catch (err) { toast(err.message); }
  });
  sheet.querySelectorAll("[data-assess]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true; b.textContent = "Asking Claude…";
    try { await api("POST", `/api/photos/${b.dataset.assess}/assess`); openZonePhotos(zone); }
    catch (err) { toast(err.message); b.disabled = false; }
  }));
  sheet.querySelectorAll("[data-del-photo]").forEach((b) => b.addEventListener("click", async () => {
    if (b.dataset.armed !== "1") { b.dataset.armed = "1"; b.textContent = "Tap again to delete"; return; }
    try { await api("DELETE", `/api/photos/${b.dataset.delPhoto}`); openZonePhotos(zone); } catch (err) { toast(err.message); }
  }));
}

// ---------- water events: "this stretch was baths" ----------
async function renderWaterEvents() {
  const box = $("#water-events");
  if (!box) return;
  let events;
  try { ({ events } = await api("GET", "/api/water/events")); } catch { return; }
  const t = (iso) => new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const day = (iso) => new Date(iso).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
  const text = (e) => {
    const r = e.result;
    if (r.status === "running") return ["Tracking now", "The meter's hours are read once they're posted."];
    if (r.status === "waiting") return ["Waiting for the water meter", "My Water Advisor usually posts a day's hours by the next day."];
    const each = r.each == null ? "" : `About ${fmtNum(r.each)} gal each${/bath|shower/i.test(e.name) && r.shower_minutes ? `, like ${r.shower_minutes} min in a standard shower` : ""}. `;
    return [r.usual == null ? `${fmtNum(r.gallons)} gallons` : `${fmtNum(r.extra)} gallons more than usual`,
      `${each}${r.usual == null ? "" : `${fmtNum(r.gallons)} gal in all; ${fmtNum(r.usual)} is usual for these hours. `}${r.day_gallons ? `${Math.round(100 * r.gallons / r.day_gallons)}% of the day's water. ` : ""}Meter hours ${t(r.hours_from)} to ${t(r.hours_to)}: ${r.by_hour.map((h) => fmtNum(h.gallons)).join(" + ")} gal.${r.sprinklers ? " Sprinklers ran in these hours too, so this is too high." : ""}`];
  };
  box.innerHTML = `<div class="section-title"><span>What used the water</span><button class="pill small" data-we="new">Log an activity</button></div>
    ${events.length ? `<div class="card">${events.slice(0, 6).map((e, i) => { const [head, sub] = text(e); return `<button class="row cal-row" data-we="${i}"><span class="main">
      <span class="sub">${esc(e.name)}${e.people ? ` × ${e.people}` : ""} · ${esc(day(e.start))}, ${esc(t(e.start))} to ${esc(t(e.end))}</span><span class="name">${esc(head)}</span><span class="sub wrap">${esc(sub)}</span>
      ${e.people || e.result.status === "running" ? "" : `<span class="sub wrap">Tap to add how many, for a figure each.</span>`}</span>${icon("chevron", "ic chev")}</button>`; }).join("")}</div>`
      : `<p class="note">Say when it was baths, laundry or a car wash, and the hub works out the gallons from the meter.</p>`}`;
  box.querySelectorAll("[data-we]").forEach((b) => b.addEventListener("click", () => openWaterEvent(events[b.dataset.we])));
}

function openWaterEvent(e = null) {
  const local = (d) => new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16), now = new Date();
  openSheet(e ? e.name : "Log an activity", `
    <label class="field"><span>What</span><input type="text" id="we-name" maxlength="40" value="${esc(e?.name || "")}" placeholder="Baths"></label>
    <label class="field"><span>From</span><input type="datetime-local" id="we-start" value="${esc(e?.start || local(new Date(now - 3600e3)))}"></label>
    <label class="field"><span>To</span><input type="datetime-local" id="we-end" value="${esc(e?.end || local(now))}"></label>
    <label class="field"><span>How many (baths, loads…)</span><input type="number" id="we-n" min="1" max="50" inputmode="numeric" value="${e?.people ?? ""}" placeholder="Optional"></label>
    <p class="note">The meter counts whole hours, so every hour this touches is included. The end can be later than now.</p>
    <div class="row-btns"><button class="pill primary" id="we-save">Save</button>${e ? `<button class="pill danger" id="we-del">Delete</button>` : ""}</div>`);
  const url = `/api/water/events${e ? `/${e.id}` : ""}`;
  $("#we-save", sheet).addEventListener("click", async () => {
    const body = { name: $("#we-name", sheet).value.trim() || "Baths", start: $("#we-start", sheet).value, end: $("#we-end", sheet).value, people: Number($("#we-n", sheet).value) || null };
    if (!body.start || !body.end) return toast("Set both times");
    try { await api(e ? "PUT" : "POST", url, body); sheet.close(); toast("Saved"); renderWaterEvents(); } catch (err) { toast(err.message); }
  });
  $("#we-del", sheet)?.addEventListener("click", async () => {
    if (!(await ask(`Delete “${e.name}”? The meter's readings stay.`, { ok: "Delete", danger: true }))) return;
    try { await api("DELETE", url); sheet.close(); toast("Deleted"); renderWaterEvents(); } catch (err) { toast(err.message); }
  });
}

// ---------- flow tests ----------
async function renderFlowTests(ins) {
  const box = $("#flow-box");
  if (!box) return;
  let data;
  try { data = await api("GET", "/api/rainbird/flow-tests"); } catch { return; }
  const planned = data.tests.filter((t) => t.status === "planned");
  const recent = data.tests.filter((t) => t.status !== "planned").slice(0, 8);
  const when = (iso) => new Date(iso).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });
  box.innerHTML = `
    <div class="section-title"><span>Measure gal/min</span></div>
    <div class="card pad">
      <p class="note">A flow test runs each zone by itself for a few minutes in its own hour after midnight, when the house uses almost no water, then reads that hour from the water meter. It's more accurate than the estimate. Six zones a night; the Mac must be awake.</p>
      ${planned.length ? `<p class="note"><b>Planned:</b> ${planned.slice().reverse().map((t) => `zone ${t.zone} at ${esc(when(t.start))}`).join(", ")}</p>
        <button class="pill danger" id="flow-cancel">Cancel the plan</button>`
      : `<div class="inline"><select id="flow-min" aria-label="Minutes per zone">${[5, 10, 15].map((m) => `<option value="${m}" ${m === 10 ? "selected" : ""}>${m} min per zone</option>`).join("")}</select>
        <button class="pill primary" id="flow-plan">Test all zones tonight</button></div>`}
      ${recent.length ? `<div class="table-wrap flow-table"><table class="viz-table"><thead><tr><th>Zone</th><th>When</th><th>Result</th></tr></thead><tbody>
        ${recent.map((t) => `<tr><td>${t.zone}</td><td>${esc(when(t.start))}</td><td>${t.status === "measured" ? `${fmtNum(t.gpm, 1)} gal/min` : `<span class="muted">${esc(t.status === "ran" ? "waiting for the meter" : t.note || t.status)}</span>`}</td></tr>`).join("")}
      </tbody></table></div>` : ""}
    </div>`;
  $("#flow-plan")?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try {
      const zones = ins.zones.map((z) => z.zone);
      const rows = await api("POST", "/api/rainbird/flow-tests", { zones, minutes: Number($("#flow-min").value) });
      toast(`Planned ${rows.length} zone test(s), starting 12:05 AM`); renderFlowTests(ins);
    } catch (err) { toast(err.message); e.target.disabled = false; }
  });
  $("#flow-cancel")?.addEventListener("click", async () => {
    try { await api("DELETE", "/api/rainbird/flow-tests"); toast("Flow test cancelled"); renderFlowTests(ins); } catch (err) { toast(err.message); }
  });
}

// ---------- Electricity view ----------
function fmtSlot(start, end) {
  const a = new Date(start), b = new Date(end);
  const t = (d) => d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return `${a.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })}, ${t(a)}–${t(b)}`;
}

async function renderEnergy(fetch = true) {
  if (fetch) state.energy = await api("GET", `/api/energy?${rangeQuery(insightRange)}`);
  if (state.tab !== "insights") return;
  const en = state.energy;
  const css = getComputedStyle(document.documentElement);
  const C = { devices: css.getPropertyValue("--viz-1").trim(), hvac: css.getPropertyValue("--viz-2").trim(), other: css.getPropertyValue("--viz-3").trim(),
              fridges: (css.getPropertyValue("--viz-4") || css.getPropertyValue("--viz-5")).trim() || "#8a6fd1" };
  const s = en.summary;
  view.innerHTML = `${insightControls()}
    ${!en.has_energy ? insightRange.end ? `<p class="empty">No electricity readings for these dates.</p>` : `<p class="empty">No electricity data yet. Connect Smart Meter Texas in Settings, then tap <b>Fetch last 4 weeks</b>. Smart Meter Texas posts each day's 15-minute data the next day.</p>` : `
    ${energyBrief(en)}
    <div id="en-body"></div>`}`;
  bindInsightControls();
  const body = $("#en-body");
  if (!body) {
    if (en.has_energy === false) planHtml().then((html) => { if (state.tab === "insights" && insightView === "energy") view.insertAdjacentHTML("beforeend", html); }).catch(() => {});
    return;
  }
  planHtml().then((html) => { if (body.isConnected) body.insertAdjacentHTML("beforeend", `<details class="ev"><summary>Bills, plan and free hours</summary><div class="ev-body">${html}</div></details>`); }).catch((err) => toast(err.message));
  const temp = (d) => { const r = en.series.find((x) => x.day === d); return r && r.tmean_f != null ? ` · ${Math.round(r.tmean_f)}°F` : ""; };
  body.innerHTML = vizSection("energy", "Daily electricity", {
    chart: `<div class="card pad chart" data-c="energy">${legend([["Tracked devices", C.devices], ...(en.fixed_loads.length ? [["Fridges and freezers", C.fridges]] : []), ["Heating and cooling (estimated)", C.hvac], ["Everything else", C.other]])}</div>`,
    table: `<div class="table-wrap"><table class="viz-table"><thead><tr><th>Day</th><th>Total (kWh)</th><th>Tracked devices</th><th>Fridges and freezers</th><th>Heating and cooling (est.)</th><th>Everything else</th><th>Mean temp (°F)</th></tr></thead>
      <tbody>${en.series.map((r) => `<tr><td>${esc(shortDay(r.day))}</td><td>${fmtNum(r.total_kwh, 1)}</td><td>${fmtNum(r.devices_kwh, 1)}</td><td>${fmtNum(r.appliances_kwh, 1)}</td><td>${fmtNum(r.hvac_kwh, 1)}</td><td>${fmtNum(r.other_kwh, 1)}</td><td>${fmtNum(r.tmean_f)}</td></tr>`).join("")}</tbody></table></div>`,
    note: `<p class="note">Heating and cooling is estimated from how daily use rises with outside temperature${en.hvac ? ` (fit R² ${en.hvac.r2})` : ""}. Hover a day for its temperature.</p>`,
    draw: (sec) => columnChart(sec.querySelector('[data-c="energy"]'), { days: en.series.map((r) => r.day), unit: "kWh", digits: 1, label: "Daily electricity in kWh", note: temp,
      stacks: [{ name: "Tracked devices", color: C.devices, values: en.series.map((r) => r.devices_kwh) },
               ...(en.fixed_loads.length ? [{ name: "Fridges and freezers", color: C.fridges, values: en.series.map((r) => r.appliances_kwh || 0) }] : []),
               { name: "Heating and cooling (estimated)", color: C.hvac, values: en.series.map((r) => r.hvac_kwh || 0) },
               { name: "Everything else", color: C.other, values: en.series.map((r) => r.other_kwh) }] }),
  });
  mountViz(body);
  body.insertAdjacentHTML("beforeend", `
    ${en.leviton ? `<details class="ev" open><summary>Lights and switches (Leviton)</summary><div class="ev-body">${levitonInsight(en.leviton)}</div></details>` : ""}
    <details class="ev"><summary>Always-on appliances</summary><div class="ev-body">
    <div class="card" id="fixed-loads">${en.fixed_loads.map((f) => `
      <div class="row"><div class="main"><span class="name small">${esc(f.name)}</span>
        <span class="sub wrap">${esc(f.type_label)} · ${fmtEnergy(f.kwh_year_used)} a year ${f.source === "typical" ? "(typical)" : "(label)"} · ${fmtPower(f.kwh_year_used * 1000 / 8760)} average</span></div>
        <button class="pill small" data-fixed-edit="${f.id}">Edit</button><button class="pill small danger" data-fixed-del="${f.id}">Remove</button></div>`).join("")}
      <div class="row"><span class="sub wrap">Fridges, freezers and coolers aren't connected but run all the time. Add each one; the kWh per year on its yellow EnergyGuide label is best, otherwise a typical figure is used.</span></div>
      <div class="row key-row"><input type="text" id="fixed-name" placeholder="Name, e.g. Garage freezer" maxlength="40">
        <select id="fixed-type">${Object.entries(en.appliance_types).map(([k, t]) => `<option value="${k}">${esc(t.label)} (~${t.kwh_year} kWh/yr)</option>`).join("")}</select>
        <input type="number" id="fixed-kwh" placeholder="kWh/yr from label (optional)" min="10" max="5000">
        <button class="pill primary" id="fixed-add">Add</button></div>
    </div></div></details>
    <details class="ev"><summary>Biggest spikes</summary><div class="ev-body">
    ${en.spikes.length ? `<div class="card">${en.spikes.map((e) => `
      <div class="row"><div class="main"><span class="name small">${esc(fmtSlot(e.start, e.end))}</span>
        <span class="sub wrap">${e.running.length ? `Running: ${esc(e.running.join(", "))}` : "Nothing tracked was running: likely the AC or furnace, an oven or the water heater"}</span></div>
        <span class="sub-value">${fmtPower(e.peak_kw * 1000)} · ${fmtEnergy(e.kwh)}</span></div>`).join("")}</div>`
      : `<p class="note">No spikes stand out yet.</p>`}</div></details>
    <details class="ev"><summary>Devices</summary><div class="ev-body">
    ${en.devices.length ? `<div class="table-wrap"><table class="viz-table"><thead><tr><th>Device</th><th>Time on</th><th>Power</th><th>Energy</th><th></th></tr></thead>
      <tbody>${en.devices.map((d) => `<tr><td>${esc(d.name)}</td><td>${fmtDuration(d.hours * 60)}</td><td>${
        d.status === "entered" ? `${fmtPower(d.kw * 1000)} <span class="muted">entered</span>`
        : d.status === "reported" ? `${fmtPower(d.kw * 1000)} <span class="muted">from the device</span>`
        : d.status === "rated" ? `${fmtPower(d.kw * 1000)} <span class="muted" title="${esc(d.profile || "")}">${d.profile_source === "typical" ? "typical bulb" : "bulb model"}</span>`
        : d.status === "measured" ? fmtPower(d.kw * 1000)
        : d.status === "small" ? `<span class="muted">too small to measure</span>` : `<span class="muted">learning</span>`}</td><td>${fmtEnergy(d.kwh)}</td>
        <td><button class="pill small" data-watts="${esc(d.id)}" data-watts-name="${esc(d.name)}" data-watts-now="${d.watts ?? ""}">${d.watts ? "Edit W" : "Set W"}</button></td></tr>`).join("")}</tbody></table></div>
      <p class="note">Power is worked out by matching when each device ran against the meter's 15-minute readings. The hub records device activity from now on; electricity arrives a day late from Smart Meter Texas.</p>`
      : `<p class="note">No device activity recorded yet. The hub notes every 2 minutes which devices are running (washer, dryer, pool pump, AC, plugs, TV) from now on.</p>`}</div></details>`);
  mountViz(body);
}

function energyBrief(en) {
  const s = en.summary, n = en.series.length, recs = en.recommendations || [];
  const acts = sortActions([...recs.filter((r) => r.do), ...levitonActions(en.leviton)]);
  const always = en.baseline ? en.baseline.watts : en.standby_w;
  const hvacPct = s.hvac_kwh != null && s.total_kwh ? Math.round((s.hvac_kwh / s.total_kwh) * 100) : null;
  const lev = en.leviton?.total;
  const sub = [hvacPct != null ? `Heating and cooling about ${hvacPct}%` : null, always ? `${fmtPower(always)} always on` : null,
    lev?.month_kwh ? `Lights and switches ${fmtNum(lev.month_kwh, 0)} kWh in ${en.leviton.days} days` : null].filter(Boolean).join(" · ");
  return briefHtml({
    level: worstLevel(acts.map((a) => a.level)),
    headline: `${compact(s.total_kwh)} kWh in ${n} day${n === 1 ? "" : "s"}, about ${fmtNum(s.total_kwh / Math.max(n, 1), 0)} a day`,
    sub,
    numbers: [["Per day", `${fmtNum(s.total_kwh / Math.max(n, 1), 0)} kWh`], ["Heating and cooling", hvacPct == null ? "–" : `${hvacPct}%`, s.hvac_kwh == null ? "estimating" : "estimated"],
      ["Always on", always ? fmtPower(always) : "–"], ["Peak 15 min", s.peak_kw == null ? "–" : fmtPower(s.peak_kw * 1000)]],
    actions: acts,
  }) + evidenceHtml(recs.filter((r) => !r.do), []);
}

// Always-on appliances (fridges, freezers, coolers): yearly kWh from the label or a typical figure.
document.addEventListener("click", async (e) => {
  const add = e.target.closest("#fixed-add"), del = e.target.closest("[data-fixed-del]"), edit = e.target.closest("[data-fixed-edit]");
  if (!add && !del && !edit) return;
  try {
    if (add) {
      const name = $("#fixed-name").value.trim(), type = $("#fixed-type").value, kwh = $("#fixed-kwh").value.trim();
      if (!name) { toast("Give it a name, e.g. Garage freezer"); return; }
      await api("POST", "/api/energy/appliances", { name, type, kwh_year: kwh ? Number(kwh) : null });
      toast(`${name} added`);
    } else if (del) {
      await api("DELETE", `/api/energy/appliances/${del.dataset.fixedDel}`);
    } else {
      const f = state.energy.fixed_loads.find((x) => String(x.id) === edit.dataset.fixedEdit);
      const kwh = await askText(`kWh per year for ${f.name} (from its yellow EnergyGuide label; empty for the typical figure)`, f.kwh_year ?? "");
      if (kwh === null) return;
      await api("PUT", `/api/energy/appliances/${f.id}`, { name: f.name, type: f.type, kwh_year: kwh.trim() ? Number(kwh) : null });
    }
    renderEnergy(true);
  } catch (err) { toast(err.message); }
});

// Power when on, entered by the owner (e.g. an incandescent chandelier): counted exactly instead of guessed.
async function editWatts(id, name, now) {
  const answer = await askText(`Power used by ${name} when on, in watts (empty to clear).\nExample: 2 chandeliers with 8 × 60 W bulbs = 960`, now || "");
  if (answer === null) return false;
  const watts = answer.trim() ? Number(answer.trim()) : null;
  if (watts !== null && !(watts >= 1 && watts <= 20000)) { toast("Enter a number of watts between 1 and 20000"); return false; }
  try { await api("PUT", `/api/energy/watts/${encodeURIComponent(id)}`, { watts }); toast(watts ? `${name}: ${watts} W` : `${name}: cleared`); return { watts }; }
  catch (err) { toast(err.message); return false; }
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-watts]");
  if (!b) return;
  const done = await editWatts(b.dataset.watts, b.dataset.wattsName, b.dataset.wattsNow);
  if (!done) return;
  const label = b.id === "f-watts-btn" && $("#f-watts", sheet);
  if (label) { label.textContent = done.watts ? `${done.watts} W` : "Not entered"; b.textContent = done.watts ? "Edit" : "Set watts"; b.dataset.wattsNow = done.watts ?? ""; }
  else if (state.tab === "insights") render(true);
});

// ---------- Gas (Atmos Energy, daily): always-on use, heating, and the furnace ----------
let gasData = null;
async function renderGas(fetch = true) {
  if (fetch || !gasData) gasData = await api("GET", `/api/gas?${rangeQuery(insightRange)}`);
  if (state.tab !== "insights" || insightView !== "gas") return;
  const g = gasData, s = g.summary || {};
  const css = getComputedStyle(document.documentElement);
  const C = { base: css.getPropertyValue("--viz-1").trim(), heat: css.getPropertyValue("--viz-2").trim(), exp: css.getPropertyValue("--viz-4").trim() };
  view.innerHTML = `${insightControls()}
    ${!g.has_gas ? `<p class="empty">${g.connected ? "Fetching gas history from Atmos Energy… check back in a minute." : "Connect Atmos Energy in Settings to see your gas use."}${g.error ? ` ${esc(g.error)}` : ""}</p>` : `
    ${gasBrief(g)}
    ${vizSection("gas", "Daily gas", {
      chart: `<div class="card pad chart" data-c="gas">${legend([["Always on", C.base], ["Heating", C.heat], ["Expected for the weather", C.exp, "line"]])}</div>`,
      table: `<div class="table-wrap"><table class="viz-table"><thead><tr><th>Day</th><th>Gas (CCF)</th><th>Always on</th><th>Heating</th><th>Expected</th><th>Avg temp (°F)</th><th>Heating time</th></tr></thead>
        <tbody>${g.series.map((r) => `<tr><td>${esc(shortDay(r.day))}</td><td>${fmtNum(r.ccf, 1)}</td><td>${fmtNum(r.always_on, 1)}</td><td>${fmtNum(r.heating, 1)}</td><td>${fmtNum(r.expected, 1)}</td><td>${fmtNum(r.temp_f)}</td><td>${r.heat_min ? fmtDuration(r.heat_min) : "–"}</td></tr>`).join("")}</tbody></table></div>`,
      note: `<p class="note">Daily readings from Atmos Energy, usually a day or two behind. Since ${esc(g.first_day)}: ${g.stored_days} days stored.</p>`,
      draw: (sec) => columnChart(sec.querySelector('[data-c="gas"]'), { days: g.series.map((r) => r.day), unit: "CCF", digits: 1, label: "Daily gas in CCF",
        stacks: [{ name: "Always on", color: C.base, values: g.series.map((r) => r.always_on ?? r.ccf) },
                 { name: "Heating", color: C.heat, values: g.series.map((r) => r.heating) }],
        line: { name: "Expected for the weather", color: C.exp, values: g.series.map((r) => r.expected) } }),
    })}`}`;

  bindInsightControls();
  mountViz();
}

function gasBrief(g) {
  const s = g.summary || {}, recs = g.recommendations || [];
  const acts = sortActions(recs.filter((r) => r.do));
  const n = g.series.length;
  return briefHtml({
    level: worstLevel(acts.map((a) => a.level)),
    headline: `${fmtNum(s.total_ccf)} CCF of gas in ${n} days, ${fmtNum(s.per_day, 1)} a day`,
    sub: [s.always_on_share != null ? `${Math.round(s.always_on_share * 100)}% always on (water heater, stove)` : null,
      s.ccf_per_heat_hour != null ? `the furnace burns ${fmtNum(s.ccf_per_heat_hour, 2)} CCF an hour` : null].filter(Boolean).join(", ").replace(/^./, (c) => c.toUpperCase()),
    numbers: [["Per day", `${fmtNum(s.per_day, 1)} CCF`], ["Always on", s.always_on_share == null ? "–" : `${Math.round(s.always_on_share * 100)}%`, g.model ? `${fmtNum(g.model.base, 1)} CCF a day` : "needs warmer days"],
      ["Furnace", s.ccf_per_heat_hour == null ? "–" : `${fmtNum(s.ccf_per_heat_hour, 2)}`, "CCF per hour of heating"], ["Days stored", String(g.stored_days ?? n), g.first_day ? `since ${esc(g.first_day)}` : ""]],
    actions: acts,
  }) + evidenceHtml(recs.filter((r) => !r.do), []);
}

// Lights and switches by name, from My Leviton: per switch, and by day as a chart or a table.
function levitonInsight(lv) {
  if (!lv) return "";
  const t = lv.total || {}, sw = (lv.switches || []).filter((s) => s.month_kwh > 0), days = (t.series || []).map((d) => d.day);
  if (!sw.length) return `<p class="note">No usage from My Leviton in these days${lv.error ? ` · ${esc(lv.error)}` : ""}.</p>`;
  const css = getComputedStyle(document.documentElement), top = sw.slice(0, 4), rest = sw.slice(4);
  const stacks = top.map((s, i) => ({ name: s.name, color: css.getPropertyValue(`--viz-${i + 1}`).trim(), values: days.map((d) => s.series[d] || 0) }));
  if (rest.length) stacks.push({ name: "Other switches", color: css.getPropertyValue("--muted").trim() || "#888", values: days.map((d) => rest.reduce((n, s) => n + (s.series[d] || 0), 0)) });
  const sub = (s) => [s.hours_per_day != null ? `like ${fmtDuration(Math.round(s.hours_per_day * 60))} a day at full brightness` : "", s.first_day && s.first_day > days[0] ? `first use ${shortDay(s.first_day)}` : "",
    s.watts ? `${fmtNum(s.watts)} W ${s.watts_from === "entered" ? "entered here" : "assumed by Leviton"}` : ""].filter(Boolean).join(" · ").replace(/^./, (c) => c.toUpperCase());
  return `<div class="section-title"><span>By switch, ${lv.days} days</span><span class="small">${fmtNum(t.month_kwh, 1)} kWh${t.month_cost != null ? ` · about $${t.month_cost.toFixed(2)}` : ""}</span></div>
    <div class="card">${sw.map((s) => `<div class="row power-row" style="--share:${Math.max(2, (s.month_kwh / sw[0].month_kwh) * 100).toFixed(1)}%">
      <span class="main"><span class="name">${esc(s.name)}</span><span class="power-bar" aria-hidden="true"></span><span class="sub wrap">${esc(sub(s))}</span></span>
      <span class="sub-value">${s.month_kwh.toFixed(1)} kWh${s.month_cost != null ? `<br><span class="muted small">$${s.month_cost.toFixed(2)}</span>` : ""}</span>
      ${s.device_id && !s.device_id.startsWith("leviton:") ? `<button class="pill small" data-watts="${esc(s.device_id)}" data-watts-name="${esc(s.name)}" data-watts-now="${s.watts_from === "entered" ? s.watts : ""}">${s.watts_from === "entered" ? "Edit W" : "Set W"}</button>` : ""}</div>`).join("")}</div>
    <p class="note">Leviton doesn't measure power. It multiplies the watts set for each switch by its time on and brightness. For true figures, tap Set W and enter the bulbs' total watts. Cost uses your average price over 24 hours, so lights used mostly in free hours cost less.${lv.error ? ` ${esc(lv.error)}` : ""}</p>
    ${vizSection("leviton", "By day", {
      chart: `<div class="card pad chart" data-c="leviton">${legend(stacks.map((s) => [s.name, s.color]))}</div>`,
      table: `<div class="table-wrap"><table class="viz-table"><thead><tr><th>Day</th><th>All (kWh)</th>${sw.map((s) => `<th>${esc(s.name)}</th>`).join("")}</tr></thead>
        <tbody>${(t.series || []).map((d) => `<tr><td>${esc(shortDay(d.day))}</td><td>${fmtNum(d.kwh, 2)}</td>${sw.map((s) => `<td>${fmtNum(s.series[d.day] || 0, 2)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`,
      draw: (sec) => columnChart(sec.querySelector('[data-c="leviton"]'), { days, unit: "kWh", digits: 2, label: "Leviton switches by day in kWh", stacks }),
    })}`;
}

// A light that was on around the clock on many of the days shown: worth a schedule. Six hours is an evening's use.
function levitonActions(lv) {
  return (lv?.switches || []).filter((s) => s.all_day >= 3 && s.all_day >= lv.days / 4).map((s) => ({
    level: "neutral", do: `Turn off ${s.name} on a schedule`, title: `It was on all day at full brightness on ${s.all_day} of ${lv.days} days.`,
    text: `That is ${fmtNum(s.month_kwh, 1)} kWh${s.month_cost != null ? `, about $${s.month_cost.toFixed(2)},` : ""} in ${lv.days} days. Six hours an evening would use a quarter as much on those days.`,
    usd: s.month_cost != null ? (s.all_day * s.watts * 18 / 1000) * (s.month_cost / s.month_kwh) * 30 / lv.days : 0,
    button: `<button class="pill primary" data-lev-sched>Open Schedules</button>`,
  }));
}
document.addEventListener("click", (e) => { if (e.target.closest("[data-lev-sched]")) goTo("schedules"); });

// Every Insights view reads the same way: the executive summary, then what to do (only what the data points to),
// then the evidence, folded.
const LEVEL_RANK = { serious: 3, warning: 2, neutral: 1, good: 0 };
function worstLevel(levels) { return levels.reduce((a, l) => (LEVEL_RANK[l] ?? 0) > (LEVEL_RANK[a] ?? 0) ? l : a, "good"); }
function sortActions(acts) { return acts.slice().sort((a, b) => (LEVEL_RANK[b.level] ?? 0) - (LEVEL_RANK[a.level] ?? 0) || (b.usd || 0) - (a.usd || 0)); }

function briefHtml({ level = "good", headline, sub, numbers = [], actions = [] }) {
  return `<div class="brief-wrap"><div class="brief brief-${level}">
      <div class="brief-head"><span class="status status-${level}" aria-hidden="true">${STATUS_ICON[level] || "i"}</span>
        <div class="main"><div class="brief-title">${esc(headline)}</div>${sub ? `<div class="sub wrap">${esc(sub)}</div>` : ""}</div></div>
      ${numbers.length ? `<div class="brief-nums">${numbers.map(([l, v, s]) => `<div><span class="tile-label">${esc(l)}</span><b>${v}</b>${s ? `<span class="tile-sub">${s}</span>` : ""}</div>`).join("")}</div>` : ""}
    </div>
    ${insightRange.end ? `<div class="section-title"><span>What to do</span></div>
    <div class="card"><div class="row"><span class="sub wrap">These are past dates. Suggestions come from the latest readings.</span></div></div></div>` : `<div class="section-title"><span>What to do</span>${actions.length ? `<span class="small">${actions.length}</span>` : ""}</div>
    ${actions.length ? `<div class="card">${actions.map((a, i) => `<div class="row act">
        <span class="act-n">${i + 1}</span>
        <div class="main"><span class="name">${esc(a.do)}</span>${a.title ? `<span class="sub wrap">${esc(a.title)}</span>` : ""}
          ${a.text || a.why_html ? `<details class="why"><summary>Why</summary>${a.why_html || `<p class="note">${esc(a.text)}</p>`}</details>` : ""}
          ${a.button ? `<div class="act-btns">${a.button}</div>` : ""}</div>
        ${a.usd ? `<span class="act-usd">saves ~$${Math.round(a.usd)}/mo</span>` : ""}</div>`).join("")}</div>`
      : `<div class="card"><div class="row"><span class="sub">Nothing to do. The readings don't point to any change.</span></div></div>`}</div>`}`;
}

function evidenceHtml(findings, parts) {
  return `<div class="section-title"><span>Evidence</span></div>
    ${findings.length ? `<div class="card">${findings.map((r) => `<details class="row ev-row"><summary><span class="status status-${r.level === "good" ? "neutral" : r.level}" aria-hidden="true">${STATUS_ICON[r.level === "good" ? "neutral" : r.level] || "i"}</span>
      <span class="name">${esc(r.title)}</span></summary><p class="note">${esc(r.text)}</p></details>`).join("")}</div>` : ""}
    ${parts.filter(Boolean).map(([title, html, open]) => html ? `<details class="ev" ${open ? "open" : ""}><summary>${esc(title)}</summary><div class="ev-body">${html}</div></details>` : "").join("")}`;
}

// ---------- try a schedule: what is being tried, its numbers before and after, Keep and Undo (hub/trials.py) ----------
let trialList = [];
async function loadTrials() { try { trialList = (await api("GET", "/api/trials")).trials; } catch { trialList = []; } }
const trialOpen = (kind) => trialList.filter((t) => t.kind === kind && (t.status === "running" || t.status === "kept"));
const TRIAL_STATUS = { running: "Trying", kept: "Kept", done: "Done", undone: "Undone", replaced: "Replaced" };

function trialNumbers(t) {
  const r = t.report || {};
  if (t.kind === "sprinkler") return `<div class="table-wrap"><table class="viz-table"><thead><tr><th>Zone</th><th>Ran</th><th>Gal/min</th><th>A week</th><th>Share</th></tr></thead><tbody>
    ${r.rows.map((z) => `<tr${z.zone === r.culprit ? ' class="hot"' : ""}><td>${esc(z.label)}</td><td>${esc(new Date(z.start).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" }))}</td>
      <td>${z.gpm != null ? fmtNum(z.gpm, 1) : z.status === "failed" ? `<span title="${esc(z.note || "")}">no reading</span>` : z.status === "ran" ? "waiting for the meter" : "planned"}</td>
      <td>${z.week_gal != null ? `${compact(z.week_gal)} gal` : "–"}</td><td>${z.share != null ? `${Math.round(z.share * 100)}%` : "–"}</td></tr>`).join("")}</tbody></table></div>`;
  const cell = (l, b, a) => `<tr><td>${l}</td><td>${b ?? "–"}</td><td>${a ?? "–"}</td></tr>`;
  const b = r.before, a = r.after;
  const rows = t.kind === "pool" ? [["A month", (x) => (x?.month != null ? money(x.month) : null)], ["A day", (x) => (x ? `${fmtNum(x.kwh, 1)} kWh` : null)],
      ["In paid hours", (x) => (x ? `${fmtNum(x.paid_kwh, 1)} kWh` : null)], ["Water moved a day", (x) => (x ? `${compact(x.gallons)} gal` : null)], ["Days counted", (x) => x?.days]]
    : [["Paid minutes per degree-day", (x) => (x ? fmtNum(x.min_per_dd, 1) : null)], ["Days counted", (x) => x?.days]];
  return `<div class="table-wrap"><table class="viz-table"><thead><tr><th></th><th>Before</th><th>Now</th></tr></thead><tbody>${rows.map(([l, f]) => cell(l, f(b), f(a))).join("")}
    ${r.skim_reached != null ? cell("Flow while skimming", null, `${r.skim_reached} of ${r.skim_gpm} GPM`) : ""}</tbody></table></div>`;
}

function trialTitle(t) {
  if (t.kind === "sprinkler") return `Testing each zone alone, ${t.minutes} minutes each`;
  if (t.kind === "pool") return (t.runs || []).map((x) => `${x.what === "skim" ? "Skim" : "Filter"} ${fmtNum(x.gpm)} GPM ${clock(x.start_min)}–${clock(x.end_min)}`).join(", ");
  return `${t.name}: ${t.side === "heat" ? "heat" : "cooling"} ${fmtNum(t.offset)} °F ${t.side === "heat" ? "lower" : "higher"}, ${clock(t.start_h * 60)}–${clock(t.end_h * 60)}`;
}

function trialNote(t) {
  const r = t.report || {};
  if (r.verdict) return r.verdict;
  if (t.kind === "sprinkler") return t.status === "running" && new Date(t.ends) > new Date()
    ? `One zone every 2 hours after midnight, over ${t.nights} night${t.nights > 1 ? "s" : ""}. A rain delay holds your programs until it ends; they aren't changed.`
    : r.waiting ? "Your programs are back on. Waiting for My Water Advisor to post the hours." : "The meter showed nothing extra in those hours. Check the Data check below.";
  return t.kind === "pool" ? "The comparison starts after two full days." : `${t.held ? "Active now. " : ""}The comparison starts after three days with ${t.side === "heat" ? "heating" : "cooling"} weather.`;
}

function trialsHtml(kind) {
  const open = trialOpen(kind), last = trialList.find((t) => t.kind === kind && t.status === "done");
  const show = open.length ? open : last ? [last] : [];
  if (!show.length) return "";
  return `<div class="section-title"><span>${open.length ? "Schedule being tried" : "Last zone test"}</span></div>
    ${show.map((t) => `<div class="card pad trial"><div class="trial-head"><b>${esc(trialTitle(t))}</b><span class="st-badge ok">${TRIAL_STATUS[t.status]}</span></div>
      <p class="note">Since ${esc(new Date(t.started).toLocaleDateString([], { month: "short", day: "numeric" }))}. ${esc(trialNote(t))}</p>
      ${trialNumbers(t)}
      ${t.status === "running" || t.status === "kept" ? `<div class="row-btns">${t.kind === "sprinkler" ? `<button class="pill" data-trial-undo="${t.id}" data-kind="${kind}">Stop the test</button>`
        : `${t.status === "running" ? `<button class="pill primary" data-trial-keep="${t.id}">Keep it</button>` : ""}<button class="pill" data-trial-undo="${t.id}" data-kind="${kind}">Undo</button>`}</div>` : ""}</div>`).join("")}`;
}

async function startTrial(btn, body, question, ok, done) {
  if (!await ask(question, { ok })) return;
  btn.disabled = true;
  try { const r = await api("POST", "/api/trials", body); toast(done(r)); await renderInsights(true); }
  catch (err) { toast(err.message); btn.disabled = false; }
}

document.addEventListener("click", async (e) => {
  const z = e.target.closest("[data-zone-test]");
  if (z) return startTrial(z, { kind: "sprinkler" }, "Run each zone alone for 10 minutes, one every 2 hours after midnight? A rain delay holds your own programs until the test ends, so the lawn only gets the test water.",
    "Start tonight", (r) => `Starts after midnight, over ${r.nights} night${r.nights > 1 ? "s" : ""}`);
  const h = e.target.closest("[data-hvac-try]");
  if (h) return startTrial(h, { kind: "hvac", device_id: h.dataset.hvacTry, side: h.dataset.side, offset: 2 }, `${h.dataset.do}, every day? The hub puts the previous setting back at the end of those hours.`, "Try it", () => "Set. It starts the next time those hours come round");
  const k = e.target.closest("[data-trial-keep]"), u = e.target.closest("[data-trial-undo]");
  const b = k || u;
  if (!b) return;
  b.disabled = true;
  try {
    if (k) await api("POST", `/api/trials/${k.dataset.trialKeep}/keep`);
    else if (u.dataset.kind === "pool") await api("POST", "/api/pool/plan/undo");
    else await api("POST", `/api/trials/${u.dataset.trialUndo}/undo`);
    toast(k ? "Kept. Undo stays available here" : "The previous schedule is back");
    await renderInsights(true);
  } catch (err) { toast(err.message); b.disabled = false; }
});
