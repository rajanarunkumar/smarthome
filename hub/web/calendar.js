"use strict";
// The Schedules tab as a calendar: a week or a day, with what turns on and off drawn as one block from start to end.

const DAY_MIN = 1440;
const calToday = () => (new Date().getDay() + 6) % 7;             // Monday = 0, as in DAYS
const calWide = () => matchMedia("(min-width: 1024px)").matches;
const calUi = { day: calToday(), color: localStorage.getItem("sched-color") || "kind", scroll: null, blocks: [], dragged: 0 };
const toMin = (hhmm) => Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3, 5));
const toClock = (m) => `${String(Math.floor(m / 60) % 24).padStart(2, "0")}:${String(Math.round(m % 60)).padStart(2, "0")}`;
const onCalendar = (s) => Boolean(s.at && s.days.length);

// ---------- colors: eight fixed ones, given out in a fixed order so a filter never repaints anything ----------
function calColorKey(s) {
  if (calUi.color === "app") return schedSource(s);
  if (calUi.color === "room") return state.rooms.find((r) => r.id === schedDevices(s)[0]?.room_id)?.name || "No room";
  return schedKind(s);
}
function calColors() {
  if (calUi.color === "kind") return Object.fromEntries(SCHED_KINDS.map(([k], i) => [k, k === "other" ? 0 : i + 1]));
  const keys = [...new Set(state.schedules.map(calColorKey))].filter((k) => k !== "No room").sort();
  return Object.fromEntries(keys.map((k, i) => [k, i < 8 ? i + 1 : 0]));
}

// ---------- from schedules to blocks ----------
// A schedule that turns something on, and the next one that turns the same thing off, are one block.
function calSpans(list) {
  const spans = [], by = new Map();
  for (const s of list.filter(onCalendar)) {
    const first = toMin(s.at), long = s.until ? (toMin(s.until) - first + DAY_MIN) % DAY_MIN : 0;
    for (const d of s.days) {
      for (const m of [first, ...(s.also || []).map(toMin)]) {
        const at = DAYS.indexOf(d) * DAY_MIN + m;
        if (long || !s.action) { spans.push({ from: at, to: at + long, list: [s] }); continue; }
        const key = `${s.enabled}|${[...(s.device_ids.length ? s.device_ids : s.device_names)].sort().join()}`;
        by.set(key, [...(by.get(key) || []), { at, s, on: s.action.on && s.action.position !== 0 }]);
      }
    }
  }
  const week = 7 * DAY_MIN;
  for (const evs of by.values()) {
    evs.sort((a, b) => a.at - b.at);
    const used = new Set();
    evs.forEach((e, i) => {
      if (!e.on) return;
      const n = evs[(i + 1) % evs.length], gap = (n.at - e.at + week) % week;
      if (n === e || !gap || gap >= DAY_MIN) { spans.push({ from: e.at, to: e.at, list: [e.s] }); return; }
      if (!n.on) used.add(n);
      spans.push({ from: e.at, to: e.at + gap, list: n.on ? [e.s] : [e.s, n.s] });
    });
    for (const e of evs) if (!e.on && !used.has(e)) spans.push({ from: e.at, to: e.at, list: [e.s] });
  }
  return spans;
}

// One day's pieces: cut at midnight, and things of one color that do the same at the same time are one block.
function calDay(spans, day) {
  const start = day * DAY_MIN, end = start + DAY_MIN, week = 7 * DAY_MIN, out = new Map();
  for (const sp of spans) {
    for (const shift of [0, -week]) {
      const from = sp.from + shift, to = sp.to + shift;
      if (from >= end || (to <= start && from < start)) continue;
      const a = Math.max(from, start) - start, b = Math.min(to, end) - start, s = sp.list[0];
      const key = [a, b, from < start, to > end, sp.list.length, s.enabled, calColorKey(s), schedAction(s)].join("|");
      const block = out.get(key) || { a, b, before: from < start, after: to > end, spans: [] };
      block.spans.push(sp.list);
      out.set(key, block);
    }
  }
  return [...out.values()].sort((x, y) => x.a - y.a || y.b - x.b);
}

