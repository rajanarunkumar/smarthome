// ---------- Home Assistant: the connection, and moving each brand to it ----------
function haSettingsCard() {
  const h = state.status?.ha || {};
  return `
    <div class="section-title"><span>Home Assistant</span></div>
    <div class="card">${h.connected ? `
      <div class="row"><div class="main"><span class="name">${h.online ? "Connected" : "Connecting…"}${h.version ? ` · ${esc(h.version)}` : ""}</span>
        <span class="sub wrap">${esc(h.url || "")} · ${h.entities ?? 0} entities${h.devices ? ` · ${h.devices} device(s) served from HA` : ""}${h.error ? ` · ${esc(h.error)}` : ""}</span></div>
        <button class="pill primary" id="ha-move">Move to Home Assistant…</button><button class="pill danger" id="ha-off">Disconnect</button></div>
      <div class="row"><div class="main"><span class="name">Energy dashboard</span>
        <span class="sub wrap" id="ha-energy">The hub sends its electricity and water history to Home Assistant's Energy dashboard every hour.</span></div>
        <button class="pill" id="ha-energy-now">Send now</button></div>` : `
      <div class="row"><div class="main"><span class="name">Not connected</span>
        <span class="sub wrap">Home Assistant takes over the device connections; the hub keeps the insights (see docs/PLAN-HOME-ASSISTANT.md).
          In Home Assistant: your profile → Security → <b>Long-lived access tokens</b> → Create token, and paste it here.</span></div></div>
      <div class="row key-row"><input type="url" id="ha-url" placeholder="http://homeassistant.local:8123" autocomplete="off" spellcheck="false">
        <input type="password" id="ha-token" placeholder="Long-lived access token" autocomplete="off" spellcheck="false">
        <button class="pill primary" id="ha-on">Connect</button></div>`}
    </div>`;
}

function bindHaSettings(accountButton) {
  accountButton("#ha-on", () => api("PUT", "/api/ha/account", { url: ($("#ha-url").value.trim() || "http://homeassistant.local:8123"), token: $("#ha-token").value.trim() }),
    (r) => `Home Assistant ${r.version || ""} connected: ${r.entities} entities`);
  accountButton("#ha-off", () => api("DELETE", "/api/ha/account"), () => "Home Assistant disconnected; every brand is back on the hub");
  $("#ha-move")?.addEventListener("click", openMigration);
  const line = (r) => !r || !r.at ? "The hub sends its electricity and water history to Home Assistant's Energy dashboard every hour."
    : r.ok ? `Sent ${new Date(r.at).toLocaleString()}${Object.keys(r.sent || {}).length ? `: ${Object.entries(r.sent).map(([k, n]) => `${k} ${n} hour(s)`).join(", ")}` : ""}${r.dashboard?.length ? ` · added ${r.dashboard.join(" and ")} to the dashboard` : ""}`
    : `Not sent: ${r.error}`;
  if ($("#ha-energy")) api("GET", "/api/ha/energy").then((r) => { $("#ha-energy").textContent = line(r); }).catch(() => {});
  $("#ha-energy-now")?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try { $("#ha-energy").textContent = line(await api("POST", "/api/ha/energy/sync")); } catch (err) { toast(err.message); }
    e.target.disabled = false;
  });
}

const MIGRATION_STATE = (r) => r.stays ? ["stays", "Stays in the hub"]
  : r.moved && !r.ha_entities ? (r.setup?.sign_in ? ["todo", "Signed out in Home Assistant"] : r.setup?.entries.length ? ["todo", "Set up in Home Assistant, but no devices came from it"] : ["todo", "Not set up"])
  : r.moved ? ["done", "✓ Moved"]
  : r.source === "ha" ? ["trial", "On Home Assistant (trial)"]
  : !r.hub_connected ? ["idle", "Not used"]
  : r.ha_entities ? ["ready", "Found in Home Assistant"] : ["todo", "Not in Home Assistant yet"];

