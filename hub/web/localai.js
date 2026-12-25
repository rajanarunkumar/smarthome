// ---------- Settings → Local AI (Macs running Ollama) and Admin → AI jobs ----------
const ROLE_LABELS = { quick: "Quick: answers Ask Home", background: "Background: queued work", both: "Both" };
const checkedAgo = (t) => { if (!t) return ""; const s = Math.round(Date.now() / 1000 - t); return s < 90 ? `${s}s ago` : `${Math.round(s / 60)} min ago`; };

let localAiTimer = null;
const seenPulls = new Set();
function localAiCard() {
  queueMicrotask(loadLocalAi);
  return `<div class="section-title"><span>Local AI</span></div><div class="card" id="local-ai-card"><div class="row"><span class="sub">Loading…</span></div></div>`;
}

async function loadLocalAi(fresh = false) {
  const box = $("#local-ai-card");
  if (!box) return;
  let r, setup;
  try {
    [r, setup] = await Promise.all([api("GET", `/api/ai/machines${fresh ? "?fresh=1" : ""}`), api("GET", "/api/ai/setup").catch(() => null)]);
  } catch (err) { box.innerHTML = `<div class="row"><span class="sub">${esc(err.message)}</span></div>`; return; }
  const inst = setup?.install || {};
  const installing = ["downloading", "checking", "installing", "starting"].includes(inst.step);
  const pulls = setup?.pulls || [];
  const pct = (a, b) => (b ? Math.round((100 * a) / b) : 0);
  const pullRow = (pl) => `<div class="sub wrap">${esc(pl.model)}: ${pl.step === "done" ? "downloaded ✓" : pl.step === "failed" ? `failed: ${esc(pl.error || "")}` : `${esc(pl.step)}${pl.total ? ` ${pct(pl.completed, pl.total)}% of ${(pl.total / 1e9).toFixed(1)} GB` : ""}`}</div>`;
  const thisMacAdded = r.machines.some((m) => /\/\/(127\.0\.0\.1|localhost):/.test(m.url));
  box.innerHTML = `
    ${setup?.mac && (!setup.installed || installing || inst.step === "failed") ? `
      <div class="row rec"><span class="status ${inst.step === "failed" ? "status-warning" : ""}">${installing ? "…" : "!"}</span>
        <div class="main"><span class="name">${installing ? "Installing Ollama on this Mac" : "Ollama isn't installed on this Mac"}</span>
          <span class="sub wrap">${installing ? `${esc(inst.step)}${inst.step === "downloading" && inst.total ? ` ${pct(inst.bytes, inst.total)}% of ${(inst.total / 1e6).toFixed(0)} MB` : "…"}`
            : inst.step === "failed" ? `The install failed: ${esc(inst.error || "")}`
            : "The hub can download the official app from ollama.com, check Apple's signature and notarisation, install it in Applications and start it. Models are downloaded separately, below."}</span></div>
        ${installing ? "" : `<button class="pill primary" id="lai-install">${inst.step === "failed" ? "Try again" : "Install Ollama"}</button>`}</div>` : ""}
    ${setup?.installed && setup.running && !thisMacAdded ? `
      <div class="row"><span class="sub wrap">Ollama ${esc(setup.version || "")} is running on this Mac.${inst.signed_by ? ` Signed by ${esc(inst.signed_by)}.` : ""}</span>
        <button class="pill primary" id="lai-add-here">Use this Mac for Ask Home</button></div>` : ""}
    ${r.machines.map((m) => `
      <div class="row rec"><span class="status ${m.online ? "status-good" : m.online === false ? "status-warning" : ""}">${m.online ? "●" : "○"}</span>
        <div class="main"><span class="name">${esc(m.name)} <span class="sub">${esc(ROLE_LABELS[m.role] || m.role)}</span></span>
          <span class="sub wrap mono">${esc(m.url)}</span>
          <span class="sub wrap">${m.online ? `${m.models.length} model${m.models.length === 1 ? "" : "s"} · ${m.loaded.length ? `in memory: ${m.loaded.map((l) => `${esc(l.model)} ${l.memory_gb ?? "?"} GB`).join(", ")}` : "nothing in memory"}${m.busy ? " · working" : ""} · checked ${checkedAgo(m.checked)}` : m.online === false ? `Offline: ${esc(m.error || "")}` : "Not checked yet"}</span>
          ${m.models.length ? `<label class="inline"><span class="sub">Model</span><select data-machine-model="${esc(m.id)}">${m.models.map((x) => `<option ${x === m.model ? "selected" : ""}>${esc(x)}</option>`).join("")}</select></label>
          <label class="inline"><span class="sub">Role</span><select data-machine-role="${esc(m.id)}">${Object.entries(ROLE_LABELS).map(([k, v]) => `<option value="${k}" ${k === m.role ? "selected" : ""}>${esc(v)}</option>`).join("")}</select></label>` : ""}
          ${m.online ? `<div class="inline"><select data-pull-pick="${esc(m.id)}">${(setup?.suggested || []).map((x) => `<option value="${esc(x.model)}" title="${esc(x.for)}" ${m.models.includes(x.model) ? "disabled" : ""}>${esc(x.model)}${m.models.includes(x.model) ? " (have it)" : ""}</option>`).join("")}<option value="">Other…</option></select>
            <button class="pill small" data-pull="${esc(m.id)}">Download model</button></div>
            <span class="sub wrap">${(setup?.suggested || []).map((x) => `<b>${esc(x.model)}</b>: ${esc(x.for)}`).join(" · ")}</span>` : ""}
          ${pulls.filter((pl) => pl.url === m.url).map(pullRow).join("")}
        </div><button class="pill danger small" data-machine-remove="${esc(m.id)}">Remove</button></div>`).join("") || (thisMacAdded || setup?.running ? "" : `
      <div class="row"><span class="sub wrap">Run models on your own Macs with Ollama: free, and photos and questions stay in the house.
        Install Ollama, download a model (for example <span class="mono">ollama pull gemma4:12b</span>), then add the Mac here.</span></div>`)}
    <div class="row"><span class="main"><span class="name small">Find Macs running Ollama</span>
        <span class="sub wrap">Checks this Mac and every machine in your tailnet.</span>
        <label class="inline"><input type="checkbox" id="lai-lan"> <span class="sub">Also every address on the home network (a few seconds)</span></label></span>
      <button class="pill primary" id="lai-find">Find</button></div>
    <div id="lai-found"></div>
    <div class="row key-row"><input id="lai-name" placeholder="Name (e.g. MacBook Pro)" autocomplete="off">
      <input id="lai-url" placeholder="Address, e.g. 127.0.0.1:11434" autocomplete="off" spellcheck="false">
      <select id="lai-role">${Object.entries(ROLE_LABELS).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("")}</select>
      <button class="pill primary" id="lai-add">Add</button></div>
    <div class="row"><span class="sub wrap">The hub's own Mac is <span class="mono">127.0.0.1:11434</span>. For another Mac, use its Tailscale address, and on that Mac start Ollama with
      <span class="mono">OLLAMA_HOST=&lt;its Tailscale IP&gt;:11434</span> so it isn't open to the whole network (Ollama has no password).</span>
      <button class="pill small" id="lai-check">Check now</button></div>`;
  const save = async (m, patch) => {
    try { await api("PUT", `/api/ai/machines/${m.id}`, { name: m.name, url: m.url, role: m.role, model: m.model, ...patch }); toast("Saved"); }
    catch (err) { toast(err.message); }
    loadLocalAi();
    refreshChatChoices();
  };
  box.querySelectorAll("[data-machine-model]").forEach((s) => s.addEventListener("change", () => save(r.machines.find((m) => m.id === s.dataset.machineModel), { model: s.value })));
  box.querySelectorAll("[data-machine-role]").forEach((s) => s.addEventListener("change", () => save(r.machines.find((m) => m.id === s.dataset.machineRole), { role: s.value })));
  box.querySelectorAll("[data-machine-remove]").forEach((b) => b.addEventListener("click", async () => {
    if (!(await ask("Remove this machine? Queued work moves to the others.", { ok: "Remove", danger: true }))) return;
    try { await api("DELETE", `/api/ai/machines/${b.dataset.machineRemove}`); } catch (err) { toast(err.message); }
    loadLocalAi();
  }));
  $("#lai-check", box).addEventListener("click", () => loadLocalAi(true));
  $("#lai-find", box).addEventListener("click", findMachines);
  $("#lai-install", box)?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try { await api("POST", "/api/ai/setup/install"); } catch (err) { toast(err.message); }
    loadLocalAi();
  });
  $("#lai-add-here", box)?.addEventListener("click", async (e) => {
    e.target.disabled = true;
    try { await api("POST", "/api/ai/machines", { name: "This Mac (the hub)", url: "127.0.0.1:11434", role: "quick" }); toast("Added"); refreshChatChoices(); }
    catch (err) { toast(err.message); e.target.disabled = false; }
  });
  box.querySelectorAll("[data-pull]").forEach((b) => b.addEventListener("click", async () => {
    let model = box.querySelector(`[data-pull-pick="${b.dataset.pull}"]`).value;
    if (!model) model = (await askText("Model name from ollama.com/library, e.g. gemma4:12b") || "").trim();
    if (!model) return;
    try { await api("POST", `/api/ai/machines/${b.dataset.pull}/pull`, { model }); } catch (err) { toast(err.message); }
    loadLocalAi();
  }));
  // Follow an install or downloads while they run; when a download finishes, re-check that Mac's models.
  clearTimeout(localAiTimer);
  const active = installing || pulls.some((pl) => !["done", "failed"].includes(pl.step));
  const justFinished = pulls.some((pl) => pl.step === "done" && !seenPulls.has(pl.key));
  pulls.filter((pl) => pl.step === "done").forEach((pl) => seenPulls.add(pl.key));
  if (justFinished) { await api("GET", "/api/ai/machines?fresh=1").catch(() => {}); refreshChatChoices(); return; }
  if (active || inst.step === "starting") localAiTimer = setTimeout(() => loadLocalAi(inst.step === "done"), 1500);
  $("#lai-add", box).addEventListener("click", async (e) => {
    e.target.disabled = true; e.target.textContent = "Checking…";
    try {
      const url = $("#lai-url", box).value.trim();
      await api("POST", "/api/ai/machines", { name: $("#lai-name", box).value.trim() || url, url, role: $("#lai-role", box).value });
      toast("Added"); refreshChatChoices();
    } catch (err) { toast(err.message); e.target.disabled = false; e.target.textContent = "Add"; }
  });
}

