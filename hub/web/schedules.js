"use strict";
// Every schedule in the house, wherever it is kept: a calendar (calendar.js) or a list by time, room or app; changed here when that's possible.

const SCHED_KINDS = [["blinds", "Blinds", "blind"], ["lights", "Lights", "light"], ["plugs", "Plugs", "plug"], ["speakers", "Speakers and TV", "speaker"],
  ["climate", "Heating and cooling", "thermostat"], ["water", "Sprinklers", "sprinkler"], ["pool", "Pool", "pool"], ["other", "Other", "list"]];
const schedUi = { view: localStorage.getItem("sched-look") || (matchMedia("(min-width: 1024px)").matches ? "week" : "day"), by: localStorage.getItem("sched-view") || "time", kind: "all" };
function schedSetView(v) { schedUi.view = v; localStorage.setItem("sched-look", v); renderSchedules(); }
const schedPickKind = () => (["blinds", "lights", "plugs", "speakers"].includes(schedUi.kind) ? schedUi.kind : null);
const schedDev = (id) => state.devices.find((d) => d.id === id);
const schedDevices = (s) => s.device_ids.map(schedDev).filter(Boolean);

function schedKind(s) {
  if (s.brand === "rainbird") return "water";
  if (s.brand === "pentair") return "pool";
  if (s.brand === "lennox") return "climate";
  if (s.brand === "hue") return "lights";
  if (s.brand === "sonos") return "speakers";
  const k = schedDevices(s)[0]?.kind;
  if (k === "blind") return "blinds";
  if (k === "light" || k === "dimmer") return "lights";
  if (k === "speaker" || k === "tv") return "speakers";
  if (k === "thermostat") return "climate";
  if (k === "pool") return "pool";
  return k === "plug" || s.brand === "kasa" ? "plugs" : "other";
}

function schedAction(s) {
  if (!s.action) return s.summary || "";
  if (schedKind(s) === "blinds" && s.action.position == null) return s.action.on ? "Open" : "Close";
  return fmtAction(s.action);
}
const schedDays = (s) => (s.days.length ? fmtDays(s.days) : "");
const schedName = (s) => s.device_names.join(", ") || s.name;
const schedSource = (s) => (s.brand === "hub" || s.id.startsWith("water:hub") ? "This hub" : s.runs_on);

function schedNext(s) {
  if (!s.next_run) return "";
  const at = new Date(s.next_run), today = new Date();
  const days = Math.round((new Date(at.getFullYear(), at.getMonth(), at.getDate()) - new Date(today.getFullYear(), today.getMonth(), today.getDate())) / 864e5);
  const time = at.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return days === 0 ? `today at ${time}` : days === 1 ? `tomorrow at ${time}` : `${at.toLocaleDateString([], { weekday: "long" })} at ${time}`;
}

function schedRow(s) {
  const sun = s.trigger && s.trigger.type !== "time";
  return `<div class="row sched ${s.enabled ? "" : "off"}">
    <button class="main" data-sched="${esc(s.id)}">
      <span class="when"><b>${s.at ? esc(fmtTime(s.at)) : "–"}</b>${sun ? `<i>${esc(fmtTrigger(s.trigger))}</i>` : ""}</span>
      <span class="what"><span class="name">${esc(schedName(s))}</span>
        <span class="sub wrap">${esc([schedAction(s), schedDays(s)].filter(Boolean).join(" · "))}</span>
        <span class="sub">${esc(schedSource(s))}</span></span></button>
    ${s.can_toggle ? `<label class="switch" aria-label="${esc(schedName(s))} on or off"><input type="checkbox" data-toggle-sched="${esc(s.id)}" ${s.enabled ? "checked" : ""}><span></span></label>`
      : `<span class="sub">${s.enabled ? "On" : "Off"}</span>`}</div>`;
}

