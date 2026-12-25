// ---------- Settings → Camera (the DeepLens running hubcam) ----------
let cameraOnlyImportant = false;
function cameraCard() {
  queueMicrotask(loadCamera);
  return `<div class="section-title"><span>Camera</span></div><div class="card" id="camera-card"><div class="row"><span class="sub">Loading…</span></div></div>`;
}

const camWhen = (t) => new Date(t).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });
function camBadges(e) {
  const b = [];
  if (e.people) b.push(`${e.people} ${e.people === 1 ? "person" : "people"}`);
  if (e.vehicles) b.push(`${e.vehicles} vehicle${e.vehicles === 1 ? "" : "s"}`);
  if (e.animals) b.push(`${e.animals} animal${e.animals === 1 ? "" : "s"}`);
  if (e.package) b.push("package");
  return b.join(" · ");
}

async function loadCamera() {
  const box = $("#camera-card");
  if (!box) return;
  let r;
  try { r = await api("GET", `/api/camera?limit=30${cameraOnlyImportant ? "&important=1" : ""}`); }
  catch (err) { box.innerHTML = `<div class="row"><span class="sub">${esc(err.message)}</span></div>`; return; }
  if (!r.configured) {
    box.innerHTML = `
      <div class="row"><span class="sub wrap">Use the DeepLens as a motion camera. It watches for movement itself; each snapshot is then checked by your
        local AI (Settings → Local AI) for people, vehicles, animals and packages. Install hubcam on it once from the Mac:
        <span class="mono">scripts/install-deeplens.sh aws_cam@&lt;its address&gt;</span> (README → “DeepLens camera”), then enter what it prints.</span></div>
      <div class="row key-row"><input id="cam-addr" placeholder="Address, e.g. 10.0.0.40" autocomplete="off" spellcheck="false">
        <input type="password" id="cam-token" placeholder="Token from the install" autocomplete="off" spellcheck="false">
        <button class="pill primary" id="cam-connect">Connect</button></div>`;
    $("#cam-connect", box).addEventListener("click", async (e) => {
      e.target.disabled = true;
      try { await api("PUT", "/api/camera", { address: $("#cam-addr", box).value.trim(), token: $("#cam-token", box).value.trim() }); toast("Camera connected"); loadCamera(); }
      catch (err) { toast(err.message); e.target.disabled = false; }
    });
    return;
  }
  box.innerHTML = `
    <div class="row rec"><span class="status ${r.connected ? "status-good" : r.connected === false ? "status-warning" : ""}">${r.connected ? "●" : "○"}</span>
      <div class="main"><span class="name">DeepLens</span><span class="sub mono">${esc(r.url)}</span>
        <span class="sub wrap">${r.connected ? "Watching for motion." : r.connected === false ? `Not reachable: ${esc(r.error || "")}. The hub keeps trying.` : "Connecting…"}</span></div>
      <button class="pill danger small" id="cam-off">Disconnect</button></div>
    <div class="row"><img id="cam-snap" alt="Latest picture from the camera" style="width:100%;border-radius:12px;background:var(--bg);min-height:120px"
      src="/api/camera/snapshot.jpg?ts=${Date.now()}" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'sub',textContent:'No picture right now.'}))"></div>
    <div class="row"><label class="inline"><input type="checkbox" id="cam-important" ${cameraOnlyImportant ? "checked" : ""}> <span class="sub">Only people, vehicles and packages</span></label>
      <button class="pill small" id="cam-refresh">Refresh</button></div>
    ${r.events.map((e) => `
      <div class="row rec">${e.has_image ? `<img src="/api/camera/events/${e.id}.jpg" alt="" loading="lazy" style="width:96px;height:54px;object-fit:cover;border-radius:8px;flex:none" data-cam-open="${e.id}">` : ""}
        <div class="main"><span class="name small">${esc(camWhen(e.t))}${e.important ? ` <span class="sub"><b>· important</b></span>` : ""}</span>
          <span class="sub wrap">${e.analysed ? esc(e.summary || "") : e.job_id ? "Waiting for the local AI…" : "Motion (set up Local AI to say what it was)"}</span>
          ${camBadges(e) ? `<span class="sub">${esc(camBadges(e))}</span>` : ""}</div></div>`).join("") || `<div class="row"><span class="sub">No motion yet.</span></div>`}`;
  $("#cam-off", box).addEventListener("click", async () => {
    if (!(await ask("Disconnect the camera? Its saved snapshots stay until they expire after 7 days.", { ok: "Disconnect", danger: true }))) return;
    try { await api("DELETE", "/api/camera"); } catch (err) { toast(err.message); }
    loadCamera();
  });
  $("#cam-refresh", box).addEventListener("click", loadCamera);
  $("#cam-important", box).addEventListener("change", (e) => { cameraOnlyImportant = e.target.checked; loadCamera(); });
  box.querySelectorAll("[data-cam-open]").forEach((img) => img.addEventListener("click", () => {
    const e = r.events.find((x) => String(x.id) === img.dataset.camOpen);
    openSheet(camWhen(e.t), `<img src="/api/camera/events/${e.id}.jpg" alt="" style="width:100%;border-radius:12px">
      <p class="note">${esc(e.summary || "")}${camBadges(e) ? ` (${esc(camBadges(e))})` : ""}</p>`);
  }));
}