async function findMachines(e) {
  const out = $("#lai-found");
  const lan = $("#lai-lan").checked;
  e.target.disabled = true; e.target.textContent = "Searching…";
  try {
    const r = await api("POST", `/api/ai/machines/discover${lan ? "?lan=1" : ""}`, undefined, { timeout: 60000 });
    out.innerHTML = `
      ${r.found.map((f, i) => `
        <div class="row rec"><span class="status status-good">●</span>
          <div class="main"><span class="name">${esc(f.name)} <span class="sub">${esc(f.source)}${f.os ? ` · ${esc(f.os)}` : ""}</span></span>
            <span class="sub mono">${esc(f.address)}</span>
            <span class="sub wrap">${f.models.length ? esc(f.models.join(", ")) : "Ollama is running but no model is downloaded yet (ollama pull gemma4:26b)"}</span></div>
          ${f.added ? `<span class="sub">Added</span>` : `
          <select data-found-role="${i}">${Object.entries(ROLE_LABELS).map(([k, v]) => `<option value="${k}" ${k === f.suggested_role ? "selected" : ""}>${esc(v)}</option>`).join("")}</select>
          <button class="pill small primary" data-found-add="${i}" ${f.models.length ? "" : "disabled"}>Add</button>`}</div>`).join("")}
      <div class="row"><span class="sub wrap">Searched ${r.searched} address${r.searched === 1 ? "" : "es"} (${r.tailnet_machines} in the tailnet) in ${r.seconds} s.
        ${r.found.length ? "" : "No Ollama found."} ${r.notes.map(esc).join(" ")}</span></div>`;
    out.querySelectorAll("[data-found-add]").forEach((b) => b.addEventListener("click", async () => {
      const f = r.found[Number(b.dataset.foundAdd)];
      b.disabled = true;
      try {
        await api("POST", "/api/ai/machines", { name: f.name, url: f.address, role: out.querySelector(`[data-found-role="${b.dataset.foundAdd}"]`).value });
        toast(`Added ${f.name}`); refreshChatChoices();
      } catch (err) { toast(err.message); b.disabled = false; }
    }));
  } catch (err) { out.innerHTML = `<div class="row"><span class="sub wrap">${esc(err.message)}</span></div>`; }
  e.target.disabled = false; e.target.textContent = "Find again";
}