// Side by side where they overlap; what doesn't fit is gathered in a "+3" block.
function calLanes(blocks, tall, max) {
  const out = [];
  let cluster = [], until = -1;
  const flush = () => {
    if (!cluster.length) return;
    const ends = [];
    for (const b of cluster) {
      let lane = ends.findIndex((e) => e <= b.a);
      if (lane < 0) lane = ends.length;
      ends[lane] = Math.max(b.b, b.a + tall);
      b.lane = lane;
    }
    const lanes = Math.min(ends.length, max);
    let more = null;
    for (const b of cluster) {
      b.lanes = lanes;
      if (ends.length <= max || b.lane < max - 1) { out.push(b); continue; }
      if (more && b.a < more.a + tall) { more.spans.push(...b.spans); more.n += b.spans.length; }
      else out.push(more = { a: b.a, b: b.a, lane: max - 1, lanes, spans: [...b.spans], n: b.spans.length });
    }
    cluster = [];
  };
  for (const b of blocks) {
    if (b.a >= until) { flush(); until = -1; }
    cluster.push(b);
    until = Math.max(until, b.b, b.a + tall);
  }
  flush();
  return out;
}

// What runs for hours is a slim rail down the left side, so it doesn't squeeze the rest.
const RAIL_MIN = 180;
function calRails(blocks) {
  const ends = [];
  for (const b of blocks) {
    let lane = ends.findIndex((e) => e <= b.a);
    if (lane < 0) lane = ends.length;
    ends[lane] = b.b; b.rail = lane;
  }
  return ends.length;
}

const calMovable = (b) => !b.n && !b.before && !b.after && b.spans.flat().every((s) => s.trigger?.type === "time" && s.edit.includes("time") && !(s.also || []).length);

function calBlockHtml(b, day, colors, hour, left = 0) {
  const i = calUi.blocks.push({ ...b, day }) - 1, s = b.spans[0][0], tall = Math.max((b.b - b.a) * hour / 60, 25);
  const top = Math.min(b.a * hour / 60, 24 * hour - 25), box = `top:${top}px;height:${tall - 2}px;${b.rail != null ? `left:calc(${b.rail} * var(--rail));width:calc(var(--rail) - 2px)`
    : `left:calc(${left} * var(--rail) + (100% - ${left} * var(--rail)) * ${b.lane / b.lanes});width:calc((100% - ${left} * var(--rail)) / ${b.lanes} - 2px)`}`;
  if (b.n) return `<button class="cal-b more" data-cal-b="${i}" style="${box}" aria-label="${b.n} more around ${esc(fmtTime(toClock(b.a)))}"><b>+${b.n}</b></button>`;
  const names = [...new Set(b.spans.map((l) => schedName(l[0])))], title = names.length > 2 ? `${names[0]} +${names.length - 1}` : names.join(", ");
  const span = b.b > b.a, when = `${b.before ? "until " : fmtTime(toClock(b.a))}${span && !b.after ? `${b.before ? "" : " – "}${fmtTime(toClock(b.b))}` : b.after ? " – overnight" : ""}`;
  const does = b.spans[0].length > 1 ? (schedKind(s) === "blinds" ? "Open" : "On") : schedAction(s);
  const sun = b.spans.flat().some((x) => x.trigger && x.trigger.type !== "time");
  const label = `${title}, ${does}, ${when}, ${DAY_LABEL[DAYS[day]]}${s.enabled ? "" : ", off"}`;
  return `<button class="cal-b c${colors[calColorKey(s)] || 0} ${span ? "span" : ""} ${b.rail != null ? "rail" : ""} ${s.enabled ? "" : "off"} ${b.before ? "before" : ""} ${b.after ? "after" : ""} ${calMovable(b) ? "movable" : ""}"
    data-cal-b="${i}" style="${box}" aria-label="${esc(label)}" title="${esc(label)}">
    <span class="cal-t">${icon(SCHED_KINDS.find(([k]) => k === schedKind(s))[2])}<b>${esc(title)}</b></span>
    ${b.rail != null ? "" : tall >= 40 ? `<span class="cal-s">${sun ? "☀ " : ""}${esc(when)}</span>` : ""}${b.rail == null && tall >= 58 ? `<span class="cal-s">${esc(does)}</span>` : ""}</button>`;
}

function calColHtml(blocks, day, colors, hour, tall, max) {
  const long = blocks.filter((b) => b.b - b.a >= RAIL_MIN), rails = calRails(long);
  return [...long, ...calLanes(blocks.filter((b) => b.b - b.a < RAIL_MIN), tall, max)].map((b) => calBlockHtml(b, day, colors, hour, rails)).join("");
}

