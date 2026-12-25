"use strict";
// Now tab: what the house is using right now (devices, live), next to the meters (electricity, water, gas),
// which arrive late: each says how fresh it is.

let nowMeters = null;
let nowMetersAt = 0;
let nowRange = { days: 1, end: null };
RANGES.now = { get: () => nowRange, set: (r) => { nowRange = r; nowMetersAt = 0; renderNow({ live: () => state.tab === "now" }).catch((err) => toast(err.message)); } };

async function renderNow({ fetch = true, signal, live = () => true } = {}) {
  if (state.devices.length) drawNow(); else setView(skeleton(4));
  if (!fetch) return;
  const meters = Date.now() - nowMetersAt > 300000 || !nowMeters;
  await Promise.all([
    loadDevices({ signal }),
    // a slower answer for dates that aren't chosen any more is dropped
    meters ? ((asked) => api("GET", `/api/now?${rangeQuery(asked)}`, undefined, { signal }).then((m) => { if (asked === nowRange) { nowMeters = m; nowMetersAt = Date.now(); } }))(nowRange) : null,
  ]);
  if (live()) drawNow();
}

// Keep it current while it's on screen: devices every 15 s, the meters every 5 minutes.
setInterval(() => {
  if (state.tab !== "now" || document.hidden || !state.signedIn) return;
  renderNow({ fetch: true, live: () => state.tab === "now" }).catch(() => {});
}, 15000);

const fmtW = (w) => w >= 1000 ? `${(w / 1000).toFixed(w >= 10000 ? 0 : 1)} kW` : `${Math.round(w)} W`;
const fmtMin = (m) => m >= 60 ? `${Math.floor(m / 60)} h ${m % 60 ? `${m % 60} min` : ""}`.trim() : `${m} min`;
const hourLabel = (t) => new Date(`${t.length === 13 ? `${t}:00` : t}`).toLocaleTimeString([], { hour: "numeric" });
const throughLabel = (t) => new Date(t.length === 13 ? `${t}:00` : t).toLocaleTimeString([], { hour: "numeric", minute: t.length > 13 ? "2-digit" : undefined });

// Small bar chart: one bar per point, labels under the first, middle and last.
function bars(points, { color, unit, digits = 1, label, fmt = (t) => t }) {
  if (!points.length) return "";
  const max = Math.max(...points.map((p) => p.v), 0.0001);
  const W = 300, H = 90, gap = points.length > 60 ? 1 : 2, bw = Math.min((W - gap * (points.length - 1)) / points.length, 40);
  const marks = [...new Set([0, Math.floor(points.length / 2), points.length - 1])];
  return `<svg class="viz now-bars" viewBox="0 0 ${W} ${H + 16}" role="img" aria-label="${esc(label)}">
    ${points.map((p, i) => {
      const h = Math.max((p.v / max) * H, p.v > 0 ? 2 : 0);
      return `<rect x="${(i * (bw + gap)).toFixed(1)}" y="${(H - h).toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="2" fill="${color}">
        <title>${esc(fmt(p.t))}: ${p.v.toFixed(digits)} ${unit}</title></rect>`;
    }).join("")}
    ${marks.map((i) => `<text class="viz-axis" x="${(i * (bw + gap) + bw / 2).toFixed(1)}" y="${H + 13}" text-anchor="${i === 0 ? "start" : i === points.length - 1 ? "end" : "middle"}">${esc(fmt(points[i].t))}</text>`).join("")}
  </svg>`;
}

