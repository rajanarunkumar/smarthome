// ---------- Admin → Data: every stored table as a grid (sort, filter, group, columns, CSV), and a backup check ----------
const grid = { table: null, sort: null, dir: "desc", filters: {}, q: "", group: "", aggs: {}, hidden: new Set(), offset: 0, limit: 100, info: null };
const fmtCell = (v) => (v == null ? "" : typeof v === "number" ? v.toLocaleString(undefined, { maximumFractionDigits: 3 }) : String(v));
view.addEventListener("click", (e) => { if (e.target.closest("[data-data-open]")) openData(); });

async function openData() {
  sheet.classList.remove("wide");
  openSheet("Stored data", `<p class="note">Loading…</p>`);
  let r;
  try { r = await api("GET", "/api/admin/data"); } catch (err) { $(".sheet-body", sheet).innerHTML = `<p class="note">${esc(err.message)}</p>`; return; }
  const groups = [...new Set(r.tables.map((t) => t.group))];
  const last = (r.backups || []).find((b) => b.ok);
  $(".sheet-body", sheet).innerHTML = `
    <p class="note">Everything the hub keeps on this Mac, which is what each backup contains. Tap a table to browse it.
      ${r.backup_configured ? (last ? `Last backup to S3: ${esc(new Date(last.at).toLocaleString())}.` : "No successful backup to S3 yet.") : "Backups to S3 aren't set up (Settings → Backup)."}</p>
    <div class="inline"><button class="pill primary" id="data-verify">Check the backup</button></div>
    <div id="data-verify-out"></div>
    ${groups.map((g) => `<div class="section-title"><span>${esc(g)}</span></div><div class="card">${r.tables.filter((t) => t.group === g).map((t) => `
      <button class="row data-table" ${t.hidden ? "disabled" : `data-table="${esc(t.table)}"`}>
        <span class="main"><span class="name small mono">${esc(t.table)}</span>
          <span class="sub">${t.from ? `${esc(String(t.from).slice(0, 16))} → ${esc(String(t.to).slice(0, 16))}` : t.hidden ? "sign-in data: counted, not shown" : ""}</span></span>
        <span class="sub-value">${t.rows.toLocaleString()} rows</span></button>`).join("")}</div>`).join("")}`;
  sheet.querySelectorAll("[data-table]").forEach((b) => b.addEventListener("click", () => openGrid(b.dataset.table)));
  $("#data-verify", sheet).addEventListener("click", verifyBackup);
}

async function verifyBackup(e) {
  const out = $("#data-verify-out", sheet);
  e.target.disabled = true; e.target.textContent = "Building and checking…";
  try {
    const v = await api("POST", "/api/admin/data/verify", undefined, { timeout: 120000 });
    const bad = v.tables.filter((t) => !t.ok);
    out.innerHTML = `<div class="card"><div class="row rec"><span class="status ${v.ok ? "status-good" : "status-warning"}">${v.ok ? "✓" : "!"}</span>
      <div class="main"><span class="name">${v.ok ? "The backup is complete and opens with this Mac's key" : "The backup check found a problem"}</span>
      <span class="sub wrap">${v.tables.length} tables, ${(v.encrypted_bytes / 1048576).toFixed(1)} MB encrypted; settings ${v.has_settings ? "included" : "<b>missing</b>"};
        photos ${v.photos} of ${v.photos_live}; database check ${v.integrity ? "ok" : "<b>failed</b>"}.
        ${bad.length ? `Different: ${bad.map((t) => `${esc(t.table)} (${t.live} live, ${t.backup ?? "missing"} in backup)`).join(", ")}.` : ""}
        This checks what tonight's upload will contain; keep the recovery key (Settings → Backup) somewhere safe, since it's the only way to open a backup.</span></div></div></div>`;
  } catch (err) { out.innerHTML = `<p class="note">${esc(err.message)}</p>`; }
  e.target.disabled = false; e.target.textContent = "Check again";
}

