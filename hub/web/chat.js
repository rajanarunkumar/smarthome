// ---------- chat: ask the home in plain language ----------
// Device changes happen straight away; renames, rooms and schedules come back as a plan to apply.
const chatState = { id: null, items: [], busy: false, model: "" };   // model "" = pick automatically
const CHAT_IDEAS = [
  ["power", "What's on right now?", "Lights, speakers, anything running"],
  ["light", "Turn off all the lights downstairs", "Changes happen straight away"],
  ["thermostat", "Set the thermostat to 70", "Heat or cool, whichever it's on"],
  ["list", "Review my device names", "Comes back as a plan to approve"],
  ["sprinkler", "Review my schedules", "Sprinklers, pool and lights"],
  ["sparkle", "What can you do?", "The things Ask Home can change"],
];

// Replies are plain text: keep line breaks, turn "- " lines into a list and **x** into bold (after escaping).
function chatText(t) {
  const lines = esc(t || "").split("\n");
  let html = "", list = false;
  for (const line of lines) {
    const m = line.match(/^\s*(?:[-•*]|\d+[.)])\s+(.*)$/);
    if (m) { if (!list) { html += "<ul>"; list = true; } html += `<li>${m[1]}</li>`; continue; }
    if (list) { html += "</ul>"; list = false; }
    html += line.trim() ? `<p>${line}</p>` : "";
  }
  if (list) html += "</ul>";
  return html.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
}

function describeChange(st) {
  const words = {
    on: (v) => (v ? "on" : "off"), locked: () => "locked", brightness: (v) => `brightness ${v}%`, volume: (v) => `volume ${v}`,
    muted: (v) => (v ? "muted" : "unmuted"), heat_f: (v) => `heat to ${v}°`, cool_f: (v) => `cool to ${v}°`,
    thermostat_mode: (v) => ({ HEAT: "Heat", COOL: "Cool", HEATCOOL: "Heat · Cool", OFF: "Off" }[v] || v), eco: (v) => (v ? "Eco on" : "Eco off"),
    minutes: (v) => `for ${v} min`, zone: (v) => `zone ${v}`, rain_delay_days: (v) => (v ? `rain delay ${v} day(s)` : "rain delay off"),
    fan_minutes: (v) => (v ? `fan for ${v} min` : "fan auto"), level: (v) => `speed ${v}`, color: (v) => `colour ${v}`,
  };
  return Object.entries(st).map(([k, v]) => (words[k] ? words[k](v) : `${k.replace(/_/g, " ")} ${v}`)).join(", ");
}

function chatItemHtml(item, index) {
  if (item.role === "user") return `<div class="chat-msg me">${esc(item.text)}</div>`;
  if (item.role === "error") return `<div class="chat-msg err">${esc(item.text)}</div>`;
  const done = (item.done || []).map((d) => `<li>${esc(d.name)}: ${esc(describeChange(d.state))}</li>`).join("");
  const plan = item.plan;
  const planHtml = plan ? `
    <div class="card chat-plan" data-plan="${esc(plan.id)}" data-index="${index}">
      <div class="row"><div class="main"><span class="name small">${esc(plan.summary || "Proposed changes")}</span>
        <span class="sub">${plan.changes.length} change(s). Untick any you don't want.</span></div></div>
      ${plan.changes.map((c, i) => `
        <label class="row"><input type="checkbox" data-change="${i}" ${item.applied ? "disabled" : "checked"}>
          <span class="main"><span class="name small">${esc(c.label)}</span>${c.reason ? `<span class="sub wrap">${esc(c.reason)}</span>` : ""}</span>
          ${item.results ? `<span class="sub-value">${item.results[i] == null ? "skipped" : item.results[i].ok ? "✓" : "failed"}</span>` : ""}</label>`).join("")}
      ${(plan.problems || []).length ? `<div class="row"><span class="sub wrap">Left out: ${esc(plan.problems.join("; "))}</span></div>` : ""}
      ${item.applied ? "" : `<div class="row"><button class="pill primary" data-apply>Apply</button></div>`}
    </div>` : "";
  const by = item.model_label ? `<div class="chat-by">${esc(item.model_label)}${item.mode === "thorough" ? " · thorough" : ""}</div>` : "";
  return `<div class="chat-msg bot">${chatText(item.text)}${done ? `<ul class="chat-done">${done}</ul>` : ""}${by}</div>${planHtml}`;
}