// ---------- the calendar ----------
function calendarHtml(list, week) {
  const hour = week ? 42 : 48, spans = calSpans(list), colors = calColors(), sun = state.scheduleInfo?.sun || {}, today = calToday(), wide = calWide();
  const days = week ? DAYS.map((_, i) => i) : [calUi.day], tall = 27 * 60 / hour, max = week ? 2 : wide ? 8 : 3;
  const per = DAYS.map((_, i) => calDay(spans, i));
  calUi.blocks = []; calUi.hour = hour;
  const dots = (i) => [...new Set(per[i].map((b) => colors[calColorKey(b.spans[0][0])] || 0))].slice(0, 4).map((c) => `<i class="c${c}"></i>`).join("");
  const head = DAYS.map((d, i) => `<button class="cal-day ${i === today ? "today" : ""} ${!week && i === calUi.day ? "on" : ""}" data-cal-day="${i}" ${week ? "" : `aria-pressed="${i === calUi.day}"`}
    aria-label="${DAY_LABEL[d]}${i === today ? ", today" : ""}, ${per[i].length} schedules"><span>${DAY_LABEL[d]}</span>${week && wide ? "" : `<em>${dots(i)}</em>`}</button>`).join("");
  const pct = (t) => (toMin(t) / DAY_MIN * 100).toFixed(2);
  const sky = sun.sunrise && sun.sunset ? `--rise:${pct(sun.sunrise)}%;--set:${pct(sun.sunset)}%` : "";
  const near = (h) => ["sunrise", "sunset"].some((k) => sun[k] && Math.abs(toMin(sun[k]) - h * 60) < 22);
  const gutter = Array.from({ length: 23 }, (_, i) => i + 1).filter((h) => !near(h)).map((h) => `<span style="top:${h * hour}px">${esc(new Date(2000, 0, 1, h).toLocaleTimeString([], { hour: "numeric" }))}</span>`).join("")
    + ["sunrise", "sunset"].filter((k) => sun[k]).map((k) => `<span class="cal-sun" title="${k === "sunrise" ? "Sunrise" : "Sunset"}" style="top:${toMin(sun[k]) * hour / 60}px">${k === "sunrise" ? "☀" : "☾"} ${esc(fmtTime(sun[k]).replace(/\s?[AP]M/i, ""))}</span>`).join("");
  const now = new Date(), nowTop = (now.getHours() * 60 + now.getMinutes()) * hour / 60;
  return `<div class="cal ${week ? "week" : "day"} ${sky ? "sky" : ""}" style="--h:${hour}px;${sky}">
    ${week ? "" : `<div class="cal-strip">${head}</div>`}
    <div class="cal-scroll" tabindex="0" role="region" aria-label="${week ? "Week" : DAY_LABEL[DAYS[calUi.day]]}">
      ${week ? `<div class="cal-head"><span></span>${head}</div>` : ""}
      <div class="cal-grid" style="height:${24 * hour}px"><div class="cal-hours">${gutter}</div>
        ${days.map((d) => `<div class="cal-col ${d === today ? "today" : ""}" data-cal-col="${d}">${calColHtml(per[d], d, colors, hour, tall, max)}
          ${d === today ? `<span class="cal-now" style="top:${nowTop}px"></span>` : ""}</div>`).join("")}</div></div></div>`;
}

// What the colors mean. By type, the filter buttons above the calendar already say it.
function calLegend() {
  if (calUi.color === "kind") return "";
  const colors = calColors();
  return `<div class="cal-legend">${Object.entries(colors).filter(([, c]) => c).map(([k, c]) => `<span><i class="c${c}"></i>${esc(k)}</span>`).join("")}${Object.values(colors).includes(0) || state.schedules.some((s) => !(calColorKey(s) in colors)) ? `<span><i class="c0"></i>Other</span>` : ""}</div>`;
}

// After drawing: keep the place, or start a little before now.
function calPlace() {
  const box = $(".cal-scroll", view);
  if (!box) return;
  const now = new Date();
  box.scrollTop = calUi.scroll ?? Math.max(0, (now.getHours() - 2) * calUi.hour);
  box.addEventListener("scroll", () => { calUi.scroll = box.scrollTop; }, { passive: true });
}
setInterval(() => {
  const line = $(".cal-now", view), now = new Date();
  if (line) line.style.top = `${(now.getHours() * 60 + now.getMinutes()) * calUi.hour / 60}px`;
}, 60000);

