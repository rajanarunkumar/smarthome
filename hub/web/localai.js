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
let jobsTimer = null;
async function openJobs() {
  sheet.classList.add("wide");
  openSheet("AI jobs", `<div id="jobs"></div>`);
  sheet.addEventListener("close", () => { clearInterval(jobsTimer); jobsTimer = null; sheet.classList.remove("wide"); }, { once: true });
  await drawJobs(true);
  jobsTimer = setInterval(drawJobs, 3000);
}

async function drawJobs(first = false) {
  const box = $("#jobs", sheet);
  if (!box) { clearInterval(jobsTimer); return; }
  let r;
  try { r = await api("GET", "/api/ai/jobs?limit=60"); } catch (err) { box.innerHTML = `<p class="note">${esc(err.message)}</p>`; return; }
  const c = r.counts || {};
  const keep = first ? null : { prompt: $("#job-prompt", box)?.value, prio: $("#job-prio", box)?.value, focus: document.activeElement?.id };
  box.innerHTML = `
    <p class="note">Work for the local Macs. <b>Now</b> runs first, <b>soon</b> goes to the background Mac,
      <b>when idle</b> waits until nothing else is running, the hub isn't collecting history and, on the quick Mac, nobody is using the app.</p>
    <div class="inline"><span class="sub">${["running", "queued", "done", "failed", "cancelled"].map((k) => `${k} ${c[k] || 0}`).join(" · ")}</span></div>
    ${r.waiting_because ? `<p class="note">Queued work is waiting: ${esc(r.waiting_because)}</p>` : ""}
    <div class="row key-row"><input id="job-prompt" placeholder="Try a prompt, e.g. “Say hello in five words”" autocomplete="off">
      <select id="job-prio"><option value="1">now</option><option value="2">soon</option><option value="3">when idle</option></select>
      <button class="pill primary" id="job-add">Queue</button></div>
    <div class="grid-wrap"><table class="data-grid"><thead><tr><th>#</th><th>Job</th><th>Priority</th><th>Status</th><th>Machine</th><th>Model</th><th>Took</th><th>Result</th><th></th></tr></thead><tbody>
      ${r.jobs.map((j) => {
        const took = j.started && j.finished ? `${Math.round((new Date(j.finished) - new Date(j.started)) / 1000)} s` : j.status === "running" ? "…" : "";
        return `<tr><td class="num">${j.id}</td><td title="${esc(j.label || "")}">${esc(j.label || j.kind)}</td><td>${esc(j.priority_label)}</td>
          <td>${esc(j.status)}${j.attempts > 1 ? ` (try ${j.attempts})` : ""}</td><td>${esc(j.machine || "")}</td><td class="mono">${esc(j.used_model || j.model || "")}</td><td class="num">${took}</td>
          <td title="${esc(j.result?.text || j.error || "")}">${esc((j.result?.text || j.error || "").slice(0, 120))}</td>
          <td>${["queued", "running"].includes(j.status) ? `<button class="pill small" data-job-cancel="${j.id}">Cancel</button>` : ["failed", "cancelled"].includes(j.status) ? `<button class="pill small" data-job-retry="${j.id}">Retry</button>` : ""}</td></tr>`;
      }).join("") || `<tr><td colspan="9" class="sub">No jobs yet.</td></tr>`}</tbody></table></div>`;
  if (keep) {
    if (keep.prompt) $("#job-prompt", box).value = keep.prompt;
    if (keep.prio) $("#job-prio", box).value = keep.prio;
    if (keep.focus === "job-prompt") $("#job-prompt", box).focus();
  }
  $("#job-add", box).addEventListener("click", async () => {
    const prompt = $("#job-prompt", box).value.trim();
    if (!prompt) return;
    try { await api("POST", "/api/ai/jobs", { prompt, priority: Number($("#job-prio", box).value) }); $("#job-prompt", box).value = ""; } catch (err) { toast(err.message); }
    drawJobs(true);
  });
  box.querySelectorAll("[data-job-cancel]").forEach((b) => b.addEventListener("click", async () => { await api("POST", `/api/ai/jobs/${b.dataset.jobCancel}/cancel`).catch((e) => toast(e.message)); drawJobs(true); }));
  box.querySelectorAll("[data-job-retry]").forEach((b) => b.addEventListener("click", async () => { await api("POST", `/api/ai/jobs/${b.dataset.jobRetry}/retry`).catch((e) => toast(e.message)); drawJobs(true); }));
}