function gridParams(extra = {}) {
  const p = new URLSearchParams({ offset: grid.offset, limit: grid.limit, dir: grid.dir, ...extra });
  if (grid.sort) p.set("sort", grid.sort);
  if (grid.q) p.set("q", grid.q);
  const f = Object.fromEntries(Object.entries(grid.filters).filter(([, v]) => v.trim()));
  if (Object.keys(f).length) p.set("filters", JSON.stringify(f));
  if (grid.group) { p.set("group", grid.group); if (Object.keys(grid.aggs).length) p.set("aggs", JSON.stringify(grid.aggs)); }
  return p;
}

function openGrid(table) {
  Object.assign(grid, { table, sort: null, dir: "desc", filters: {}, q: "", group: "", aggs: {}, hidden: new Set(), offset: 0, info: null });
  sheet.classList.add("wide");
  openSheet(table, `<div id="grid"></div>`);
  sheet.addEventListener("close", () => sheet.classList.remove("wide"), { once: true });
  loadGrid();
}

let gridSeq = 0;
async function loadGrid(focus) {
  const seq = ++gridSeq;
  let r;
  try { r = await api("GET", `/api/admin/data/${encodeURIComponent(grid.table)}?${gridParams()}`, undefined, { timeout: 30000 }); }
  catch (err) { toast(err.message); return; }
  if (seq !== gridSeq) return;
  if (!grid.group) grid.info = r;            // the plain table's columns, for group-by choices
  drawGrid(r, focus);
}