async function openMigration() {
  openSheet("Move to Home Assistant", `<p class="note">Checking Home Assistant…</p>`);
  let rep;
  try { rep = await api("GET", "/api/migration"); } catch (err) { $(".sheet-body", sheet).innerHTML = `<p class="note">${esc(err.message)}</p>`; return; }
  const moved = rep.rows.filter((r) => r.moved || r.stays || !r.hub_connected).length;
  $(".sheet-body", sheet).innerHTML = `
    ${rep.setup_error ? `<p class="note">Couldn't read Home Assistant's integrations: ${esc(rep.setup_error)}</p>` : ""}
    <p class="note">${rep.done ? "Every connection is either moved or stays in the hub. Done." : `${moved} of ${rep.rows.length} settled.`}
      For each brand: <b>Set up in Home Assistant</b> (the hub walks you through Home Assistant's own steps), check its devices there, switch the source to Home Assistant,
      use it for a week, then remove it from the hub. Passwords and tokens are never shown here.</p>
    ${rep.rows.map((r) => {
      const [cls, label] = MIGRATION_STATE(r);
      return `<div class="card mig ${cls}">
        <div class="row"><div class="main"><span class="name">${esc(r.label)}</span>
          <span class="sub wrap">${esc(label)}${r.stays ? ` · ${esc(r.note || "")}` : r.ha_only ? !r.ha_entities ? "" : ` · ${r.ha_entities} device(s) from Home Assistant; the hub's own connection was removed` : r.hub_devices != null ? ` · hub ${r.hub_devices} device(s), Home Assistant found ${r.matched} of them${r.ha_entities ? ` (${r.ha_entities} entities)` : ""}` : ""}</span></div></div>
        ${r.stays ? "" : `
        ${r.unmatched?.length && r.ha_entities ? `<div class="row"><span class="sub wrap">Not matched by name yet: ${esc(r.unmatched.join(", "))}. Rename them in Home Assistant to match, or ignore if they're gone.</span></div>` : ""}
        ${!r.setup || (r.moved && r.ha_entities && !r.setup.sign_in) ? "" : `<div class="row"><span class="sub wrap">${setupLine(r.setup)}</span>
          <button class="pill ${r.setup.entries.length && !r.setup.sign_in ? "" : "primary"}" data-ha-setup="${esc(r.brand)}">${r.setup.sign_in ? "Sign in again" : r.setup.entries.length ? "Add another" : r.setup.discovered ? "Add to Home Assistant" : "Set up in Home Assistant"}</button></div>`}
        ${r.moved && r.ha_entities ? "" : `<details class="mig-help"><summary class="sub">What you'll need and the steps</summary><div class="sub wrap">${esc(r.needs)}${r.hints?.length ? `<br>${r.hints.map(esc).join("<br>")}` : ""}<br><b>Steps:</b> ${esc(r.steps)}</div></details>`}
        ${r.moved ? "" : `<div class="row">
          <label class="inline"><span class="sub">Source</span><select data-mig-source="${esc(r.brand)}">
            <option value="hub" ${r.source === "hub" ? "selected" : ""}>Hub</option>
            <option value="ha" ${r.source === "ha" ? "selected" : ""} ${r.ha_entities ? "" : "disabled"}>Home Assistant</option></select></label>
          ${r.source === "ha" ? `<button class="pill danger" data-mig-remove="${esc(r.brand)}">Remove from hub</button>` : ""}</div>`}`}
      </div>`;
    }).join("")}`;
  sheet.querySelectorAll("[data-ha-setup]").forEach((b) => b.addEventListener("click", () => runSetup(b.dataset.haSetup, rep.rows.find((r) => r.brand === b.dataset.haSetup)?.label)));
  sheet.querySelectorAll("[data-mig-source]").forEach((sel) => sel.addEventListener("change", async () => {
    try { await api("PUT", `/api/migration/${sel.dataset.migSource}`, { source: sel.value }); toast(sel.value === "ha" ? "Now from Home Assistant" : "Back on the hub"); openMigration(); }
    catch (err) { toast(err.message); openMigration(); }
  }));
  sheet.querySelectorAll("[data-mig-remove]").forEach((b) => b.addEventListener("click", async () => {
    if (b.dataset.armed !== "1") { b.dataset.armed = "1"; b.textContent = "Tap again: delete the hub's login"; return; }
    try { await api("POST", `/api/migration/${b.dataset.migRemove}/remove`); toast("Removed from the hub"); openMigration(); }
    catch (err) { toast(err.message); }
  }));
}

// ---------- setting up a brand in Home Assistant, step by step (HA's own config flow) ----------
function setupLine(st) {
  if (st.entries.length) return `In Home Assistant: ${st.entries.map((e) => `${esc(e.title)}${e.state && e.state !== "loaded" ? ` (${esc(e.state.replace(/_/g, " "))})` : " ✓"}`).join(", ")}`;
  if (st.hacs) return `Needs ${esc(st.hacs)} from Home Assistant's Marketplace first (Settings → Marketplace).`;
  return st.discovered ? `Home Assistant found ${st.discovered} on the network, ready to add.` : "Not set up in Home Assistant yet.";
}