function drawNow() {
  const css = getComputedStyle(document.documentElement);
  const C = { el: css.getPropertyValue("--viz-4").trim(), water: css.getPropertyValue("--viz-1").trim(), gas: css.getPropertyValue("--viz-2").trim(), heat: "#e8642a", cool: "#2a78d6" };
  const devs = state.devices.filter((d) => d.online);
  const m = nowMeters || {};

  // live: power
  const drawing = devs.filter((d) => d.watts > 0 && isActive(d)).sort((a, b) => b.watts - a.watts);
  const total = drawing.reduce((s, d) => s + d.watts, 0);
  // live: heating and cooling
  const th = devs.filter((d) => d.kind === "thermostat" && d.thermostat);
  const today = Object.fromEntries((m.hvac_today || []).map((x) => [x.device_id, x]));
  const running = th.filter((d) => ["HEATING", "COOLING"].includes(d.thermostat.hvac));
  // live: water users
  const sprinklers = devs.filter((d) => d.kind === "sprinkler");
  const watering = sprinklers.filter((d) => d.on);
  const pool = devs.filter((d) => d.kind === "pool");

  const tiles = [
    { label: "Using now", value: total ? fmtW(total) : "–", sub: `${drawing.length} device${drawing.length === 1 ? "" : "s"} reporting`, live: total > 0 },
    { label: "Heating and cooling", value: running.length ? (running.some((d) => d.thermostat.hvac === "HEATING") ? "Heating" : "Cooling") : th.length ? "Idle" : "–",
      sub: running.length ? running.map((d) => d.name).join(", ") : `${th.length} thermostat${th.length === 1 ? "" : "s"}`, live: running.length > 0, cls: running.some((d) => d.thermostat.hvac === "COOLING") ? "cool" : "heat" },
    { label: "Sprinklers", value: watering.length ? "Watering" : sprinklers.length ? "Idle" : "–", sub: watering.length ? watering.map((d) => d.media || d.name).join(", ") : (sprinklers[0]?.media || ""), live: watering.length > 0, cls: "water" },
  ];
  if (pool.length) tiles.push({ label: "Pool pump", value: pool.some((d) => d.on) ? "Running" : "Off", sub: pool.map((d) => d.media || "").filter(Boolean).join(", "), live: pool.some((d) => d.on) });

  const meter = (title, data, html, note) => `
    <div class="card pad meter">
      <div class="meter-head"><span class="name">${title}</span>${data}</div>${html}
      <p class="note">${note}</p></div>`;
  const el = m.electricity, wa = m.water, gas = m.gas;

  setView(`
    <div class="section-title"><span>Live</span><span class="small live-tag"><span class="live-dot pulse"></span> updates every 15 s</span></div>
    <div class="now-tiles">${tiles.map((t) => `
      <div class="now-tile ${t.live ? `live ${t.cls || ""}` : ""}"><span class="g-label">${esc(t.label)}</span>
        <span class="g-value">${esc(t.value)}</span><span class="g-sub">${esc(t.sub || "")}</span></div>`).join("")}</div>

    ${th.length ? `<div class="section-title"><span>Thermostats</span></div>
    <div class="card">${th.map((d) => {
      const t = d.thermostat, x = today[d.id] || {};
      const doing = t.hvac === "HEATING" ? "heat" : t.hvac === "COOLING" ? "cool" : "";
      const set = t.mode === "COOL" ? t.cool : t.mode === "HEAT" ? t.heat : null;
      return `<button class="row" data-open="${esc(d.id)}">
        <span class="hvac-badge ${doing}" aria-hidden="true">${t.current != null ? Math.round(t.current) + "°" : "–"}</span>
        <span class="main"><span class="name">${esc(d.name)}</span>
          <span class="sub">${doing ? (doing === "heat" ? "Heating" : "Cooling") : t.mode === "OFF" ? "Off" : "Idle"}${set != null ? ` · set to ${Math.round(set)}°` : ""}${t.humidity != null ? ` · ${Math.round(t.humidity)}% humidity` : ""}</span></span>
        <span class="sub-value">${x.heat_min || x.cool_min ? `${x.heat_min ? `${fmtMin(x.heat_min)} heat` : ""}${x.heat_min && x.cool_min ? " · " : ""}${x.cool_min ? `${fmtMin(x.cool_min)} cool` : ""} today` : ""}</span></button>`;
    }).join("")}</div>` : ""}

    ${watering.length ? `<div class="section-title"><span>Watering</span></div>
    <div class="card">${watering.map((d) => `<div class="row"><span class="hvac-badge water" aria-hidden="true">${icon("sprinkler")}</span>
      <div class="main"><span class="name">${esc(d.name)}</span><span class="sub">${esc(d.media || "Running")}</span></div>
      <button class="pill small danger" data-stop="${esc(d.id)}">Stop</button></div>`).join("")}</div>` : ""}

    <div class="section-title"><span>Power by device</span><span class="small">${total ? fmtW(total) : ""}</span></div>
    <div class="card">${drawing.length ? drawing.slice(0, 12).map((d) => `
      <button class="row power-row" data-open="${esc(d.id)}" style="--share:${Math.max(2, (d.watts / drawing[0].watts) * 100).toFixed(1)}%">
        <span class="tile-icon small">${deviceIcon(d)}</span>
        <span class="main"><span class="name">${esc(d.name)}</span><span class="power-bar" aria-hidden="true"></span></span>
        <span class="sub-value">${fmtW(d.watts)}</span></button>`).join("")
      : `<div class="row"><span class="sub wrap">No device is reporting its power right now. Plugs with energy monitoring, and switches that report watts, show here.</span></div>`}</div>

${levitonNow(m.leviton, C)}
    <div class="section-title"><span>Meters</span></div>
    ${rangeBar("now")}
    ${m.range ? metersBetween(m, C, meter) : ""}
    ${m.range ? "" : `<div class="meters">
    ${el ? meter("Electricity", `<span class="meter-val">${el.total} kWh</span>`,
        bars(el.hours, { color: C.el, unit: "kWh", digits: 2, label: "Electricity by hour", fmt: hourLabel }),
        `Smart Meter Texas, 24 hours through ${esc(throughLabel(el.through))} ${esc(el.label)}. It posts about a day late.${el.peak_kw ? ` Peak ${el.peak_kw} kW at ${esc(throughLabel(el.peak_at))}.` : ""}`)
      : ""}
    ${wa ? meter("Water", `<span class="meter-val">${wa.total} gal</span>`,
        bars(wa.hours, { color: C.water, unit: "gal", digits: 0, label: "Water by hour", fmt: hourLabel }),
        `My Water Advisor, 24 hours through ${esc(throughLabel(wa.through))} ${esc(wa.label)}. Hourly, a few hours behind.`)
      : ""}
    ${gas?.days?.length ? meter("Gas", `<span class="meter-val">${gas.days[gas.days.length - 1].v} CCF</span>`,
        bars(gas.days, { color: C.gas, unit: "CCF", digits: 1, label: "Gas by day", fmt: (t) => new Date(`${t}T12:00`).toLocaleDateString([], { month: "short", day: "numeric" }) }),
        `Atmos Energy, daily through ${esc(new Date(`${gas.through}T12:00`).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" }))}. Gas comes once a day.`)
      : ""}
    </div>
    ${!el && !wa && !gas ? `<p class="empty">Connect Smart Meter Texas, McKinney water or Atmos Energy (More → Utilities) to see the meters here.</p>` : ""}`}
  `);
}