const DAY_PARTS = [["Night", 0, 5], ["Morning", 5, 12], ["Afternoon", 12, 17], ["Evening", 17, 24]];
function schedSections(list) {
  if (schedUi.by === "time") {
    const hour = (s) => Number(s.at.slice(0, 2));
    return [...DAY_PARTS.map(([t, a, b]) => [t, list.filter((s) => s.at && hour(s) >= a && hour(s) < b)]), ["No set time", list.filter((s) => !s.at)]];
  }
  const by = new Map();
  for (const s of list) {
    const rooms = schedUi.by === "app" ? [schedSource(s)]
      : [...new Set(schedDevices(s).map((d) => state.rooms.find((r) => r.id === d.room_id)?.name || "No room"))];
    for (const r of rooms.length ? rooms : ["No room"]) by.set(r, [...(by.get(r) || []), s]);
  }
  return [...by].sort(([a], [b]) => (a === "No room") - (b === "No room") || a.localeCompare(b));
}

function renderSchedules() {
  const all = state.schedules, info = state.scheduleInfo || {};
  const counts = Object.fromEntries(SCHED_KINDS.map(([k]) => [k, all.filter((s) => schedKind(s) === k).length]));
  const blinds = state.devices.filter((d) => d.kind === "blind").length;
  if (schedUi.kind !== "all" && schedUi.kind !== "blinds" && !counts[schedUi.kind]) schedUi.kind = "all";
  const list = all.filter((s) => schedUi.kind === "all" || schedKind(s) === schedUi.kind);
  const next = list.filter((s) => s.next_run).sort((a, b) => a.next_run.localeCompare(b.next_run))[0];
  const cal = schedUi.view !== "list", colors = cal && calUi.color === "kind" ? calColors() : {};
  const chip = (k, label, n) => `<button class="pill small ${schedUi.kind === k ? "primary" : ""}" data-sched-kind="${k}" aria-pressed="${schedUi.kind === k}">${k in colors ? `<i class="cal-dot c${colors[k]}"></i>` : ""}${label}${n ? ` ${n}` : ""}</button>`;
  const seg = (name, items, on, label) => `<span class="segmented" role="group" aria-label="${label}">${items.map(([v, l]) => `<button class="${on === v ? "on" : ""}" ${name}="${v}" aria-pressed="${on === v}">${l}</button>`).join("")}</span>`;
  const loose = cal ? list.filter((s) => !onCalendar(s)) : [];
  const noBlinds = !blinds && (schedUi.kind === "blinds" || schedUi.kind === "all") ? `<div class="card"><div class="row"><span class="tile-ic">${icon("blind")}</span>
      <div class="main"><span class="name small">Your blinds aren't in the hub yet</span><span class="sub wrap">Sign in to Smart Life and they appear here, ready to schedule. Have the app's User Code ready: Me → ⚙ → Account and Security.</span></div>
      <button class="pill small" data-sched-setup>Set up</button></div></div>` : "";
  const unread = [...(info.own_app_only || []), ...(info.kasa_missing ? [`${info.kasa_missing} Kasa device${info.kasa_missing > 1 ? "s" : ""}`] : [])];
  setView(`
    <div class="row-btns sched-top"><button class="pill primary" data-sched-new>New schedule</button>
      ${seg("data-sched-look", [["day", "Day"], ["week", "Week"], ["list", "List"]], schedUi.view, "Show as")}</div>
    <div class="sched-kinds">${chip("all", "All", all.length)}${SCHED_KINDS.filter(([k]) => counts[k] || k === "blinds").map(([k, l]) => chip(k, l, counts[k])).join("")}</div>
    ${next ? `<p class="note sched-next">Next: <b>${esc(schedName(next))}</b>, ${esc(schedAction(next).toLowerCase())}, ${esc(schedNext(next))}</p>` : ""}
    ${cal ? "" : `<div class="cal-opts"><span>Arrange by</span>${seg("data-sched-view", [["time", "Time"], ["room", "Room"], ["app", "App"]], schedUi.by, "Arrange by")}</div>`}
    ${cal ? `${calendarHtml(list, schedUi.view === "week")}
      <div class="cal-opts"><span>Colors by</span>${seg("data-sched-color", [["kind", "Type"], ["room", "Room"], ["app", "App"]], calUi.color, "Colors by")}</div>${calLegend()}<p class="note">Tap a block to see or change it, or an empty spot to add one.${calWide() ? " Drag a block to move it, where that's possible." : ""}</p>` : ""}
    ${noBlinds}
    ${loose.length ? `<div class="section-title"><span>Not on the calendar</span></div><div class="card">${loose.map(schedRow).join("")}</div>` : ""}
    ${cal ? "" : list.length ? schedSections(list).filter(([, l]) => l.length).map(([t, l]) => `<div class="section-title"><span>${esc(t)}</span></div><div class="card">${l.map(schedRow).join("")}</div>`).join("")
      : schedUi.kind === "blinds" && !blinds ? "" : `<p class="empty">${schedUi.kind === "blinds" ? "No blind schedules yet." : "No schedules yet."}</p>`}
    <p class="note">Schedules marked “This hub” need the Mac awake.${unread.length ? ` Schedules in these can't be read from outside their own apps: ${esc(unread.join(", "))}.` : ""}</p>
    ${errorsHtml()}`);
  if (cal) calPlace();
}

view.addEventListener("click", (e) => {
  if (state.tab !== "schedules") return;
  const at = (attr) => e.target.closest(`[${attr}]`)?.getAttribute(attr);
  const v = at("data-sched-view"), k = at("data-sched-kind"), id = at("data-sched");
  const look = at("data-sched-look"), color = at("data-sched-color");
  if (look) { if (look !== schedUi.view) calUi.scroll = null; schedSetView(look); }
  if (color) { calUi.color = color; localStorage.setItem("sched-color", color); renderSchedules(); }
  if (v) { schedUi.by = v; localStorage.setItem("sched-view", v); renderSchedules(); }
  if (k) { schedUi.kind = k; renderSchedules(); }
  if (id) openSchedule(state.schedules.find((s) => s.id === id));
  if (e.target.closest("[data-sched-new]")) openScheduleEditor(null, { kind: schedPickKind() });
  if (e.target.closest("[data-sched-setup]")) runSetup("tuya", "Smart Life");
});
view.addEventListener("change", async (e) => {
  const id = e.target.dataset.toggleSched;
  if (!id) return;
  const on = e.target.checked;
  try {
    await api("PATCH", `/api/schedules/${encodeURIComponent(id)}`, { enabled: on });
    toast(on ? "Schedule on" : "Schedule off");
    render(true);
  } catch (err) { e.target.checked = !on; toast(err.message); }
});

// ---------- one schedule ----------
const PICKABLE = { blinds: (d) => d.kind === "blind", lights: (d) => d.kind === "light" || d.kind === "dimmer", speakers: (d) => d.kind === "speaker" || d.kind === "tv", plugs: (d) => d.kind === "plug" };
const canCopy = (s) => s.trigger && s.action && s.days.length && s.device_ids.length && s.brand !== "hub" && PICKABLE[schedKind(s)];

function openSchedule(s) {
  if (!s) return;
  if (s.edit.length) return openScheduleEditor(s);
  const lines = [["What", schedAction(s)], ["When", [fmtTrigger(s.trigger), schedDays(s)].filter(Boolean).join(" · ") || "No set time"], ["Next", s.enabled ? schedNext(s) : "Off"], ["Runs on", s.runs_on]];
  openSheet(schedName(s), `<div class="card">${lines.filter(([, v]) => v).map(([l, v]) => `<div class="row"><span class="sub">${l}</span><span class="main sched-val">${esc(v)}</span></div>`).join("")}</div>
    ${s.detail.map((d) => `<p class="note">${esc(d)}.</p>`).join("")}
    ${s.where ? `<p class="note">Change its time in ${esc(s.where)}.</p>` : ""}
    <div class="row-btns">${s.open ? `<button class="pill primary" id="sc-open">${s.open === "pool" ? "Open the pool page" : "Open the sprinklers"}</button>` : ""}
      ${canCopy(s) ? `<button class="pill" id="sc-copy">Make a copy here to edit</button>` : ""}
      ${s.can_delete ? `<button class="pill danger" id="sc-del">Delete</button>` : ""}</div>`);
  $("#sc-open", sheet)?.addEventListener("click", () => { sheet.close(); s.open === "pool" ? goTo("insights", "pool") : openDevice(s.device_ids[0]); });
  $("#sc-copy", sheet)?.addEventListener("click", () => openScheduleEditor(null, { copy: s }));
  $("#sc-del", sheet)?.addEventListener("click", () => deleteSchedule(s));
}

async function deleteSchedule(s) {
  if (!(await ask(`Delete this schedule?${s.brand === "hub" ? "" : ` It is removed from the ${s.runs_on}.`}`, { ok: "Delete", danger: true }))) return;
  try { await api("DELETE", `/api/schedules/${encodeURIComponent(s.id)}`); sheet.close(); toast("Deleted"); render(true); } catch (err) { toast(err.message); }
}

// s: change this one. copy: start from this one, made here. kind, at, days: start with this kind of device, time and days.
function openScheduleEditor(s = null, { copy = null, kind = null, at = "07:00", days = DAYS } = {}) {
  const from = s || copy, can = (f) => !s || s.edit.includes(f);
  const kinds = ["blinds", "lights", "plugs", "speakers"].filter((k) => state.devices.some(PICKABLE[k]));
  if (!from && !kinds.length) return toast("No devices to schedule yet");
  let sel = from ? schedKind(from) : kinds.includes(kind) ? kind : kinds[0];
  const picked = new Set(from?.device_ids || []);
  const a = from?.action, t = from?.trigger || { type: "time", time: at, offset_min: 0 };
  const label = { blinds: "Blinds", lights: "Lights", plugs: "Plugs", speakers: "Speakers" };
  const whenHtml = (p, trig) => `<div class="inline"><select id="${p}-type" aria-label="At a time, sunrise or sunset"><option value="time">At a time</option><option value="sunrise">Sunrise</option><option value="sunset">Sunset</option></select>
      <input type="time" id="${p}-time" value="${esc(trig.time || "07:00")}" aria-label="Time">
      <select id="${p}-off" aria-label="Before or after">${[...new Set([-120, -90, -60, -45, -30, -15, 0, 15, 30, 45, 60, 90, 120, trig.offset_min || 0])].sort((x, y) => x - y).map((m) =>
        `<option value="${m}" ${m === (trig.offset_min || 0) ? "selected" : ""}>${m ? `${Math.abs(m)} min ${m < 0 ? "before" : "after"}` : "exactly"}</option>`).join("")}</select></div>`;
  openSheet(s ? schedName(s) : copy ? "Copy to this hub" : "New schedule", `
    ${s && s.brand !== "hub" ? `<p class="note">Kept on: ${esc(s.runs_on)}. Changes are saved there.</p>` : ""}
    ${s ? s.detail.map((d) => `<p class="note">${esc(d)}.</p>`).join("") : ""}
    ${can("devices") ? `<div class="field" ${from ? "hidden" : ""}><span>What</span><span class="segmented" id="s-kind">${kinds.map((k) => `<button data-k="${k}">${label[k]}</button>`).join("")}</span></div>
      <div class="field"><span>Which</span><div id="s-devs"></div></div>` : ""}
    <div class="field"><span>Do this</span><div id="s-act"></div></div>
    <div class="field"><span>When</span>${whenHtml("s", t)}</div>
    <div class="field"><span>Days</span>${dayChips("s-day", from ? from.days : days)}</div>
    ${from ? "" : `<label class="field inline"><span id="s-pair-l"></span><span class="switch"><input type="checkbox" id="s-pair"><span></span></span></label><div class="field" id="s-pair-when" hidden>${whenHtml("p", { type: "sunset", offset_min: 0, time: "22:00" })}</div>`}
    ${can("name") ? `<label class="field"><span>Name</span><input type="text" id="s-name" value="${esc(from?.brand === "hub" ? from.name : "")}" placeholder="Optional" maxlength="32"></label>` : ""}
    ${copy?.can_toggle && copy.enabled ? `<label class="field inline"><span>Turn off the original (${esc(copy.runs_on)}) so it doesn't run twice</span><span class="switch"><input type="checkbox" id="s-orig" checked><span></span></span></label>` : ""}
    ${!s || s.brand === "hub" ? `<p class="note">Runs on this hub, so the Mac must be awake.</p>` : ""}
    <div class="row-btns"><button class="pill primary" id="s-save">Save</button>${s?.can_delete ? `<button class="pill danger" id="s-del">Delete</button>` : ""}</div>`);

  const wire = (p, type) => {
    const el = $(`#${p}-type`, sheet);
    if (!el) return;
    const show = () => { $(`#${p}-time`, sheet).hidden = el.value !== "time"; $(`#${p}-off`, sheet).hidden = el.value === "time"; };
    el.value = type; el.onchange = show; show();
  };
  wire("s", t.type); wire("p", "sunset");
  const trigger = (p) => ($(`#${p}-type`, sheet).value === "time" ? { type: "time", time: $(`#${p}-time`, sheet).value }
    : { type: $(`#${p}-type`, sheet).value, offset_min: Number($(`#${p}-off`, sheet).value) });

  const drawAction = () => {
    const box = $("#s-act", sheet);
    if (!can("action")) { box.innerHTML = `<p class="note">${esc(schedAction(s))}</p>`; return; }
    const blinds = sel === "blinds", mode = !a ? "on" : a.position > 0 && a.position < 100 ? "pos" : a.on ? "on" : "off";
    box.innerHTML = `<div class="inline"><select id="s-on" aria-label="Action">${blinds ? `<option value="on">Open</option><option value="off">Close</option><option value="pos">Go to a position</option>`
      : `<option value="on">Turn on</option><option value="off">Turn off</option>`}</select>
      ${blinds ? `<input type="number" id="s-pos" min="1" max="99" value="${mode === "pos" ? a.position : 50}" aria-label="Percent open"><span id="s-pos-l" class="sub">% open</span>`
        : sel === "lights" || sel === "speakers" ? `<input type="number" id="s-bri" min="1" max="100" value="${esc((sel === "speakers" ? a?.volume : a?.brightness) ?? "")}" placeholder="${sel === "speakers" ? "Volume" : "Brightness"} % (optional)">` : ""}</div>`;
    const on = $("#s-on", box), extra = [$("#s-pos", box), $("#s-pos-l", box)].filter(Boolean), bri = $("#s-bri", box);
    on.value = blinds || mode !== "pos" ? mode : "on";
    const show = () => {
      extra.forEach((x) => { x.hidden = on.value !== "pos"; });
      if (bri) bri.hidden = on.value !== "on";
      const l = $("#s-pair-l", sheet);
      if (l) l.textContent = on.value === "off" ? `Also ${blinds ? "open" : "turn on"} at another time` : `Also ${blinds ? "close" : "turn off"} at another time`;
    };
    on.onchange = show; show();
  };
  const drawDevices = () => {
    const box = $("#s-devs", sheet);
    if (!box) return;
    sheet.querySelectorAll("#s-kind button").forEach((b) => b.classList.toggle("on", b.dataset.k === sel));
    const list = state.devices.filter((d) => picked.has(d.id) || PICKABLE[sel]?.(d) && !d.group);
    const groups = new Map();
    for (const d of list) { const r = state.rooms.find((x) => x.id === d.room_id)?.name || "No room"; groups.set(r, [...(groups.get(r) || []), d]); }
    box.innerHTML = [...groups].sort(([x], [y]) => (x === "No room") - (y === "No room") || x.localeCompare(y)).map(([r, ds]) => `<details class="pick-room" ${ds.some((d) => picked.has(d.id)) || groups.size < 4 ? "open" : ""}>
      <summary><span>${esc(r)}</span><span class="sub">${ds.filter((d) => picked.has(d.id)).length || ""}</span><button class="pill small" data-room-all>All</button></summary>
      <div class="chips">${ds.map((d) => `<label class="chip"><input type="checkbox" value="${esc(d.id)}" ${picked.has(d.id) ? "checked" : ""}><span>${esc(d.name)}</span></label>`).join("")}</div></details>`).join("");
  };
  const recount = (det) => { det.querySelector("summary .sub").textContent = det.querySelectorAll("input:checked").length || ""; };
  $("#s-devs", sheet)?.addEventListener("change", (e) => { e.target.checked ? picked.add(e.target.value) : picked.delete(e.target.value); recount(e.target.closest("details")); });
  $("#s-devs", sheet)?.addEventListener("click", (e) => {
    const all = e.target.closest("[data-room-all]");
    if (!all) return;
    e.preventDefault();
    const det = all.closest("details"), boxes = [...det.querySelectorAll("input")], on = boxes.some((i) => !i.checked);
    boxes.forEach((i) => { i.checked = on; on ? picked.add(i.value) : picked.delete(i.value); });
    det.open = true; recount(det);
  });
  $("#s-kind", sheet)?.addEventListener("click", (e) => { const k = e.target.dataset.k; if (k && k !== sel) { sel = k; picked.clear(); drawDevices(); drawAction(); } });
  $("#s-pair", sheet)?.addEventListener("change", (e) => { $("#s-pair-when", sheet).hidden = !e.target.checked; });
  $("#s-del", sheet)?.addEventListener("click", () => deleteSchedule(s));
  drawDevices(); drawAction();

  $("#s-save", sheet).addEventListener("click", async (e) => {
    const mode = $("#s-on", sheet)?.value, num = (q) => Number($(q, sheet)?.value) || null;
    const action = !can("action") ? s.action || { on: true } : mode === "pos" ? { on: true, position: Math.max(1, Math.min(99, num("#s-pos") || 50)) }
      : { on: mode === "on", brightness: mode === "on" && sel === "lights" ? num("#s-bri") : null, volume: mode === "on" && sel === "speakers" ? num("#s-bri") : null };
    const ids = can("devices") ? [...picked] : s.device_ids;
    const names = ids.map((i) => schedDev(i)?.name).filter(Boolean);
    const body = { name: ($("#s-name", sheet)?.value.trim() || (s && !can("name") ? s.name : names[0]) || "Schedule").slice(0, 32), device_ids: ids, action, trigger: trigger("s"), days: checkedDays("s-day"), enabled: s ? s.enabled : true };
    if (can("devices") && !ids.length) return toast("Pick at least one device");
    if (!body.days.length) return toast("Pick at least one day");
    if (body.trigger.type === "time" && !body.trigger.time) return toast("Set a time");
    e.target.disabled = true;
    let made = 0;
    try {
      if (s) await api("PUT", `/api/schedules/${encodeURIComponent(s.id)}`, body, { timeout: 30000 });
      else {
        await api("POST", "/api/schedules", body); made = 1;
        if ($("#s-pair", sheet)?.checked) await api("POST", "/api/schedules", { ...body, action: { on: mode === "off" }, trigger: trigger("p") });
        if ($("#s-orig", sheet)?.checked) await api("PATCH", `/api/schedules/${encodeURIComponent(copy.id)}`, { enabled: false });
      }
      sheet.close(); toast("Saved"); render(true);
    } catch (err) {
      if (made) { sheet.close(); render(true); toast(`Saved, but the second step failed: ${err.message}`); } else { toast(err.message); e.target.disabled = false; }
    }
  });
}