// A new machine or model changes the Ask Home model lists: reload them and redraw Settings.
async function refreshChatChoices() {
  try {
    state.status = await api("GET", "/api/status");
    if (!settingsBusy()) renderSettings(); else loadLocalAi();
  } catch { loadLocalAi(); }
}

// Admin → AI jobs
view.addEventListener("click", (e) => { if (e.target.closest("[data-jobs-open]")) openJobs(); });
let jobsTimer = null, jobOpen = null;
async function openJobs() {
  sheet.classList.add("full");
  jobOpen = null;
  openSheet("AI jobs", `
    <div id="jobs"><p class="note">Loading…</p></div>
    <details class="card pad job-try"><summary class="name">Try a prompt</summary>
      <p class="note">Queues a test job. <b>Now</b> runs first on any Mac; <b>soon</b> prefers the background Mac;
        <b>when idle</b> waits until nothing else runs, the hub isn't collecting history and, on the quick Mac, nobody is using the app.</p>
      <div class="row key-row"><input id="job-prompt" placeholder="e.g. Say hello in five words" autocomplete="off">
        <select id="job-prio"><option value="1">now</option><option value="2">soon</option><option value="3">when idle</option></select>
        <button class="pill primary" id="job-add">Queue</button></div></details>`);
  sheet.addEventListener("close", () => { clearTimeout(jobsTimer); jobsTimer = null; sheet.classList.remove("full"); }, { once: true });
  $("#job-add", sheet).addEventListener("click", async (e) => {
    const prompt = $("#job-prompt", sheet).value.trim();
    if (!prompt) return;
    e.target.classList.add("busy");
    try { await api("POST", "/api/ai/jobs", { prompt, priority: Number($("#job-prio", sheet).value) }); $("#job-prompt", sheet).value = ""; toast("Queued"); }
    catch (err) { toast(err.message); }
    e.target.classList.remove("busy");
    drawJobs();
  });
  $("#jobs", sheet).addEventListener("click", async (e) => {
    const c = e.target.closest("[data-job-cancel]"), r = e.target.closest("[data-job-retry]"), o = e.target.closest("[data-job-open]"), b = e.target.closest("[data-job-back]");
    if (c) { e.stopPropagation(); await api("POST", `/api/ai/jobs/${c.dataset.jobCancel}/cancel`).catch((x) => toast(x.message)); return drawJobs(); }
    if (r) { e.stopPropagation(); await api("POST", `/api/ai/jobs/${r.dataset.jobRetry}/retry`).catch((x) => toast(x.message)); toast("Queued again"); return drawJobs(); }
    if (b) { jobOpen = null; return drawJobs(); }
    if (o) { jobOpen = Number(o.dataset.jobOpen); return drawJobs(); }
  });
  await drawJobs();
}