// The meters for chosen dates: by hour for one day, by day for more.
function metersBetween(m, C, meter) {
  const one = m.range.days === 1;
  const day = (t) => new Date(`${t}T12:00`).toLocaleDateString([], { month: "short", day: "numeric" });
  const at = one ? hourLabel : day;
  const avg = (total, n, digits) => one || !n ? "" : ` ${(total / n).toFixed(digits)} a day over ${n} day${n > 1 ? "s" : ""}.`;
  const late = (t) => t.slice(0, 10) < m.range.last ? ` Readings stop at ${day(t.slice(0, 10))}.` : "";
  const el = m.electricity, wa = m.water, gas = m.gas, sw = m.switches;
  const hv = (m.hvac || []).filter((x) => x.heat_min || x.cool_min);
  const html = [
    el && meter("Electricity", `<span class="meter-val">${el.total} kWh</span>`, bars(el.hours, { color: C.el, unit: "kWh", digits: one ? 2 : 1, label: "Electricity", fmt: at }),
      `Smart Meter Texas.${avg(el.total, el.hours.length, 1)} Peak ${el.peak_kw} kW at ${esc(new Date(el.peak_at).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }))}.${late(el.through)}`),
    wa && meter("Water", `<span class="meter-val">${wa.total.toLocaleString()} gal</span>`, bars(wa.hours, { color: C.water, unit: "gal", digits: 0, label: "Water", fmt: at }),
      `My Water Advisor.${avg(wa.total, wa.hours.length, 0)}${late(wa.through)}`),
    gas && meter("Gas", `<span class="meter-val">${gas.total} CCF</span>`, one ? "" : bars(gas.days, { color: C.gas, unit: "CCF", digits: 1, label: "Gas by day", fmt: day }),
      `Atmos Energy.${avg(gas.total, gas.days.length, 1)}${late(gas.through)}`),
    sw && meter("Lights and switches", `<span class="meter-val">${sw.total} kWh</span>`, one ? "" : bars(sw.days, { color: C.el, unit: "kWh", digits: 2, label: "Leviton switches by day", fmt: day }),
      `My Leviton.${avg(sw.total, sw.days.length, 2)}`),
    hv.length && `<div class="card pad meter"><div class="meter-head"><span class="name">Heating and cooling</span></div>
      ${hv.map((x) => `<div class="row"><span class="main"><span class="name small">${esc(x.name)}</span></span>
        <span class="sub-value">${[x.heat_min && `${fmtMin(x.heat_min)} heat`, x.cool_min && `${fmtMin(x.cool_min)} cool`].filter(Boolean).join(" · ")}</span></div>`).join("")}</div>`,
  ].filter(Boolean);
  return html.length ? `<div class="meters">${html.join("")}</div>` : `<p class="empty">No readings for these dates. Electricity and gas arrive about a day late.</p>`;
}