async function runSetup(brand, label) {
  openSheet(`${label || brand} → Home Assistant`, `<p class="note">Asking Home Assistant…</p>`);
  try { drawStep(await api("POST", `/api/ha/setup/${brand}`), brand, label); }
  catch (err) { drawStep({ type: "abort", description: err.message }, brand, label); }
}

function fieldHtml(f) {
  const id = `hf-${f.section ? f.section + "-" : ""}${f.name}`;
  const name = `data-hf="${esc(f.name)}" data-section="${esc(f.section || "")}" data-type="${f.type}"`;
  const help = f.help ? `<span class="sub wrap">${esc(f.help)}</span>` : "";
  if (f.type === "boolean") return `<label class="field inline"><span>${esc(f.label)}</span><span class="switch"><input type="checkbox" id="${id}" ${name} ${f.default ? "checked" : ""}><span></span></span></label>${help}`;
  if (f.type === "select") return `<label class="field"><span>${esc(f.label)}</span><select id="${id}" ${name} ${f.multiple ? "multiple" : ""}>
    ${f.required ? "" : `<option value=""></option>`}${f.options.map((o) => `<option value="${esc(o.value)}" ${String(f.default) === o.value ? "selected" : ""}>${esc(o.label)}</option>`).join("")}</select>${help}</label>`;
  return `<label class="field"><span>${esc(f.label)}${f.required ? "" : " <span class='sub'>(optional)</span>"}</span>
    <input id="${id}" ${name} type="${f.secret ? "password" : f.type === "number" ? "number" : "text"}" value="${esc(f.default ?? "")}" autocomplete="off" spellcheck="false">${help}</label>`;
}

function readFields() {
  const values = {};
  sheet.querySelectorAll("[data-hf]").forEach((el) => {
    let v = el.dataset.type === "boolean" ? el.checked : el.multiple ? [...el.selectedOptions].map((o) => o.value) : el.value;
    if (el.dataset.type === "number" && v !== "") v = Number(v);
    if (v === "" || (Array.isArray(v) && !v.length)) return;            // leave optional fields out
    const target = el.dataset.section ? (values[el.dataset.section] ||= {}) : values;
    target[el.dataset.hf] = v;
  });
  return values;
}