const secs = (s) => s == null ? "" : s >= 90 ? `${Math.floor(s / 60)} min ${Math.round(s % 60)} s` : `${Math.round(s)} s`;
const jobTook = (j) => j.started && j.finished ? (new Date(j.finished) - new Date(j.started)) / 1000 : null;
const jobClock = (iso) => iso ? new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" }) : "";
const STATUS_ICON_JOB = { running: "spinner", queued: "…", done: "✓", failed: "!", cancelled: "×" };

function jobBadge(j) {
  return j.status === "running" ? `<span class="spinner" aria-hidden="true"></span>`
    : `<span class="job-st st-${esc(j.status)}" aria-hidden="true">${STATUS_ICON_JOB[j.status] || "·"}</span>`;
}

async function drawJobs() {
  clearTimeout(jobsTimer);
  const box = $("#jobs", sheet);
  if (!box || !sheet.open) return;
  let r, machines, one;
  try {
    [r, machines, one] = await Promise.all([api("GET", "/api/ai/jobs?limit=60"), api("GET", "/api/ai/machines").catch(() => ({ machines: [] })),
      jobOpen ? api("GET", `/api/ai/jobs/${jobOpen}`).catch(() => null) : null]);
  } catch (err) { box.innerHTML = `<p class="note">${esc(err.message)}</p>`; jobsTimer = setTimeout(drawJobs, 5000); return; }
  if (!$("#jobs", sheet)) return;
  const running = r.jobs.filter((j) => j.status === "running"), queued = r.jobs.filter((j) => j.status === "queued");
  const past = r.jobs.filter((j) => !["running", "queued"].includes(j.status));
  $(".job-try", sheet).hidden = !!one;
  if (one) box.innerHTML = jobDetail(one, r.typical_s);
  else box.innerHTML = `
    <div class="job-machines">${machines.machines.map((m) => {
      const job = running.find((j) => j.machine === m.name);
      return `<div class="jm ${m.online ? "" : "off"} ${job ? "busy" : ""}">
        <span class="name">${m.online ? (job ? `<span class="live-dot pulse"></span>` : `<span class="live-dot idle"></span>`) : "○"} ${esc(m.name)}</span>
        <span class="sub">${!m.online ? "offline" : job ? `working on #${job.id}` : "idle"}${m.loaded?.length ? ` · ${esc(m.loaded.map((l) => l.model).join(", "))} in memory` : ""}</span></div>`;
    }).join("") || `<p class="note">No Mac is set up for local AI yet (More → Local AI).</p>`}</div>

    <div class="section-title"><span>Running</span><span class="small">${running.length || ""}</span></div>
    ${running.length ? running.map((j) => {
      const L = j.live || {};
      const pct = r.typical_s && L.elapsed_s != null ? Math.min(95, (L.elapsed_s / r.typical_s) * 100) : null;
      return `<div class="card pad job-live" data-job-open="${j.id}">
        <div class="job-head">${jobBadge(j)}<span class="name">${esc(j.label || j.kind)}</span><span class="sub-value">${secs(L.elapsed_s)}</span></div>
        <div class="sub">${esc(j.machine || "")} · <span class="mono">${esc(j.used_model || "")}</span> · ${esc(j.priority_label)}${j.attempts > 1 ? ` · try ${j.attempts}` : ""}</div>
        <div class="job-phase"><b>${esc(L.phase ? L.phase[0].toUpperCase() + L.phase.slice(1) : "Starting")}</b>${L.first_token_s != null ? ` · first words after ${secs(L.first_token_s)}` : ""}${L.tokens ? ` · ${L.tokens} tokens${L.tok_s ? `, ${L.tok_s}/s` : ""}` : ""}</div>
        ${pct != null ? `<div class="job-bar" title="Compared with a typical job (${secs(r.typical_s)})"><span style="width:${pct.toFixed(0)}%"></span></div>` : ""}
        ${L.tail ? `<div class="job-tail">${esc(L.tail)}<span class="caret"></span></div>` : ""}
        <div class="job-acts"><button class="pill small danger" data-job-cancel="${j.id}">Cancel</button></div></div>`;
    }).join("") : `<div class="card"><div class="row"><span class="sub">Nothing running.${r.waiting_because && queued.length ? ` ${esc(r.waiting_because)}` : ""}</span></div></div>`}

    ${queued.length ? `<div class="section-title"><span>Waiting</span><span class="small">${queued.length}</span></div>
    <div class="card">${queued.map((j) => `<button class="row job-row" data-job-open="${j.id}">
      <span class="job-pos">${j.position ?? ""}</span>
      <span class="main"><span class="name">${esc(j.label || j.kind)}</span>
        <span class="sub wrap">${esc(j.priority_label)} · queued ${esc(ago(j.created))}${j.why ? ` · ${esc(j.why)}` : ""}</span></span>
      <span class="pill small" data-job-cancel="${j.id}">Cancel</span></button>`).join("")}</div>` : ""}

    <div class="section-title"><span>Recent</span><span class="small">${["done", "failed", "cancelled"].map((k) => r.counts[k] ? `${r.counts[k]} ${k}` : "").filter(Boolean).join(" · ")}</span></div>
    <div class="card">${past.length ? past.slice(0, 30).map((j) => `<button class="row job-row" data-job-open="${j.id}">
      ${jobBadge(j)}
      <span class="main"><span class="name">${esc(j.label || j.kind)}</span>
        <span class="sub">${esc(j.machine || "")}${j.finished ? ` · ${esc(ago(j.finished))}` : ""}${jobTook(j) != null ? ` · took ${secs(jobTook(j))}` : ""}</span>
        <span class="sub job-snip">${esc(j.status === "failed" ? (j.error || "") : (j.result?.text || ""))}</span></span>
      ${icon("chevron", "ic chev")}</button>`).join("") : `<div class="row"><span class="sub">No jobs yet.</span></div>`}</div>`;
  jobsTimer = setTimeout(drawJobs, running.length || (one && ["running", "queued"].includes(one.status)) ? 1000 : 4000);
}

