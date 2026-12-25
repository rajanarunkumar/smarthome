"use strict";
// Home's summaries (Lights, Climate, Security, Media), each opening its devices, and search (⌘K) over everything.

// ---------- summaries ----------
const isLight = (d) => d.kind === "light" || d.kind === "dimmer";
const GROUPS = {
  lights: { label: "Lights", icon: "light", has: isLight, off: "All off", status: (l) => { const n = l.filter((d) => d.online && d.on).length; return n ? `${n} on` : "All off"; }, on: (l) => l.some((d) => d.online && d.on) },
  climate: { label: "Climate", icon: "thermostat", has: (d) => d.kind === "thermostat" || d.kind === "purifier",
    status: (l) => {
      const th = l.filter((d) => d.online && d.thermostat?.current != null);
      if (!th.length) return l.some((d) => d.online && d.on) ? "On" : "Off";
      const doing = th.some((d) => d.thermostat.hvac === "HEATING") ? " · heating" : th.some((d) => d.thermostat.hvac === "COOLING") ? " · cooling" : "";
      return `${Math.round(th.reduce((s, d) => s + d.thermostat.current, 0) / th.length)}°${doing}`;
    }, on: (l) => l.some((d) => ["HEATING", "COOLING"].includes(d.thermostat?.hvac)) },
  security: { label: "Security", icon: "lock", has: (d) => ["lock", "doorbell", "camera"].includes(d.kind) || (d.kind === "sensor" && /\b(door|window|motion|occupancy)\b/i.test(d.name)),
    status: (l) => {
      const locks = l.filter((d) => d.kind === "lock"), open = locks.filter((d) => d.online && !d.on).length, lost = locks.filter((d) => !d.online).length;
      if (open) return `${open} unlocked`;
      if (lost) return `${lost} lock${lost > 1 ? "s" : ""} not responding`;      // unknown is never shown as locked
      return locks.length ? "Locked" : `${l.length} device${l.length > 1 ? "s" : ""}`;
    }, on: () => false, warn: (l) => l.some((d) => d.kind === "lock" && (!d.online || !d.on)) },
  media: { label: "Media", icon: "speaker", has: (d) => d.kind === "speaker" || d.kind === "tv", off: "All off", status: (l) => { const n = l.filter(isActive).length; return n ? `${n} on` : "Off"; }, on: (l) => l.some(isActive) },
};
const groupDevices = (key) => state.devices.filter((d) => GROUPS[key].has(d) && !d.group);
const speakerGroups = () => state.devices.filter((d) => d.group);
const speakerGroupsHtml = () => speakerGroups().length ? `<section class="room"><div class="room-head"><h2>Speaker groups</h2></div><div class="tile-grid">${speakerGroups().map(deviceTile).join("")}</div></section>` : "";
const roomless = () => state.devices.filter((d) => d.room_id == null && !isReadout(d) && !d.group);
function roomlessHtml() {
  const l = roomless();
  return l.length ? `<div class="card attention"><div class="row rec"><span class="status status-warning" aria-hidden="true">!</span>
    <div class="main"><span class="name">${l.length} device${l.length > 1 ? "s have" : " has"} no room</span><span class="sub">${esc(l.slice(0, 3).map((d) => d.name).join(", "))}${l.length > 3 ? "…" : ""}</span></div>
    <button class="pill small primary" data-rooms-suggest>See proposal</button></div></div>` : "";
}

function groupChipsHtml() {
  const chips = Object.entries(GROUPS).map(([key, g]) => {
    const list = groupDevices(key);
    if (!list.length) return "";
    return `<button class="gchip ${g.on(list) ? "on" : ""} ${g.warn?.(list) ? "warn" : ""}" data-group="${key}"><span class="tile-icon small">${icon(g.icon)}</span>
      <span class="gchip-text"><b>${g.label}</b><span>${esc(g.status(list))}</span></span></button>`;
  }).join("");
  return `<div class="group-chips">${chips}</div>`;
}

const groupsFound = (apps) => apps.map((a) => `${a.app}: ${!a.connected ? "not connected in Home Assistant" : a.groups.length ? a.groups.join(", ") : "no groups found"}`).join(" · ");
view.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-groups-sync]");
  if (!b) return;
  b.disabled = true; b.textContent = "Syncing…";
  try {
    const r = await api("POST", "/api/speaker-groups/sync", undefined, { timeout: 60000 });
    await loadDevices();
    if (state.tab === "group") renderGroup();
    toast(groupsFound(r.apps));
  } catch (err) { toast(err.message); }
  if (b.isConnected) { b.disabled = false; b.textContent = "Sync"; }
});