let setupPoll = null;
function drawStep(st, brand, label) {
  clearTimeout(setupPoll);
  const body = $(".sheet-body", sheet);
  if (!body || !sheet.open) return;
  const back = `<button class="pill" id="hs-back">Back to the list</button>`;
  const haLink = st.ha_url && st.handler ? `<a class="pill" href="${esc(st.ha_url)}/config/integrations/integration/${esc(st.handler)}" target="_blank" rel="noopener">Open in Home Assistant</a>` : "";
  const cancel = st.flow_id ? `<button class="pill" id="hs-cancel">Cancel</button>` : "";
  let html;
  if (st.type === "form") {
    html = `<div class="card"><div class="row"><div class="main"><span class="name">${esc(st.title && st.title !== st.handler ? st.title : label || st.title)}</span>
        ${st.discovered ? `<span class="sub">Found on the network by Home Assistant</span>` : ""}</div></div>
      ${st.description ? `<div class="row"><span class="sub wrap pre">${esc(st.description)}</span></div>` : ""}
      ${(st.images || []).map((src) => `<div class="row"><img class="ha-qr" src="${esc(src)}" alt="Code to scan"></div>`).join("")}
      ${st.images?.length ? `<div class="row"><span class="sub wrap">Scan it with the app on your phone. If this is that phone, open the hub on another screen.</span></div>` : ""}
      ${Object.entries(st.errors || {}).map(([k, v]) => `<div class="row"><span class="sub wrap warn">${k === "base" ? "" : esc(k) + ": "}${esc(v)}</span></div>`).join("")}
      </div>
      ${st.fields.map(fieldHtml).join("")}
      ${st.fields.some((f) => f.secret) ? `<p class="note">Goes straight to Home Assistant. The hub doesn't keep it.</p>` : ""}
      <div class="inline"><button class="pill primary" id="hs-next">${st.fields.length ? (st.last_step === false ? "Next" : "Submit") : "Continue"}</button>${cancel}</div>`;
  } else if (st.type === "menu") {
    html = `<div class="card"><div class="row"><div class="main"><span class="name">${esc(st.title)}</span>
      ${st.description ? `<span class="sub wrap pre">${esc(st.description)}</span>` : ""}</div></div></div>
      <div class="inline">${st.menu.map((m) => `<button class="pill" data-menu="${esc(m.id)}">${esc(m.label)}</button>`).join("")}${cancel}</div>`;
  } else if (st.type === "external") {
    html = `<div class="card"><div class="row"><span class="sub wrap pre">${esc(st.description)}</span></div></div>
      <div class="inline"><a class="pill primary" href="${esc(st.url)}" target="_blank" rel="noopener">Open the sign-in page</a>${cancel}</div>
      <p class="note">This page moves on by itself once you've finished there.</p>`;
    setupPoll = setTimeout(async () => { try { drawStep(await api("GET", `/api/ha/flow/${st.flow_id}`), brand, label); } catch {} }, 3000);
  } else if (st.type === "progress") {
    html = `<div class="card"><div class="row"><span class="sub wrap pre">${esc(st.description)}</span></div></div>`;
    setupPoll = setTimeout(async () => {
      try { const next = await api("GET", `/api/ha/flow/${st.flow_id}`); drawStep(next.type === "progress" ? next : next.type === "form" && !next.fields.length ? await api("POST", `/api/ha/flow/${st.flow_id}`, { values: {} }) : next, brand, label); }
      catch (err) { drawStep({ type: "abort", description: err.message }, brand, label); }
    }, 2000);
  } else if (st.type === "create_entry") {
    html = `<div class="card mig done"><div class="row"><span class="name">✓ ${esc(st.description)}</span></div>
      <div class="row"><span class="sub wrap">${st.ha_only ? "Its devices show up in the hub in a few seconds." : "Its devices show up in the list in a few seconds. Check them in Home Assistant, then switch this brand's source to Home Assistant."}</span></div></div>
      <div class="inline">${back}${haLink}</div>`;
  } else {
    html = `<div class="card"><div class="row"><span class="sub wrap">${esc(st.description || "Stopped.")}</span></div></div><div class="inline">${back}${haLink}</div>`;
  }
  body.innerHTML = html;
  const go = async (values) => {
    body.querySelectorAll("button").forEach((b) => (b.disabled = true));
    try { drawStep(await api("POST", `/api/ha/flow/${st.flow_id}`, { values }), brand, label); }
    catch (err) { toast(err.message); body.querySelectorAll("button").forEach((b) => (b.disabled = false)); }
  };
  $("#hs-next", body)?.addEventListener("click", () => go(readFields()));
  body.querySelectorAll("[data-menu]").forEach((b) => b.addEventListener("click", () => go({ next_step_id: b.dataset.menu })));
  $("#hs-back", body)?.addEventListener("click", openMigration);
  $("#hs-cancel", body)?.addEventListener("click", async () => { clearTimeout(setupPoll); try { await api("DELETE", `/api/ha/flow/${st.flow_id}`); } catch {} openMigration(); });
}