// Leviton switches and dimmers: today's kWh from the My Leviton cloud, by hour and by switch.
function levitonNow(lv, C) {
  if (!lv) return "";
  const t = lv.total || {}, on = (lv.switches || []).filter((s) => s.today_kwh > 0);
  const hours = (t.hours || []).map(([h, v]) => ({ t: `${String(h).padStart(2, "0")}:00`, v }));
  const top = on.length ? Math.max(...on.map((s) => s.today_kwh)) : 1;
  return `<div class="section-title"><span>Lights and switches today</span><span class="small">${t.today_kwh != null ? `${t.today_kwh.toFixed(2)} kWh` : ""}</span></div>
    <div class="card pad meter">
      ${hours.length ? bars(hours, { color: C.el, unit: "kWh", digits: 2, label: "Leviton switches by hour", fmt: (x) => new Date(`2000-01-01T${x}`).toLocaleTimeString([], { hour: "numeric" }) }) : ""}
      <p class="note">From My Leviton${lv.error ? ` · ${esc(lv.error)}` : ""}. This week ${(t.week_kwh ?? 0).toFixed(1)} kWh, last 30 days ${(t.month_kwh ?? 0).toFixed(1)} kWh${t.month_cost != null ? ` (about $${t.month_cost.toFixed(2)})` : ""}.</p></div>
    ${on.length ? `<div class="card">${on.slice(0, 12).map((s) => `
      <div class="row power-row" role="button" tabindex="0" ${s.device_id && !s.device_id.startsWith("leviton:") ? `data-open="${esc(s.device_id)}"` : ""} style="--share:${Math.max(2, (s.today_kwh / top) * 100).toFixed(1)}%">
        <span class="tile-icon small">${icon("light")}</span>
        <span class="main"><span class="name">${esc(s.name)}</span><span class="power-bar" aria-hidden="true"></span></span>
        <span class="sub-value">${s.today_kwh.toFixed(2)} kWh</span></div>`).join("")}</div>` : ""}`;
}