function openGroup(key) { state.group = key; switchTab("group"); }

function renderGroup() {
  const g = GROUPS[state.group], list = groupDevices(state.group);
  setTitle(g.label);
  const rooms = [...state.rooms.map((r) => [r.name, list.filter((d) => d.room_id === r.id)]), ["No room yet", list.filter((d) => d.room_id == null)]].filter(([, l]) => l.length);
  const open = list.filter((d) => d.kind === "lock" && d.online && !d.on);
  setView(`<button class="back-link" data-back="rooms">${icon("chevron", "ic back")} Home</button>
    <div class="group-head"><span class="summary">${esc(list.length ? g.status(list) : "Nothing here yet")}</span>
      ${g.off ? `<button class="pill" data-group-off="${state.group}" ${g.on(list) ? "" : "disabled"}>${g.off}</button>` : ""}
      ${open.length ? `<button class="pill primary" data-lock-all>Lock all</button>` : ""}
      ${state.group === "climate" ? `<button class="pill" data-go="insights:hvac">Heating and cooling insights</button>` : ""}</div>
    ${state.group === "media" ? `${speakerGroupsHtml()}<div class="card groups-sync"><div class="row"><span class="main"><span class="name small">Google Home and Alexa groups</span>
      <span class="sub wrap" id="groups-found">Make them in those apps; they show here.</span></span><button class="pill small" data-groups-sync>Sync</button></div></div>` : ""}
    ${rooms.map(([name, l]) => `<section class="room"><div class="room-head"><h2>${esc(name)}</h2></div><div class="tile-grid">${l.map(deviceTile).join("")}</div></section>`).join("")}${errorsHtml()}`);
}

async function groupOff(key) {
  const label = GROUPS[key].label;
  const r = await api("POST", `/api/groups/${key}/off`);
  for (const d of state.devices) if (r.off.includes(d.id)) setDeviceOn(d, false);
  if (onTiles()) renderRooms();
  if (r.failed.length) return toast(`${r.failed.length} didn't respond`);
  if (!r.off.length) return toast(`${label}: nothing was on`);
  toastUndo(`${label}: ${r.off.length} off`, async () => {
    const back = await Promise.allSettled(r.off.map((id) => api("POST", `/api/devices/${encodeURIComponent(id)}/state`, { on: true })));
    const failed = back.filter((x) => x.status === "rejected").length;
    if (failed) toast(`${failed} didn't turn back on`);
    await loadDevices().catch(() => {});
    if (onTiles()) renderRooms();
  });
}

async function lockAll() {
  const open = state.devices.filter((d) => d.kind === "lock" && d.online && !d.on);
  if (!open.length) return toast("No unlocked door to lock");
  const done = await Promise.allSettled(open.map((d) => api("POST", `/api/devices/${encodeURIComponent(d.id)}/state`, { locked: true })));
  const failed = done.filter((x) => x.status === "rejected").length;
  toast(failed ? `${failed} of ${open.length} didn't lock` : "Locking…");
  await loadDevices().catch(() => {});
  if (onTiles()) renderRooms();
}

view.addEventListener("click", async (e) => {
  const chip = e.target.closest("[data-group]");
  if (chip) return openGroup(chip.dataset.group);
  const b = e.target.closest("[data-group-off], [data-lock-all]");
  if (!b) return;
  b.disabled = true;
  try { await (b.dataset.groupOff ? groupOff(b.dataset.groupOff) : lockAll()); }
  catch (err) { toast(err.message); }
  if (b.isConnected) b.disabled = false;
});

// ---------- search ----------
const palette = document.createElement("dialog");
palette.className = "palette";
palette.setAttribute("aria-label", "Search");
document.body.append(palette);
let found = [], picked = 0;

function goTo(tab, sub) {
  if (tab === "insights" && sub) insightView = sub;
  switchTab(tab);
  if (tab === "settings" && sub) { settingsPanel = sub; if (view.querySelector(".set-index")) showSettingsPanel(sub); }
}

async function setPower(d, on) {
  await api("POST", `/api/devices/${encodeURIComponent(d.id)}/state`, { on });
  setDeviceOn(d, on);
  if (onTiles()) patchTile(d);
  toastUndo(`${d.name} ${on ? "on" : "off"}`, () => setPower(d, !on).catch((err) => toast(err.message)));
}

async function roomOff(room) {
  const r = await api("POST", `/api/rooms/${room.id}/state`, { on: false });
  await loadDevices();
  if (onTiles()) renderRooms();
  toast(r.ok ? `${room.name} is off` : `${r.failed.length} device(s) didn't respond`);
}