function renderChat() {
  const log = $("#chat-log", sheet);
  if (!log) return;
  log.innerHTML = chatState.items.length ? chatState.items.map(chatItemHtml).join("")
    : `<div class="chat-hello"><span class="chat-hello-ic">${icon("sparkle")}</span>
         <h3>What can I do for the house?</h3>
         <p class="note">Ask in your own words. Lights, speakers, the thermostat and sprinklers change straight away. Renaming, rooms and schedules come back as a plan you approve. Unlocking isn't possible from here.</p></div>
       <div class="chat-ideas">${CHAT_IDEAS.map(([ic, t, sub]) => `<button class="chat-idea" data-idea="${esc(t)}">${icon(ic)}<span><b>${esc(t)}</b><small>${esc(sub)}</small></span></button>`).join("")}</div>`;
  if (chatState.busy) log.insertAdjacentHTML("beforeend", `<div class="chat-msg bot typing" aria-label="Thinking"><i></i><i></i><i></i></div>`);
  log.scrollTop = chatState.items.length ? log.scrollHeight : 0;
  const send = $("#chat-send", sheet);
  if (send) send.disabled = chatState.busy;
  const fresh = $("#chat-new", sheet);
  if (fresh) fresh.hidden = !chatState.items.length;
  log.querySelectorAll("[data-idea]").forEach((b) => b.addEventListener("click", () => chatSend(b.dataset.idea)));
  log.querySelectorAll("[data-apply]").forEach((b) => b.addEventListener("click", () => chatApply(b.closest("[data-plan]"))));
}

async function chatSend(text) {
  text = (text || "").trim();
  if (!text || chatState.busy) return;
  chatState.items.push({ role: "user", text });
  chatState.busy = true;
  renderChat();
  try {
    const r = await api("POST", "/api/chat", { message: text, conversation_id: chatState.id, model: chatState.model || null });
    chatState.id = r.conversation_id;
    chatState.items.push({ role: "bot", text: r.reply, done: r.done, plan: r.plan, model_label: r.model_label, mode: r.mode });
  } catch (err) {
    chatState.items.push({ role: "error", text: err.message });
  }
  chatState.busy = false;
  renderChat();
}

async function chatApply(card) {
  const item = chatState.items[Number(card.dataset.index)];
  const only = [...card.querySelectorAll("[data-change]")].filter((c) => c.checked).map((c) => Number(c.dataset.change));
  if (!only.length) { toast("Nothing ticked"); return; }
  const btn = card.querySelector("[data-apply]");
  btn.disabled = true; btn.textContent = "Applying…";
  try {
    const r = await api("POST", `/api/chat/plans/${encodeURIComponent(card.dataset.plan)}/apply`, { only });
    item.applied = true;
    item.results = item.plan.changes.map((_, i) => (only.includes(i) ? r.results[only.indexOf(i)] : null));
    const failed = r.results.filter((x) => !x.ok).length;
    toast(failed ? `${r.results.length - failed} applied, ${failed} failed` : `${r.results.length} change(s) applied`);
  } catch (err) { toast(err.message); btn.disabled = false; btn.textContent = "Apply"; }
  renderChat();
}

async function openChat() {
  if (!state.status?.chat) { try { state.status = await api("GET", "/api/status"); } catch {} }
  const c = state.status?.chat || {};
  const label = (id) => ((c.available || []).find((m) => m.id === id)?.label || id || "").split(" · ")[0];
  const auto = c.models && label(c.models.quick) ? `Auto (${label(c.models.quick)})` : "Auto";
  sheet.innerHTML = `
    <div class="sheet-head chat-head"><h2>Ask Home</h2>
      <select id="chat-model" class="chat-model-pick" aria-label="Model" title="${esc(c.models ? `Auto: ${label(c.models.quick)}; ${label(c.models.thorough)} for reviews` : "Pick a model")}">
        <option value="">${esc(auto)}</option>
        ${(c.available || []).map((m) => `<option value="${esc(m.id)}" ${m.id === chatState.model ? "selected" : ""}>${esc(m.label)}</option>`).join("")}
      </select>
      <button class="pill" id="chat-new" hidden>New</button>
      <button class="pill" data-close>Done</button></div>
    <div class="sheet-body chat-body">
      <div id="chat-log" class="chat-log" aria-live="polite"></div>
      <form id="chat-form" class="chat-form">
        <textarea id="chat-input" rows="1" placeholder="Ask Home anything…" autocomplete="off" enterkeyhint="send" maxlength="2000" aria-label="Message"></textarea>
        <button class="chat-send" id="chat-send" type="submit" aria-label="Send"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button>
      </form>
    </div>`;
  sheet.classList.add("full", "chat");
  sheet.addEventListener("close", () => sheet.classList.remove("full", "chat"), { once: true });
  if (!sheet.open) sheet.showModal();
  renderChat();
  const input = $("#chat-input", sheet);
  const grow = () => { input.style.height = "auto"; input.style.height = `${Math.min(input.scrollHeight, 160)}px`; };
  const submit = () => { if (chatState.busy) return; const t = input.value; input.value = ""; grow(); chatSend(t); };
  input.addEventListener("input", grow);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
  $("#chat-form", sheet).addEventListener("submit", (e) => { e.preventDefault(); submit(); });
  $("#chat-model", sheet)?.addEventListener("change", (e) => { chatState.model = e.target.value; });
  $("#chat-new", sheet).addEventListener("click", () => { chatState.id = null; chatState.items = []; renderChat(); input.focus(); });
  if (matchMedia("(hover: hover)").matches) input.focus();
}

// Laptop: ⌘K or Ctrl+K opens Ask Home from anywhere
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k" && !sheet.open) { e.preventDefault(); openChat(); }
});
$("#chat-open")?.addEventListener("click", openChat);