function drawGrid(r, focus) {
  const box = $("#grid", sheet);
  if (!box) return;
  const base = grid.info || r;
  const cols = r.columns, shown = cols.map((c, i) => [c, i]).filter(([c]) => grid.group || !grid.hidden.has(c));
  const masked = new Set(r.masked || []);
  const numeric = new Set(base.numeric || []);
  const groupable = base.all_columns.filter((c) => !masked.has(c));
  const arrow = (c) => (grid.sort === c ? (grid.dir === "asc" ? " ▲" : " ▼") : "");
  box.innerHTML = `
    <div class="grid-bar">
      <input type="search" id="g-q" placeholder="Search all columns" value="${esc(grid.q)}">
      <label class="inline"><span class="sub">Group by</span><select id="g-group"><option value="">none</option>
        ${groupable.map((c) => `<option ${c === grid.group ? "selected" : ""}>${esc(c)}</option>`).join("")}</select></label>
      <details class="g-cols"><summary class="pill small">Columns</summary><div class="g-pop">
        ${base.all_columns.map((c) => `<label><input type="checkbox" data-col="${esc(c)}" ${grid.hidden.has(c) ? "" : "checked"}> ${esc(c)}</label>`).join("")}</div></details>
      <select id="g-limit">${[50, 100, 250, 500].map((n) => `<option ${n === grid.limit ? "selected" : ""}>${n}</option>`).join("")}</select>
      <a class="pill small" id="g-csv" href="/api/admin/data/${encodeURIComponent(grid.table)}.csv?${gridParams({ offset: 0 })}" download>CSV</a>
    </div>
    ${grid.group ? `<div class="grid-bar">${[...numeric].filter((c) => c !== grid.group).map((c) => `
      <label class="inline"><span class="sub mono">${esc(c)}</span><select data-agg="${esc(c)}"><option value="">–</option>
        ${["sum", "avg", "min", "max"].map((f) => `<option ${grid.aggs[c] === f ? "selected" : ""}>${f}</option>`).join("")}</select></label>`).join("") || `<span class="sub">No number columns to sum or average.</span>`}</div>` : ""}
    <div class="grid-wrap"><table class="data-grid"><thead>
      <tr>${shown.map(([c]) => `<th data-sort="${esc(c)}" class="${numeric.has(c) || c === "count" || /\(/.test(c) ? "num" : ""}${masked.has(c) ? " masked" : ""}">${esc(c)}${arrow(c)}</th>`).join("")}</tr>
      ${grid.group ? "" : `<tr class="g-filters">${shown.map(([c]) => `<th>${masked.has(c) ? "" : `<input data-filter="${esc(c)}" value="${esc(grid.filters[c] || "")}" placeholder="filter" title="abc contains · =abc · !=abc · >5 · <=5 · empty · !empty">`}</th>`).join("")}</tr>`}
    </thead><tbody>${r.rows.map((row) => `<tr>${shown.map(([c, i]) => `<td class="${typeof row[i] === "number" ? "num" : ""}" title="${esc(fmtCell(row[i]))}">${esc(fmtCell(row[i]))}</td>`).join("")}</tr>`).join("") || `<tr><td colspan="${shown.length}" class="sub">No rows match.</td></tr>`}</tbody></table></div>
    <div class="grid-bar"><span class="sub">${r.total ? `${(r.offset + 1).toLocaleString()}–${Math.min(r.offset + r.rows.length, r.offset + r.limit).toLocaleString()} of ${r.total.toLocaleString()}` : "0 rows"}${grid.group ? ` groups by ${esc(grid.group)}` : ""}${grid.group && Object.values(grid.filters).some((v) => v.trim()) ? ` · filtered: ${esc(Object.entries(grid.filters).filter(([, v]) => v.trim()).map(([c, v]) => `${c} ${v}`).join(", "))}` : ""}${masked.size ? ` · masked: ${esc([...masked].join(", "))}` : ""}</span>
      <button class="pill small" id="g-prev" ${r.offset ? "" : "disabled"}>‹ Prev</button>
      <button class="pill small" id="g-next" ${r.offset + r.rows.length < r.total ? "" : "disabled"}>Next ›</button></div>`;

  box.querySelectorAll("[data-sort]").forEach((th) => th.addEventListener("click", () => {
    const c = th.dataset.sort;
    if (masked.has(c)) return;
    if (grid.sort !== c) { grid.sort = c; grid.dir = "desc"; } else if (grid.dir === "desc") grid.dir = "asc"; else { grid.sort = null; grid.dir = "desc"; }
    grid.offset = 0; loadGrid();
  }));
  const refilter = debounce((input) => { grid.filters[input.dataset.filter] = input.value; grid.offset = 0; loadGrid(input.dataset.filter); }, 400);
  box.querySelectorAll("[data-filter]").forEach((input) => input.addEventListener("input", () => refilter(input)));
  const research = debounce((v) => { grid.q = v; grid.offset = 0; loadGrid("__q"); }, 400);
  $("#g-q", box).addEventListener("input", (e) => research(e.target.value));
  $("#g-group", box).addEventListener("change", (e) => { grid.group = e.target.value; grid.aggs = {}; grid.sort = null; grid.offset = 0; loadGrid(); });
  box.querySelectorAll("[data-agg]").forEach((s) => s.addEventListener("change", () => {
    if (s.value) grid.aggs[s.dataset.agg] = s.value; else delete grid.aggs[s.dataset.agg];
    loadGrid();
  }));
  box.querySelectorAll("[data-col]").forEach((cb) => cb.addEventListener("change", () => {
    if (cb.checked) grid.hidden.delete(cb.dataset.col); else grid.hidden.add(cb.dataset.col);
    drawGrid(r);
    box.querySelector(".g-cols")?.setAttribute("open", "");
  }));
  $("#g-limit", box).addEventListener("change", (e) => { grid.limit = Number(e.target.value); grid.offset = 0; loadGrid(); });
  $("#g-prev", box).addEventListener("click", () => { grid.offset = Math.max(0, grid.offset - grid.limit); loadGrid(); });
  $("#g-next", box).addEventListener("click", () => { grid.offset += grid.limit; loadGrid(); });
  if (focus) {                            // keep typing in the box that triggered the reload
    const el = focus === "__q" ? $("#g-q", box) : box.querySelector(`[data-filter="${CSS.escape(focus)}"]`);
    if (el) { el.focus(); el.setSelectionRange(el.value.length, el.value.length); }
  }
}