function openCalBlock(b) {
  const list = [...new Set(b.spans.flat())].sort((x, y) => x.at.localeCompare(y.at));
  if (list.length === 1) return openSchedule(list[0]);
  const names = [...new Set(list.map(schedName))];
  openSheet(names.length === 1 ? names[0] : `${list.length} schedules`, `<div class="card">${list.map((s, i) => `<button class="row cal-row" data-one="${i}"><span class="main"><span class="name small">${esc(fmtTime(s.at))} · ${esc(schedAction(s))}</span>
    <span class="sub wrap">${esc([names.length > 1 ? schedName(s) : "", schedDays(s), schedSource(s), s.enabled ? "" : "Off"].filter(Boolean).join(" · "))}</span></span>${icon("chevron", "ic chev")}</button>`).join("")}</div>`);
  sheet.querySelectorAll("[data-one]").forEach((x) => x.addEventListener("click", () => openSchedule(list[Number(x.dataset.one)])));
}

view.addEventListener("click", (e) => {
  if (state.tab !== "schedules" || Date.now() - calUi.dragged < 400) return;
  const block = e.target.closest("[data-cal-b]"), day = e.target.closest("[data-cal-day]"), col = e.target.closest("[data-cal-col]");
  if (block) return openCalBlock(calUi.blocks[Number(block.dataset.calB)]);
  if (day) {
    calUi.day = Number(day.dataset.calDay);
    if (schedUi.view === "week") schedSetView("day"); else renderSchedules();
  } else if (col) {                       // an empty spot: a new schedule there
    const m = Math.min(DAY_MIN - 30, Math.floor((e.clientY - col.getBoundingClientRect().top) / calUi.hour * 2) * 30);
    openScheduleEditor(null, { kind: schedPickKind(), at: toClock(m), days: [DAYS[Number(col.dataset.calCol)]] });
  }
});

// ---------- drag to another time (mouse only: on a phone the same gesture scrolls) ----------
view.addEventListener("pointerdown", (e) => {
  const el = e.pointerType === "mouse" && e.button === 0 && e.target.closest(".cal-b.movable");
  if (!el) return;
  const b = calUi.blocks[Number(el.dataset.calB)], from = e.clientY, top = parseFloat(el.style.top), hour = calUi.hour;
  let by = 0, tip = null;
  const move = (ev) => {
    if (!tip && Math.abs(ev.clientY - from) < 5) return;
    if (!tip) { tip = document.createElement("span"); tip.className = "cal-tip"; el.append(tip); el.classList.add("dragging"); }
    by = Math.max(-b.a, Math.min(DAY_MIN - 1 - Math.max(b.b, b.a), Math.round((ev.clientY - from) / hour * 4) * 15));
    el.style.top = `${top + by * hour / 60}px`;
    tip.textContent = fmtTime(toClock(b.a + by));
  };
  const done = async (ev) => {
    removeEventListener("pointermove", move); removeEventListener("pointerup", done); removeEventListener("pointercancel", done);
    if (!tip) return;
    calUi.dragged = Date.now();
    tip.remove(); el.classList.remove("dragging");
    const list = [...new Set(b.spans.flat())];
    const back = () => { el.style.top = `${top}px`; };
    if (!by || ev.type === "pointercancel") return back();
    const days = [...new Set(list.map(schedDays))].join("; ");
    if (!(await ask(`Move ${[...new Set(list.map(schedName))].join(", ")} to ${fmtTime(toClock(b.a + by))}?\n\nThis changes ${list.length > 1 ? `${list.length} schedules` : "the schedule"} on all days it runs: ${days}.`, { ok: "Move" }))) return back();
    moveSchedules(list, by);
  };
  addEventListener("pointermove", move); addEventListener("pointerup", done); addEventListener("pointercancel", done);
});

async function moveSchedules(list, by, undone = false) {
  const moved = [];
  let failed = null;
  for (const s of list) {
    const time = toClock(toMin(s.trigger.time) + by);
    try {
      await api("PUT", `/api/schedules/${encodeURIComponent(s.id)}`, { name: s.name.slice(0, 32), device_ids: s.device_ids, action: s.action || { on: true }, trigger: { type: "time", time }, days: s.days, enabled: s.enabled }, { timeout: 30000 });
      moved.push({ ...s, trigger: { ...s.trigger, time } });
    } catch (err) { failed = `${schedName(s)} wasn't moved: ${err.message}`; break; }
  }
  await render(true);
  if (failed) toast(moved.length ? `${moved.length} moved. ${failed}` : failed);
  else if (undone) toast("Moved back");
  else toastUndo("Moved", () => moveSchedules(moved, -by, true));
}