// Everything that can be found: { title, sub, icon, words, run }. Nothing here ever unlocks a door.
function searchItems() {
  const roomName = Object.fromEntries(state.rooms.map((r) => [r.id, r.name]));
  const items = [];
  const add = (type, title, sub, ic, words, run) => items.push({ type, title, sub, icon: ic, words: `${title} ${words || ""}`.toLowerCase(), run });
  for (const d of state.devices) {
    const v = tileValue(d), room = roomName[d.room_id] || "", where = [room, [v.big, v.small].filter(Boolean).join(" ")].filter(Boolean).join(" · ");
    items.push({ type: "device", title: d.name, sub: where, html: deviceIcon(d), words: `${d.name} ${room} ${d.kind} ${BRAND[d.brand] || d.brand}`.toLowerCase(), fav: state.favorites.includes(d.id), run: () => openDevice(d.id) });
    if (d.online && d.capabilities.includes("onoff") && d.kind !== "lock") {
      const on = isActive(d);
      add("action", `Turn ${on ? "off" : "on"} ${d.name}`, room, "power", `${room} ${d.kind} switch`, () => setPower(d, !on));
    }
    if (d.kind === "lock" && d.online && !d.on) add("action", `Lock ${d.name}`, room, "lock", "door", () => api("POST", `/api/devices/${encodeURIComponent(d.id)}/state`, { locked: true }).then(() => toast("Locking…")));
  }
  for (const r of state.rooms) {
    const list = state.devices.filter((d) => d.room_id === r.id);
    if (!list.length) continue;
    add("room", r.name, `Room · ${list.length} device${list.length > 1 ? "s" : ""}`, "house", "room", async () => { if (state.tab !== "rooms") switchTab("rooms"); view.querySelector(`[data-room="${r.id}"]`)?.scrollIntoView({ block: "start", behavior: "smooth" }); });
    if (list.some((d) => d.capabilities.includes("onoff") && isActive(d))) add("action", `Turn off everything in ${r.name}`, "Not locks or blinds", "power", "all room", () => roomOff(r));
  }
  for (const [key, g] of Object.entries(GROUPS)) {
    const list = groupDevices(key);
    if (!list.length) continue;
    add("page", g.label, g.status(list), g.icon, { lights: "lamps", climate: "thermostat temperature hvac", security: "locks doors cameras", media: "speakers groups tv music" }[key], () => openGroup(key));
    if (g.off && g.on(list)) add("action", `Turn off all ${key === "lights" ? "lights" : "speakers and TVs"}`, g.status(list), "power", key, () => groupOff(key));
  }
  for (const s of state.scenes) add("scene", s.name, `Scene${s.group ? ` · ${s.group}` : ""}`, "sparkle", `scene ${s.group || ""}`, () => api("POST", `/api/scenes/${encodeURIComponent(s.id)}/activate`, {}).then(() => { toast(`${s.name} on`); return render(true); }));
  const page = (title, ic, words, run) => add("page", title, "Page", ic, words, run);
  page("Home", "house", "rooms devices", () => goTo("rooms"));
  page("Now", "meter", "live power consumption usage", () => goTo("now"));
  page("Scenes", "sparkle", "", () => goTo("scenes"));
  page("Schedules", "list", "timers programs", () => goTo("schedules"));
  add("action", "New schedule", "Lights, blinds, speakers and plugs", "list", "timer blinds automation", () => { goTo("schedules"); openScheduleEditor(); });
  if (roomless().length) add("action", "Sort devices into rooms", `${roomless().length} without a room`, "house", "unassigned assign room proposal", () => openRoomSuggest());
  add("action", "Send rooms to Home Assistant and Hue", "See the changes first", "house", "rooms areas sync apps", () => openRoomsOut());
  page("Water insights", "drop", "sprinklers leak zones gallons", () => goTo("insights", "water"));
  page("Electricity insights", "meter", "power kwh bill txu", () => goTo("insights", "energy"));
  page("Pool insights", "pool", "pump skim filter", () => goTo("insights", "pool"));
  page("Heating and cooling insights", "thermostat", "hvac filter", () => goTo("insights", "hvac"));
  page("Gas insights", "flame", "furnace atmos", () => goTo("insights", "gas"));
  page("Hub health", "heart", "admin restart logs", () => goTo("admin"));
  page("What's new in this version", "list", "release notes changelog changes version", () => openNotes());
  page("Update the hub", "upload", "release branch version", () => openUpdate());
  for (const [, titles] of SETTINGS_GROUPS) for (const t of titles) add("page", SETTINGS_LABEL[t] || t, "Settings", "cpu", "settings account connect", () => goTo("settings", t));
  return items;
}

