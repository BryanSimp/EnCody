// Reencoder UI: plain JS, no build step.
const $ = (s) => document.querySelector(s);
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
let settings = {};
let browsePath = "";
let tab = "queue";
const picked = new Set();  // files ticked on the Needs review tab
let reviewRows = [];

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function bytes(n) {
  n = Number(n || 0);
  const u = ["B", "KB", "MB", "GB", "TB", "PB"];
  let i = 0;
  while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return n.toFixed(i < 2 ? 0 : i < 4 ? 1 : 2) + " " + u[i];
}
function dur(s) {
  if (s === null || s === undefined) return "unknown";
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h}h ${m}m` : m ? `${m}m` : `${s}s`;
}
function when(ts) { return ts ? new Date(ts * 1000).toLocaleString() : ""; }

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  return r.json();
}

// ---- status ----
async function refreshState() {
  const st = await api("/api/state");
  settings = st.settings;
  const c = st.counts, q = st.queue;
  $("#cards").innerHTML = [
    ["Total files", c.total], ["Done", c.done], ["To do", c.todo], ["Failed", c.failed], ["Skipped", c.skipped],
    ["CPU (server)", st.system.cpu == null ? "-" : st.system.cpu.toFixed(0) + "%"],
    ["RAM (server)", st.system.ram_total ? `${bytes(st.system.ram_used)} / ${bytes(st.system.ram_total)}` : "-"],
    ["GPU encoder", st.system.gpu.video == null ? (st.jobs.length ? "measuring" : "idle") : st.system.gpu.video.toFixed(0) + "%"],
    ["Space saved", bytes(st.total_saved)], ["Queue size", bytes(q.bytes)],
    ["Queue ETA", !q.files ? "nothing left" : q.eta ? dur(q.eta) + (q.windows ? ` (${q.windows} ${q.windows_label})` : "") : "after first file"],
    ...(st.cleanup.configured || st.cleanup.freed_total ? [["Downloads cleaned", bytes(st.cleanup.freed_total)]] : []),
  ].map(([k, v]) => `<div class="card"><div class="k">${k}</div><div class="v">${esc(v)}</div></div>`).join("");

  $("#review-count").textContent = c.review ? `(${c.review})` : "";

  const w = st.window;
  let txt = st.settings.dry_run ? "<b class='warn'>DRY RUN is on</b> - nothing will be changed. " : "";
  if (st.manual) txt += "Running now (manual). ";
  else if (w.open && w.stopped) txt += "Stopped for this window. ";
  else if (w.open) txt += `Window open until ${new Date(w.end).toLocaleTimeString()}. `;
  else if (st.throttled) txt += `Daytime mode: throttled to ${st.settings.daytime_limit_pct}%. `;
  else txt += w.next ? `Next window: ${new Date(w.next).toLocaleString()}. ` : "Schedule off. ";
  if (st.scanning) txt += "Scanning... ";
  if (st.jellyfin_busy) txt += "Paused: Jellyfin is transcoding. ";
  $("#window").innerHTML = txt;

  $("#jobs").innerHTML = st.jobs.map((j) => `
    <div class="job">
      <div><b>${esc(j.display)}</b> <span class="muted">${esc(j.codec)} ${esc(j.res)} ${bytes(j.size)}${j.remux ? " (video copied)" : ` | decode: ${esc(j.decode === "cpu" ? "CPU" : j.decode)}`}</span></div>
      <div class="bar"><div style="width:${j.percent}%"></div></div>
      <div class="muted">${j.phase === "verifying" ? "verifying..." : j.phase === "measuring" ? `measuring volume ${j.percent}%` : `${j.percent}% | ${Math.round(j.fps)} fps | ${j.speed.toFixed(1)}x | file ETA ${dur(j.eta)}`}${st.jellyfin_busy ? " | PAUSED (Jellyfin)" : st.throttled ? ` | throttled ${st.settings.daytime_limit_pct}%` : ""}</div>
    </div>`).join("");
}

// ---- tables ----
async function refreshTab() {
  if (tab === "queue") {
    const rows = await api("/api/files?status=todo&limit=300");
    $("#queue").innerHTML = rows.map((r) => `<tr><td>${esc(r.display)}</td><td>${esc(r.codec)}</td><td>${bytes(r.size)}</td><td>${dur(r.duration)}</td><td>${r.quality} <span class="muted">${esc(r.tier)}</span></td><td>${esc(r.reason)}${r.failures ? ` (failed ${r.failures}x)` : ""}</td></tr>`).join("")
      || "<tr><td colspan=6>Nothing to do. Pick folders and press Scan now.</td></tr>";
  } else if (tab === "history") {
    const rows = await api("/api/history");
    $("#history").innerHTML = rows.map((h) => `<tr><td>${when(h.finished)}</td><td>${esc(h.display)}</td><td class="r-${esc(h.result)}">${esc(h.result)}</td><td>${bytes(h.orig_size)}</td><td>${h.new_size ? bytes(h.new_size) : ""}</td><td>${h.saved ? bytes(h.saved) : ""}</td><td>${dur(h.finished - h.started)}</td><td>${esc(h.message)}</td></tr>`).join("");
  } else if (tab === "review") {
    reviewRows = await api("/api/files?status=review&limit=1000");
    const paths = new Set(reviewRows.map((r) => r.path));
    for (const p of picked) if (!paths.has(p)) picked.delete(p);
    $("#review").innerHTML = reviewRows.map((r) => `<tr><td><input type="checkbox" data-pick="${esc(r.path)}" aria-label="Select" ${picked.has(r.path) ? "checked" : ""}></td><td>${esc(r.display)}</td><td>${bytes(r.size)}</td><td>${(r.tracks || []).map(esc).join("<br>")}</td><td>${esc(r.reason)}</td></tr>`).join("")
      || "<tr><td colspan=5>Nothing to review.</td></tr>";
    reviewButtons();
  } else if (tab === "failed") {
    const [f, n, s] = await Promise.all(["failed", "no_savings", "skipped"].map((x) => api(`/api/files?status=${x}&limit=500`)));
    const retry = (p) => `<button class="small" data-retry="${esc(p)}">Retry</button>`;
    $("#failed").innerHTML = f.map((r) => `<tr><td>${esc(r.display)}</td><td>${bytes(r.size)}</td><td>${r.failures}</td><td>${esc(r.reason)}</td><td>${retry(r.path)}</td></tr>`).join("");
    $("#nosave").innerHTML = n.map((r) => `<tr><td>${esc(r.display)}</td><td>${bytes(r.size)}</td><td>${esc(r.reason)}</td><td>${retry(r.path)}</td></tr>`).join("");
    $("#skipped").innerHTML = s.map((r) => `<tr><td>${esc(r.display)}</td><td>${bytes(r.size)}</td><td>${esc(r.reason)}</td></tr>`).join("");
  } else if (tab === "downloads") {
    const r = await api("/api/cleanup");
    const c = r.status;
    let txt = !c.configured ? "Not set up: add the Transmission URL under Settings > Download cleanup."
      : c.running ? "Running..." : c.summary || "Not run yet.";
    if (c.configured && !c.running) {
      if (c.dry_run) txt = "DRY RUN is on for cleanup. " + txt;
      txt = txt.replace(/\.?$/, ".");
      txt += c.enabled ? (c.next_run ? ` Next run: ${when(c.next_run)}.` : "") : " Automatic cleanup is off.";
    }
    $("#cleanup-status").textContent = txt;
    const cls = { "removed": "r-removed", "would remove": "r-would", "error": "r-error", "kept": "" };
    $("#downloads").innerHTML = r.rows.map((x) => `<tr><td>${esc(x.name)}</td><td>${bytes(x.size)}</td><td>${when(x.finished)}</td><td class="nowrap ${cls[x.action] || ""}">${esc(x.action)}</td><td>${esc(x.reason)}</td></tr>`).join("")
      || `<tr><td colspan=5>${c.last_run ? "No finished torrents in Transmission." : "No report yet. Press Clean up now."}</td></tr>`;
  } else if (tab === "logs") {
    const el = $("#logs");
    const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 20;
    el.textContent = (await api("/api/logs")).lines.join("\n");
    if (atBottom) el.scrollTop = el.scrollHeight;
  }
}

// ---- review ----
function reviewButtons() {
  const rows = reviewRows.filter((r) => picked.has(r.path));
  document.querySelectorAll("[data-review]").forEach((b) => {
    b.disabled = !rows.length || (b.dataset.review === "strip" && !rows.every((r) => r.can_strip));
  });
  $("#review-all").checked = rows.length > 0 && rows.length === reviewRows.length;
}

async function decide(action) {
  const paths = reviewRows.filter((r) => picked.has(r.path)).map((r) => r.path);
  if (action === "delete" && !confirm(`Delete ${paths.length} file(s) from your library?`)) return;
  let msg;
  try {
    const r = await api("/api/review", { method: "POST", body: JSON.stringify({ action, paths }) });
    picked.clear();
    msg = `${r.done} file(s) updated.` + (r.errors.length ? ` Not changed: ${r.errors.join("; ")}` : "");
  } catch (e) {
    msg = "Error: " + e.message;
  }
  $("#review-status").textContent = msg;
  refreshState();
  refreshTab();
}

// ---- folders ----
async function browse(path) {
  const r = await api("/api/browse?path=" + encodeURIComponent(path));
  browsePath = r.path;
  const inc = new Set(settings.folders), exc = new Set(settings.excludes);
  $("#crumbs").innerHTML = (r.path ? `<button class="small" data-browse="${esc(r.parent)}">Up</button> ` : "") + `<code>${esc(r.path || "media roots")}</code>`;
  $("#dirs").innerHTML = r.dirs.map((d) => `<tr>
    <td><input type="checkbox" data-inc="${esc(d.path)}" ${inc.has(d.path) ? "checked" : ""}></td>
    <td><input type="checkbox" data-exc="${esc(d.path)}" ${exc.has(d.path) ? "checked" : ""}></td>
    <td><a href="#" data-browse="${esc(d.path)}">${esc(d.name)}</a></td></tr>`).join("") || "<tr><td colspan=3>No subfolders</td></tr>";
  $("#included").innerHTML = settings.folders.map((p) => `<li><code>${esc(p)}</code></li>`).join("") || "<li>none</li>";
  $("#excluded").innerHTML = settings.excludes.map((p) => `<li><code>${esc(p)}</code></li>`).join("") || "<li>none</li>";
}

async function toggleFolder(key, path, on) {
  const list = new Set(settings[key]);
  on ? list.add(path) : list.delete(path);
  settings = await api("/api/settings", { method: "PUT", body: JSON.stringify({ [key]: [...list] }) });
  browse(browsePath);
}

// ---- settings form ----
function fillForm() {
  const f = $("#settings");
  for (const el of f.elements) {
    if (!el.name || !(el.name in settings)) continue;
    const v = settings[el.name];
    if (el.type === "checkbox") el.checked = !!v;
    else if (el.dataset.list !== undefined) el.value = v.join(", ");
    else if (el.dataset.lines !== undefined) el.value = v.join("\n");
    else el.value = v;
  }
  $("#days").innerHTML = DAYS.map((d, i) => `<label class="inline"><input type="checkbox" data-day="${i}" ${settings.schedule_days.includes(i) ? "checked" : ""}> ${d}</label>`).join("");
}

async function saveForm(ev) {
  ev.preventDefault();
  const body = {};
  for (const el of $("#settings").elements) {
    if (!el.name) continue;
    if (el.type === "checkbox") body[el.name] = el.checked;
    else if (el.dataset.list !== undefined) body[el.name] = el.value.split(",").map((x) => x.trim()).filter(Boolean);
    else if (el.dataset.lines !== undefined) body[el.name] = el.value.split("\n").map((x) => x.trim()).filter(Boolean);
    else body[el.name] = el.value;
  }
  body.schedule_days = [...document.querySelectorAll("[data-day]:checked")].map((x) => Number(x.dataset.day));
  try {
    settings = await api("/api/settings", { method: "PUT", body: JSON.stringify(body) });
    $("#saved").textContent = "Saved.";
    fillForm();
  } catch (e) {
    $("#saved").textContent = "Error: " + e.message;
  }
  setTimeout(() => ($("#saved").textContent = ""), 4000);
}

// ---- events ----
document.addEventListener("click", async (ev) => {
  const t = ev.target;
  if (t.dataset.tab) {
    tab = t.dataset.tab;
    document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b === t));
    document.querySelectorAll(".tab").forEach((s) => s.classList.toggle("hidden", s.id !== "tab-" + tab));
    if (tab === "settings") fillForm();
    if (tab === "folders") browse(browsePath);
    refreshTab();
  } else if (t.dataset.browse !== undefined) {
    ev.preventDefault();
    browse(t.dataset.browse);
  } else if (t.dataset.review) {
    decide(t.dataset.review);
  } else if (t.dataset.retry) {
    await api("/api/retry", { method: "POST", body: JSON.stringify({ path: t.dataset.retry }) });
    refreshTab();
  } else if (t.id === "cleanup-now") {
    try {
      await api("/api/cleanup", { method: "POST" });
      $("#cleanup-status").textContent = "Running...";
      setTimeout(refreshTab, 1500);
    } catch (e) {
      $("#cleanup-status").textContent = "Error: " + e.message;
    }
  } else if (t.id === "retry-all") {
    await api("/api/retry", { method: "POST", body: "{}" });
    refreshTab();
  } else if (t.id === "run" || t.id === "stop" || t.id === "scan") {
    if (t.id === "stop" && !confirm("Stop the current encode and pause until the next window?")) return;
    await api("/api/" + t.id, { method: "POST" });
    refreshState();
  }
});
document.addEventListener("change", (ev) => {
  const t = ev.target;
  if (t.dataset.pick) { t.checked ? picked.add(t.dataset.pick) : picked.delete(t.dataset.pick); reviewButtons(); }
  if (t.id === "review-all") { reviewRows.forEach((r) => (t.checked ? picked.add(r.path) : picked.delete(r.path))); refreshTab(); }
  if (t.dataset.inc) toggleFolder("folders", t.dataset.inc, t.checked);
  if (t.dataset.exc) toggleFolder("excludes", t.dataset.exc, t.checked);
});
$("#settings").addEventListener("submit", saveForm);

async function loop() {
  try { await refreshState(); if (tab !== "settings" && tab !== "folders") await refreshTab(); }
  catch (e) { $("#window").textContent = "Connection problem: " + e.message; }
  setTimeout(loop, 3000);
}
loop();