function jobDetail(j, typical) {
  const L = j.live || {};
  const text = j.status === "running" ? L.tail : j.result?.text;
  return `<button class="back-link" data-job-back>${icon("chevron", "ic back")} All jobs</button>
    <div class="card pad">
      <div class="job-head">${jobBadge(j)}<span class="name">#${j.id} ${esc(j.label || j.kind)}</span></div>
      <div class="sub">${esc(j.status)}${j.status === "queued" && j.position ? ` · number ${j.position} in line` : ""} · ${esc(j.priority_label)}
        ${j.machine ? ` · ${esc(j.machine)}` : ""}${j.used_model || j.model ? ` · <span class="mono">${esc(j.used_model || j.model)}</span>` : ""}</div>
      ${j.status === "queued" && j.why ? `<p class="note">Waiting: ${esc(j.why)}</p>` : ""}
      ${j.status === "running" ? `<div class="job-phase"><b>${esc(L.phase || "starting")}</b> · ${secs(L.elapsed_s)}${L.tokens ? ` · ${L.tokens} tokens${L.tok_s ? `, ${L.tok_s}/s` : ""}` : ""}${typical ? ` · typical job ${secs(typical)}` : ""}</div>` : ""}
      <div class="job-acts">${["queued", "running"].includes(j.status) ? `<button class="pill small danger" data-job-cancel="${j.id}">Cancel</button>` : ""}
        ${["failed", "cancelled"].includes(j.status) ? `<button class="pill small primary" data-job-retry="${j.id}">Retry</button>` : ""}</div>
    </div>
    ${j.error ? `<div class="error">${esc(j.error)}</div>` : ""}
    <div class="section-title"><span>Asked</span>${j.has_image ? `<span class="small">with a photo</span>` : ""}</div>
    <div class="card pad job-text">${esc(j.prompt || "(not saved)")}</div>
    ${text ? `<div class="section-title"><span>${j.status === "running" ? "Writing…" : "Answer"}</span>
      <span class="small">${j.result?.tokens ? `${j.result.tokens} tokens` : ""}${j.result?.first_token_s != null ? ` · first words after ${secs(j.result.first_token_s)}` : ""}</span></div>
      <div class="card pad job-text">${esc(text)}${j.status === "running" ? `<span class="caret"></span>` : ""}</div>` : ""}
    <div class="section-title"><span>Timeline</span></div>
    <div class="card">${(j.events || []).map(([t, what]) => `<div class="row job-ev"><span class="sub-value mono">${esc(jobClock(t))}</span>
      <span class="main"><span class="sub wrap">${esc(what)}</span></span></div>`).join("") || `<div class="row"><span class="sub">No timeline for jobs from before this update.</span></div>`}</div>`;
}