const TYPE_RANK = { action: 0, device: 1, room: 2, scene: 3, page: 4 };
function searchFor(text) {
  const q = text.trim().toLowerCase().replace(/\s+/g, " ");
  const all = searchItems();
  if (!q) return [...all.filter((x) => x.fav), ...all.filter((x) => x.type === "action" && /^(Turn off all|Lock )/.test(x.title)), ...all.filter((x) => x.sub === "Page").slice(0, 6)].slice(0, 12);
  const words = q.split(" ").filter((w) => !["the", "in", "my", "please"].includes(w));
  const verb = words.some((w) => ["turn", "on", "off", "lock", "switch"].includes(w));
  const hits = [];
  for (const x of all) {
    const parts = x.words.split(/[^\p{L}\p{N}]+/u);
    if (!words.every((w) => parts.some((p) => p.startsWith(w)) || (w.length > 2 && x.words.includes(w)))) continue;
    const title = x.title.toLowerCase();
    const score = (title === q ? 0 : title.startsWith(q) ? 10 : words.every((w) => title.includes(w)) ? 20 : 30) + (x.type === "action" ? (verb ? -15 : 25) : TYPE_RANK[x.type]) - (x.fav ? 3 : 0);
    hits.push([score, x]);
  }
  hits.sort((a, b) => a[0] - b[0] || a[1].title.localeCompare(b[1].title));
  return [...hits.slice(0, 12).map(([, x]) => x),
    { type: "ask", title: `Ask Home: ${text.trim()}`, sub: "Send this to the assistant", icon: "sparkle", run: async () => { await openChat(); await chatSend(text); } }];
}

function drawFound() {
  const list = $("#find-list", palette);
  list.innerHTML = found.map((x, i) => `<button class="row find-row ${i === picked ? "on" : ""}" role="option" id="find-${i}" aria-selected="${i === picked}" tabindex="-1" data-find="${i}">
    <span class="tile-icon small">${x.html || icon(x.icon)}</span><span class="main"><span class="name">${esc(x.title)}</span>${x.sub ? `<span class="sub">${esc(x.sub)}</span>` : ""}</span></button>`).join("");
  $("#find-q", palette).setAttribute("aria-activedescendant", found.length ? `find-${picked}` : "");
  $(`#find-${picked}`, palette)?.scrollIntoView({ block: "nearest" });
}

async function runFound(i) {
  const x = found[i];
  if (!x) return;
  palette.close();
  try { await x.run(); } catch (err) { toast(err.message); }
}

function openFind() {
  if (palette.open || sheet.open || document.querySelector("dialog[open]") || !state.signedIn) return;
  palette.innerHTML = `<form method="dialog" class="find-head"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/></svg>
      <input id="find-q" type="search" placeholder="Search devices, rooms, pages, actions" autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="go" role="combobox" aria-expanded="true" aria-controls="find-list" aria-label="Search">
      <button class="pill small" value="close" type="submit" formnovalidate>Close</button></form>
    <div id="find-list" role="listbox" aria-label="Results"></div>`;
  const input = $("#find-q", palette);
  const update = () => { found = searchFor(input.value); picked = 0; drawFound(); };
  input.addEventListener("input", update);
  input.addEventListener("keydown", (e) => {
    if (e.isComposing) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); if (found.length) { picked = (picked + (e.key === "ArrowDown" ? 1 : found.length - 1)) % found.length; drawFound(); } }
    else if (e.key === "Enter") { e.preventDefault(); runFound(picked); }
  });
  palette.showModal();
  update();
  input.focus();
  // on a page that hasn't loaded them yet: fetch, then search again
  if (!state.devices.length) loadDevices().then(() => { if (palette.open) update(); }).catch(() => {});
  if (!state.scenes.length) api("GET", "/api/scenes").then((s) => { state.scenes = s; if (palette.open && input.value) update(); }).catch(() => {});
}
palette.addEventListener("click", (e) => {
  const row = e.target.closest("[data-find]");
  if (row) runFound(Number(row.dataset.find));
  else if (e.target === palette) palette.close();
});
document.addEventListener("keydown", (e) => {
  if (!((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k")) return;
  e.preventDefault();
  if (palette.open) palette.close(); else openFind();
});
$("#find-open")?.addEventListener("click", openFind);
