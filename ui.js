"use strict";
const $ = (id) => document.getElementById(id);
let token = "",
  data,
  selected = "",
  page = 0,
  refreshing = false,
  again = false;
const esc = (v) =>
  String(v)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
const nodes = () => data.keys.filter((k) => k.role === "worker");
const writable = () => data.role !== "viewer";
const controls = (j) => writable() && (data.role !== "agent" || j.agent?.id === data.key_id);
const active = (j) => ["running", "stopping"].includes(j.state);
const tag = (s) => '<span class="tag ' + esc(s) + '">' + esc(s) + "</span>";
const date = (t) =>
  new Date(t * 1000).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
const machine = (j) =>
  nodes().find((k) => k.id === (j.node || j.target))?.name ||
  j.node ||
  j.target ||
  "Any worker";
const resources = (j) =>
  j.cpu + " CPU · " + j.ram + " GiB" + (j.gpu ? " · GPU" : "");
function duration(t) {
  const sec = Math.max(0, Math.floor(t));
  if (sec < 60) return sec + "s";
  if (sec < 3600) return Math.floor(sec / 60) + "m " + (sec % 60) + "s";
  return Math.floor(sec / 3600) + "h " + (Math.floor(sec / 60) % 60) + "m";
}
let receivedAt = Date.now();
const fleetTime = () => data.now + (Date.now() - receivedAt) / 1000;
const elapsed = (j) =>
  duration((j.ended || fleetTime()) - (j.started || j.created));

const rememberedKey = "orchard.accessKey.v1";
let remembered = false;
function savedKey() {
  try {
    return localStorage.getItem(rememberedKey) || "";
  } catch {
    $("remember").checked = false;
    $("remember").disabled = true;
    $("rememberHint").textContent = "Browser storage is blocked. This sign-in lasts until reload.";
    return "";
  }
}
function forgetKey(key) {
  // A slow response from one tab must never remove a newer login in another.
  if (key && savedKey() === key) localStorage.removeItem(rememberedKey);
}
function signOut() {
  try {
    forgetKey(token);
  } finally {
    token = "";
    location.reload();
  }
}
$("logout").onclick = signOut;
window.addEventListener("storage", (event) => {
  if (event.key !== rememberedKey && event.key !== null) return;
  if (remembered && token !== savedKey()) location.reload();
  else if (!token && !$("secret").value && savedKey()) location.reload();
});

async function api(path, body, method = body ? "POST" : "GET", binary = false) {
  const credential = token;
  const options = {
    method,
    headers: {
      Authorization: "Bearer " + credential,
      "Content-Type": "application/json",
    },
    body: body ? JSON.stringify(body) : undefined,
  };
  const fleet = path === "/fleet" && method === "GET";
  const dashboardRead = method === "GET" && (fleet ||
    /^\/jobs(?:\?|\/[a-z0-9_-]+(?:$|\/(?:metrics|logs|files)\?))/i.test(path));
  const delays = dashboardRead ? [350, 900] : [];
  let r;
  for (let attempt = 0; ; attempt++) {
    if (credential !== token) throw Error("Sign-in changed during refresh.");
    if (dashboardRead && typeof AbortSignal !== "undefined" && AbortSignal.timeout)
      options.signal = AbortSignal.timeout(fleet && !data && remembered && !attempt ? 1250 : 4500);
    try {
      r = await fetch(fleet ? "/fleet?compact=true" : path, options);
      if (r.ok) return binary ? await r.blob() : await r.json();
      if (attempt >= delays.length || ![500, 502, 503, 504].includes(r.status) ||
          r.headers.get("Retry-After")) break;
      await r.body?.cancel();
    } catch (error) {
      if (!dashboardRead) throw error;
      if (attempt >= delays.length) throw Error("The coordinator did not respond. Check your connection.");
    }
    if (fleet && !data && remembered) $("connectionNote").textContent = "Reconnecting to your fleet…";
    await new Promise(resolve => setTimeout(resolve, delays[attempt]));
  }
  if (!r.ok) {
    if (r.status === 401 && credential === token && remembered) {
      if (data) signOut();
      else forgetKey(credential);
    }
    const {detail, error} = (await r.json().catch(() => null)) || {};
    if (error?.hint) throw Error((r.status === 401 ? "Invalid or revoked access key" : error.message) + " " + error.hint);
    if (fleet && !detail && [500, 502, 503, 504].includes(r.status)) {
      throw Error(`GET /fleet returned HTTP ${r.status}. Check the coordinator and its proxy, then retry.`);
    }
    const msg = {
      401: "Invalid or revoked access key",
      403: "Insufficient permissions",
      413: typeof detail === "string" ? detail : "Upload too large",
    }[r.status];
    throw Error(
      msg ||
        (typeof detail === "string" ? detail : detail?.[0]?.msg) ||
        "Request failed (" + r.status + ")",
    );
  }
}
function fail(e) {
  $(
    $("modal").open ? "issue" : $("panel").hidden ? "loginError" : "error",
  ).textContent = e.message;
}
window.onunhandledrejection = (e) => fail(e.reason);
function show(title, html) {
  selected = "";
  $("title").textContent = title;
  $("body").innerHTML = html;
  $("issue").textContent = "";
  if (!$("modal").open) $("modal").showModal();
  $("modal").scrollTop = 0;
}
$("close").onclick = () => $("modal").close();
$("modal").onclose = () => {
  selected = "";
  $("body").replaceChildren();
  metricCache = null;
  if (data && token) refresh();
};
$("login").onsubmit = async (e) => {
  e.preventDefault();
  if (refreshing) return;
  remembered = false;
  token = $("secret").value.trim();
  if (!token) return fail(Error("Enter an access key"));
  $("loginError").textContent = "";
  await refresh(true);
};
function route() {
  const docs = /^#docs(?:\/|$)/.test(location.hash);
  $("documentation").hidden = !docs;
  $("docsTab").classList.toggle("current", docs);
  const jobs = location.hash === "#jobs";
  const files = location.hash === "#files" && remote();
  $("storageTab").hidden = !remote();
  $("storageTab").classList.toggle("current", files);
  $("library").hidden = !files;
  $("queue").hidden = files || docs;
  if (files) loadFiles();
  $("overview").classList.toggle("current", !jobs && !files && !docs);
  $("history").classList.toggle("current", jobs);
  $("summary").hidden = jobs || files || docs;
  $("another").hidden = !jobs || !writable();
  $("queue").classList.toggle("full", jobs);
  if (docs) {
    OrchardDocs.open();
    return;
  }
  page = 0;
  render();
}
$("docsTab").onclick = () => (location.hash = "docs");
$("overview").onclick = () => (location.hash = "fleet");
$("history").onclick = () => (location.hash = "jobs");
window.onhashchange = () => {
  if (data) route();
};
function meter(n, max) {
  return (
    '<progress aria-hidden="true" value="' +
    n +
    '" max="' +
    (max || 1) +
    '"></progress>'
  );
}
function workerState(k) {
  return k.availability || (!k.seen ? "pending" : !k.online ? "offline" : k.paused ? "paused" : "online");
}
function workerDispatch(k, admin) {
  if (!Number.isInteger(k.running_jobs)) return "";
  const n = k.running_jobs;
  const paused = k.dispatch_paused;
  const busy = n || k.stopping_jobs || k.awaiting_jobs;
  const status = n + (n === 1 ? " job running" : " jobs running") +
    (k.stopping_jobs ? " · " + k.stopping_jobs + " stopping" : "") +
    (k.awaiting_jobs ? " · " + k.awaiting_jobs + " awaiting reconnect" : "");
  const action = admin && typeof paused === "boolean"
    ? '<button class="reserve" data-dispatch="' + esc(k.id) + '" data-action="' +
      (paused ? 'resume">Resume' : 'pause">Spin down') + '</button>'
    : "";
  const note = paused ? (busy ? "New assignments paused until resumed." :
    "Dispatch paused · No active jobs or job uploads.") : "";
  return '<div class="row workerDispatch"><strong>' + esc(status) + "</strong>" +
    action + "</div>" + (note ? "<small>" + note + "</small>" : "");
}
function agentAccess(k, fleet) {
  if (typeof k.agent_reserved !== "boolean") return "";
  if (!fleet.admin) return k.agent_reserved
    ? "<small>" + (k.agent_allowed ? "Reserved for your agent" : "Reserved for other agents") + "</small>"
    : "";
  const selected = fleet.keys.filter(a => a.role === "agent" && k.agent_ids.includes(a.id));
  const label = !k.agent_reserved ? "All agents" : !selected.length ? "No active agents" :
    selected.length > 2 ? selected.length + " selected agents" : selected.map(a => a.name).join(", ");
  return '<div class="row agentAccess"><small>' + esc(label) +
    '</small><button class="reserve" data-agents="' + esc(k.id) + '">Choose agents</button></div>';
}
function editAgents(k) {
  const agents = data.keys.filter(a => a.role === "agent")
    .sort((a,b) => a.name.localeCompare(b.name));
  const revoked = k.agent_ids.filter(id => !agents.some(a => a.id === id)).length;
  show("Agent access · " + k.name,
    '<form id="agentAccess"><p>Running jobs will finish. Jobs pinned to this worker will wait if they lose access.</p>' +
    '<label class="check"><input type="radio" name="access" id="allAgents"' +
    (k.agent_reserved ? "" : " checked") + '> All agents</label>' +
    '<label class="check"><input type="radio" name="access" id="someAgents"' +
    (k.agent_reserved ? " checked" : "") + '> Selected agents only</label>' +
    '<div id="agentChoices"><small>Only jobs from checked Agent keys can start here. This excludes admin and submitter jobs. Existing trust rules still apply.</small>' +
    (revoked ? '<p class="overrun">Revoked keys have lost access. Saving removes them from this selection.</p>' : "") +
    (agents.length ? agents.map(a =>
      '<label class="check"><input type="checkbox" value="' + esc(a.id) + '"' +
      (k.agent_ids.includes(a.id) ? " checked" : "") + '><span>' + esc(a.name) +
      '</span><code>' + esc(a.id) + "</code></label>").join("") :
      "<p>Create an Agent key in Access keys to reserve this worker.</p>") +
    '</div><button class="primary" id="saveAgents">Save access</button></form>');
  const form = $("agentAccess"), choices = $("agentChoices"), save = $("saveAgents");
  const selection = () => $("allAgents").checked ? [] :
    Array.from(choices.querySelectorAll("input:checked"), input => input.value);
  form.onchange = () => {
    choices.hidden = $("allAgents").checked;
    save.disabled = !choices.hidden && !selection().length;
  };
  form.onchange();
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    const agent_ids = selection();
    if (!$("allAgents").checked && !agent_ids.length) return;
    save.disabled = true;
    try {
      await api("/dashboard/workers/" + k.id + "/agents", {previous:k.agent_ids, agent_ids});
      if ($("agentAccess") === form) $("modal").close();
      refresh();
    } finally {
      if ($("agentAccess") === form) form.onchange();
    }
  };
}
function reserveCard(k, admin) {
  const r = k.gpu_reserve;
  if (!r || (!k.gpu && !r.cpu && !r.ram)) return "";
  const label = r.cpu || r.ram
    ? "<small>GPU reserve · " + r.cpu + " CPU · " + r.ram + " GiB" +
      (k.gpu ? "" : " · inactive") + "</small>"
    : "";
  return label + (admin
    ? '<button class="reserve" data-reserve="' + esc(k.id) + '">' +
      (label ? "Edit GPU reserve" : "Set GPU reserve") + "</button>"
    : "");
}
function editReserve(k) {
  const r = k.gpu_reserve;
  show("GPU reserve · " + k.name,
    '<form id="gpuReserve"><p>Keep CPU cores and host memory available for GPU jobs even while the GPU is idle. Running GPU jobs count toward this reserve. Existing jobs keep running.</p>' +
    '<div class="row"><label>CPU cores<input required type="number" min="0" id="reserveCpu" max="' +
    (k.gpu ? k.cpu : 0) + '" value="' + (k.gpu ? Math.min(k.cpu, r.cpu) : 0) + '"></label>' +
    '<label>Host memory (GiB)<input required type="number" min="0" id="reserveRam" max="' +
    (k.gpu ? k.ram : 0) + '" value="' + (k.gpu ? Math.min(k.ram, r.ram) : 0) + '"></label></div>' +
    '<p>' + (k.gpu ? "Set both to zero to disable. CPU-only jobs larger than the remaining capacity must use another worker or wait for a change." : "GPU jobs are disabled. Save to clear the inactive reserve.") +
    '</p><button class="primary">Save reserve</button></form>');
  const form = $("gpuReserve");
  form.onsubmit = async (e) => {
    e.preventDefault();
    await api("/workers/" + k.id + "/gpu-reserve", {cpu: +$("reserveCpu").value, ram: +$("reserveRam").value});
    if ($("gpuReserve") === form) $("modal").close();
    refresh();
  };
}
function newer(candidate, installed) {
  const valid = /^\d{1,6}\.\d{1,6}\.\d{1,6}$/;
  if (!valid.test(candidate) || !valid.test(installed)) return false;
  const a = candidate.split(".").map(Number), b = installed.split(".").map(Number);
  const i = a.findIndex((n, i) => n !== b[i]);
  return i >= 0 && a[i] > b[i];
}
function workerRelease(k, fleet) {
  const v = k.worker_version;
  const latest = fleet.release?.version;
  const version = v ? "v" + esc(v) : "Version unknown";
  const title = !v ? "Install an update-capable worker manually to report its version." :
    "Last reported worker engine version" + (k.managed_updates ? "" : " · Manual upgrades only");
  let html = '<div class="workerBuild"><code>' + esc(k.id) +
    '</code><span class="version" title="' + title + '">' + version + "</span></div>";
  const u = k.update;
  const button = (action, label) => fleet.admin ?
    '<button class="reserve" data-update="' + esc(k.id) + '" data-action="' + action + '">' + label + "</button>" : "";
  if (u && u.state !== "current") {
    const state = {queued:"Queued", draining:"Finishing jobs and uploads", installing:"Installing", failed:"Update failed"}[u.state];
    html += '<small class="updateState">' + esc(state) + ' · v' + esc(u.version) + '</small>';
    if (u.problem) html += "<small>" + esc(u.problem) + "</small>";
    if (u.state !== "installing") html += button("cancel", u.state === "failed" ? "Clear failure" : "Cancel update");
    if (u.state !== "failed") return html;
  }
  if (!v && k.seen) return html + (fleet.admin ? "<small>Manual update required</small>" : "");
  if (newer(latest, v) && !fleet.release.unavailable && fleet.admin) {
    if (!k.managed_updates) return html + "<small>Manual update required · v" + esc(latest) + "</small>";
    html += button("queue",(u?.state === "failed" ? "Retry update" : "Queue update") + " · v" + esc(latest));
  }
  return html;
}
let updateBusy = false, expectedVersion = "";
let checkingRelease = false, showReleaseResult = false, releaseError = "";
function renderReleaseCheck(pending, available) {
  const check = $("checkUpdates"), feedback = $("releaseFeedback");
  const release = data.release || {};
  const busy = checkingRelease || release.checking;
  if (releaseError && release.checked && release.checked > releaseError.checked) releaseError = "";
  check.hidden = !data.admin || pending;
  check.disabled = !!busy;
  $("checkLabel").textContent = busy ? "Checking…" : "Check for updates";
  check.title = "Check for updates" + (release.checked ? " · Last verified " + date(release.checked) : "");
  let message = "";
  if (data.admin && !pending) {
    if (busy) message = "Checking GitHub for updates…";
    else if (releaseError) message = releaseError.message;
    else if (release.unavailable) message = "Update check failed. " +
      (release.problem || "Check the coordinator’s connection to GitHub.") +
      (release.checked ? " Last verified " + date(release.checked) + "." : "");
    else if (showReleaseResult && release.version) {
      const version = "v" + release.version;
      message = available ? "Orchard " + version + " is available." :
        "Coordinator is up to date. Latest stable release is " + version + ".";
      if (available && (!release.coordinator_digest || !data.coordinator_update))
        message += " Open the version link for manual installation.";
      if (release.checked) message += " Checked " + date(release.checked) + ".";
    }
  }
  feedback.classList.toggle("failed", !!(!busy && (releaseError || release.unavailable)));
  feedback.textContent = message;
  feedback.hidden = !message;
}
$("checkUpdates").onclick = async () => {
  if (!data?.admin || checkingRelease || $("checkUpdates").disabled || $("checkUpdates").hidden) return;
  checkingRelease = showReleaseResult = true;
  releaseError = "";
  renderVersion();
  try {
    const result = await api("/releases/check", {});
    data.release = result;
  } catch (error) {
    releaseError = {message:"Could not check for updates. " + error.message, checked:data.release?.checked || 0};
  } finally {
    checkingRelease = false;
    renderVersion();
  }
  await refresh();
};
function renderVersion() {
  const pill = $("coordinatorVersion"), latest = data.release?.version;
  const available = newer(latest, data.coordinator_version) && !data.release.unavailable;
  const update = data.coordinator_update;
  const pending = ["downloading", "draining", "installing"].includes(update?.state);
  renderReleaseCheck(pending, available);
  const canUpdate = data.admin && available && update && data.release.coordinator_digest;
  pill.hidden = !data.coordinator_version;
  pill.textContent = "v" + data.coordinator_version + (available && !canUpdate ? " → v" + latest : "");
  pill.title = "Coordinator v" + data.coordinator_version +
    (available ? " · " + (canUpdate ? "Update available" : "View release") :
      data.release?.unavailable ? " · GitHub check unavailable" : " · View releases");
  pill.setAttribute?.("aria-label", pill.title);
  pill.classList.toggle("newer", available);
  const button = $("updateCoordinator"), cancel = $("cancelCoordinator");
  button.hidden = !canUpdate || pending;
  button.disabled = updateBusy || checkingRelease || !!data.release?.checking;
  cancel.disabled = updateBusy;
  $("updateTarget").textContent = latest ? " → v" + latest : "";
  button.title = "Restart the coordinator while protected jobs keep running";
  cancel.hidden = !data.admin || !["failed", "downloading", "draining"].includes(update?.state);
  cancel.textContent = update?.state === "failed" ? "Dismiss" : "Cancel update";
  const notice = $("coordinatorNotice");
  notice.classList.toggle("failed", update?.state === "failed");
  if (pending) expectedVersion = update.version;
  let message = "";
  if (update?.state === "downloading") {
    message = "Downloading and verifying coordinator v" + update.version + " from GitHub…";
  } else if (update?.state === "draining") {
    const h = update.handoff;
    message = "Coordinator v" + update.version + " verified. Dispatch paused · ";
    if (update.mode === "live" && h) {
      const blockers = [
        [h.legacy, "without a recoverable lease or storage assignment"],
        [h.stopping, "stopping"],
        [h.preparing, "preparing on older workers"],
        [h.uploads, "uploads without worker recovery"],
        [h.transfers, "upload requests in progress"],
      ].filter(([n]) => n).map(([n, label]) => n + " " + label);
      message += h.protected + " protected · " + h.resumable_uploads + " resumable uploads. " +
        (blockers.length ? "Waiting for " + blockers.join(", ") + "." :
          "Ready to restart. Protected jobs keep running.");
    } else {
      message += data.jobs.filter(active).length + " active · " + (data.pending_uploads ?? 0) +
        " pending uploads. The coordinator will restart when idle.";
    }
  } else if (update?.state === "installing") {
    message = "Installing coordinator v" + update.version + ". This dashboard will reconnect automatically.";
  } else if (update?.state === "failed") {
    message = "Coordinator update failed. " + update.problem;
  } else if (expectedVersion && data.coordinator_version === expectedVersion) {
    message = "Coordinator updated to v" + expectedVersion + ". Fleet reconnected.";
  }
  if (!pending) expectedVersion = "";
  notice.hidden = !message;
  $("coordinatorProgress").textContent = message;
}
async function changeCoordinator(cancel) {
  if (updateBusy || !data?.admin || !data.coordinator_update) return;
  const version = data.release?.version;
  if (!cancel && !confirm("Update the coordinator to v" + version + " from GitHub? Protected jobs keep running and their uploads can resume. New assignments pause after verification. Orchard waits for work that cannot safely reconnect, backs up the app and database, restarts, then resumes dispatch. macOS may ask for Keychain access.")) return;
  updateBusy = true;
  $("updateCoordinator").disabled = $("cancelCoordinator").disabled = true;
  try {
    const result = await api("/coordinator/update", cancel ? undefined : {version}, cancel ? "DELETE" : "POST");
    if (!cancel) expectedVersion = result.version;
    await refresh();
  } finally {
    updateBusy = false;
    $("updateCoordinator").disabled = $("cancelCoordinator").disabled = false;
  }
}
$("updateCoordinator").onclick = () => changeCoordinator(false);
$("cancelCoordinator").onclick = () => changeCoordinator(true);
$("nodes").onclick = async (e) => {
  if (!data.admin) return;
  const {reserve, update, dispatch, action, agents} = e.target.dataset;
  const k = nodes().find((node) => node.id === (reserve || update || dispatch || agents));
  if (!k) return;
  if (agents) return editAgents(k);
  if (dispatch) {
    const paused = action === "pause";
    if (paused && !confirm("Spin down " + k.name + "? It will stay connected and finish its jobs and uploads. Jobs pinned to it will wait until you resume it.")) return;
    await api("/workers/" + k.id + "/dispatch", {paused});
    return refresh();
  }
  if (reserve) return editReserve(k);
  const version = data.release?.version;
  if (action === "queue" && !confirm("Queue worker engine v" + version + " on " + k.name +
      "? Existing jobs and uploads will finish first. The worker will download the verified release from GitHub.")) return;
  await api("/workers/" + k.id + "/update", action === "queue" ? {version} : undefined, action === "queue" ? "POST" : "DELETE");
  await refresh();
};
const drainHelp = $("drainHelp"), drainTip = $("drainTip");
drainHelp.onfocus = drainHelp.onclick = drainHelp.onpointerenter = () => { drainTip.hidden = false; };
drainHelp.onblur = () => { drainTip.hidden = true; };
$("dispatchControls").onpointerleave = () => {
  if (document.activeElement !== drainHelp) drainTip.hidden = true;
};
document.addEventListener("keydown", e => {
  if (e.key === "Escape") drainTip.hidden = true;
});
document.addEventListener("pointerdown", e => {
  if (e.target !== drainHelp) drainTip.hidden = true;
});
$("maintenance").onclick = async () => {
  if (!data?.admin) return;
  if (!data.draining && !confirm("Pause new assignments across the fleet? Jobs and uploads in progress will continue. New submissions will queue until you resume or restart the coordinator.")) return;
  await api("/maintenance", {drain: !data.draining});
  await refresh();
};
function render() {
  const canDrain = data.admin && typeof data.draining === "boolean";
  $("reservations").hidden = canDrain;
  $("dispatchControls").hidden = !canDrain;
  const updating = ["draining", "installing"].includes(data.coordinator_update?.state);
  $("maintenance").disabled = updating;
  $("maintenance").textContent = updating ? "Updating coordinator" : data.draining ? "Resume dispatch" : "Drain fleet";
  $("drainNotice").hidden = !data.draining || updating;
  if (data.draining) {
    const running = data.jobs.filter(active).length;
    $("drainNotice").textContent = "Dispatch paused · " + running + " active · " + data.pending_uploads +
      " pending uploads · " + (running || data.pending_uploads ? "Wait before restarting." : "No active work reported. Check transfers before restarting.");
  }
  const all = nodes(),
    online = all.filter((k) => k.online);
  const queue = data.jobs.filter((j) => j.state === "queued");
  $("activity").textContent =
    data.role === "viewer"
      ? "Read-only · " + online.length + " Workers online"
      : !all.length
        ? "Add a worker to start running jobs."
        : data.jobs.filter(active).length +
          " running · " +
          queue.length +
          " queued · " +
          data.jobs.filter((j) => j.state === "failed" || j.state === "lost")
            .length +
          " recent failures";
  const stat = (name, n, max, path) =>
    '<article><div class="row"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="' +
    path +
    '"/></svg>' +
    name +
    "</div><strong>" +
    n +
    " <small>/ " +
    max +
    "</small></strong>" +
    meter(n, max) +
    "</article>";
  const totals = (name, key, path) =>
    stat(
      name,
      online.reduce((n, k) => n + k.used[key], 0),
      online.reduce((n, k) => n + Number(k[key]), 0),
      path,
    );
  $("metrics").innerHTML =
    stat(
      "Workers online",
      online.length,
      all.length,
      "M3 4h18v13H3zM8 21h8m-4-4v4",
    ) +
    totals(
      "CPU cores",
      "cpu",
      "M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
    ) +
    totals(
      "Memory (GiB)",
      "ram",
      "M2 6h20v11H2zM6 10v3m4-3v3m4-3v3m4-3v3M6 17v2m4-2v2m4-2v2m4-2v2",
    ) +
    totals(
      "GPU slots",
      "gpu",
      "M2 5h20v12H2zM6 17v3h10v-3M8 8a3 3 0 1 0 .01 0M16 8a3 3 0 1 0 .01 0",
    );
  $("machineCount").textContent = all.length;
  $("nodes").innerHTML =
    all
      .map((k) => {
        const state = workerState(k);
        const capacity = (label, key) =>
          "<div>" +
          label +
          "<b>" +
          k.used[key] +
          " / " +
          k[key] +
          "</b>" +
          meter(k.used[key], k[key]) +
          "</div>";
        return (
          '<div class="machine"><div class="row"><b>' +
          esc(k.name) +
          "</b>" +
          tag(state) +
          "</div><small>" +
          esc(workerHost(k)) +
          (k.seen ? (k.restricted ? " · Restricted offline" : " · Native") : "") +
          "</small>" +
          (k.untrusted ? '<small class="overrun">Untrusted · explicit non-sensitive jobs only</small>' : "") +
          (k.seen && k.availability_reason && !(k.dispatch_paused && state === "paused") ? "<small>" + esc(k.availability_reason) + "</small>" : "") +
          (k.environments?.length ? "<small>Python · " + esc(k.environments.join(", ")) + "</small>" : "") +
          (k.datasets?.length ? "<small>Data · " + esc(k.datasets.join(", ")) + "</small>" : "") +
          (k.seen
            ? '<div class="capacity">' +
              capacity("CPU", "cpu") +
              capacity("GiB", "ram") +
              "</div>"
            : "") +
          '<div class="row foot"><span>' +
          (k.gpu
            ? k.used.gpu
              ? "GPU reserved"
              : state === "online" ? "GPU available" : "GPU enabled"
            : "CPU only") +
          '</span><span class="push">' +
          (k.seen ? "Seen " + duration(data.now - k.seen) + " ago" : "") +
          "</span></div>" + workerDispatch(k, data.admin) + agentAccess(k, data) + workerRelease(k, data) + reserveCard(k, data.admin) + "</div>"
        );
      })
      .join("") ||
    '<div class="empty">No workers registered. ' +
      (data.admin
        ? "Choose Add worker to create a worker key."
        : "Ask an administrator to add a worker.") +
      "</div>";
  renderJobs();
}
let historyRequest = 0, visibleJobs = [], pendingHistory = "";
async function renderJobs() {
  const f = $("filter").value.toLowerCase(),
    q = $("search").value.trim();
  const full = location.hash === "#jobs";
  $("jobFilters").hidden = !full;
  $("hooks").hidden = !data.admin;
  const size = full ? 25 : 8,
    start = page * size;
  const params = new URLSearchParams({
    q,
    limit: size,
    offset: start,
    state: f === "all jobs" ? "" : f,
  });
  if (full) {
    params.set("agent", $("agentFilter").value.trim());
    params.set("tag", $("tagFilter").value.trim());
    if ($("since").value)
      params.set(
        "since",
        new Date($("since").value + "T00:00:00").getTime() / 1000,
      );
    if ($("until").value)
      params.set(
        "until",
        new Date($("until").value + "T23:59:59.999").getTime() / 1000,
      );
  }
  const path = "/jobs?" + params;
  if (pendingHistory === path) return;
  const request = ++historyRequest;
  pendingHistory = path;
  let result;
  try {
    result = await api(path);
  } catch (error) {
    if (request === historyRequest) $("error").textContent = "Couldn’t load jobs. " + error.message;
    return;
  } finally {
    if (request === historyRequest) pendingHistory = "";
  }
  if (request !== historyRequest) return;
  const { jobs: rows, total } = result;
  if (start >= total && page > 0) {
    page--;
    return renderJobs();
  }
  visibleJobs = rows;
  $("jobCount").textContent = total;
  $("pager").hidden = total <= size;
  $("prev").disabled = page === 0;
  $("next").disabled = start + size >= total;
  $("range").textContent =
    start + 1 + "–" + Math.min(start + size, total) + " of " + total;
  const focused = document.activeElement?.dataset.job;
  $("jobs").innerHTML = rows.length
    ? "<table><thead><tr><th>Job</th><th>Status</th><th>Machine</th><th>Reservation</th><th>Submitted</th><th>Elapsed</th><th></th></tr></thead><tbody>" +
      rows

        .map(
          (j) =>
            '<tr data-job="' +
            j.id +
            '"><td><button class="job" data-job="' +
            j.id +
            '">' +
            esc(j.name) +
            "</button><small>" +
            (j.agent ? esc(j.agent.name) + " · " : "") + j.id.slice(0, 8) +
            (j.priority ? " · P" + j.priority : "") +
            (j.attempt > 1 ? " · Try " + j.attempt : "") +
            esc(j.tags.map((t) => " · " + t).join("")) +
            "</small></td><td>" +
            tag(j.state) +
            (j.memory_warning ? '<small class="overrun">Memory over reservation</small>' : "") +
            (j.waiting || j.reason
              ? "<small>" + esc(queueMessage(j) || ((j.failure ? j.failure.phase + " · " : "") + j.reason)) + "</small>"
              : "") +
            "</td><td>" +
            esc(machine(j)) +
            (j.untrusted ? '<small class="overrun">Untrusted</small>' : "") +
            "</td><td>" +
            resources(j) +
            "</td><td>" +
            date(j.created) +
            "</td><td>" +
            elapsed(j) +
            "</td><td>›</td></tr>",
        )
        .join("") +
      "</tbody></table>"
    : '<div class="empty">' +
      (q ||
      f !== "all jobs" ||
      (full && ($("since").value || $("until").value || $("tagFilter").value || $("agentFilter").value))
        ? "No jobs match these filters."
        : writable()
          ? "No jobs yet. Choose New job to queue a command."
          : "No jobs yet.") +
      "</div>";
  if (focused)
    document
      .querySelector('button[data-job="' + focused + '"]')
      ?.focus({ preventScroll: true });
}
$("since").onchange =
  $("until").onchange =
  $("agentFilter").oninput =
  $("tagFilter").oninput =
  $("filter").onchange =
  $("search").oninput =
    () => {
      page = 0;
      renderJobs();
    };
$("prev").onclick = () => {
  page--;
  renderJobs();
};
$("next").onclick = () => {
  page++;
  renderJobs();
};
async function refresh(login = false) {
  if (!token) return;
  if (refreshing) {
    again = true;
    return;
  }
  refreshing = true;
  if (selected) inspect(selected, true);
  try {
    const first = !data;
    data = await api("/fleet");
    receivedAt = Date.now();
    renderVersion();
    $("error").textContent = "";
    if (first && login) {
      try {
        if ($("remember").checked) {
          localStorage.setItem(rememberedKey, token);
          remembered = true;
        } else {
          forgetKey(token);
        }
      } catch {
        $("error").textContent = "Browser storage unavailable. This login lasts until reload.";
      }
    }
    $("welcome").hidden = true;
    $("secret").value = "";
    $("panel").hidden = false;
    $("access").hidden = $("add").hidden = !data.admin;
    $("new").hidden = !writable();
    $("health").textContent = "Live";
    $("health").classList.remove("down");
    if (first) route();
    else if (!$("library").hidden) await loadFiles();
    else if ($("documentation").hidden) render();
  } catch (e) {
    if (!data) {
      if (remembered && savedKey() === token) {
        $("connectionNote").textContent = "Can’t reach the coordinator. Retrying automatically. " + e.message;
        $("connectAgain").hidden = $("changeKey").hidden = false;
      } else {
        token = "";
        remembered = false;
        $("connecting").hidden = true;
        $("login").hidden = false;
      }
    }
    $("health").textContent = "Disconnected";
    $("health").classList.add("down");
    if (data && expectedVersion) {
      $("coordinatorNotice").hidden = false;
      $("coordinatorProgress").textContent = "Waiting for coordinator v" + expectedVersion +
        " to reconnect. If this continues, check the Mac for a Keychain prompt or startup error.";
    } else if (data) $("error").textContent = e.message;
    else fail(e);
  } finally {
    refreshing = false;
    if (again) {
      again = false;
      refresh();
    }
  }
}
setInterval(() => {
  if (document.hidden) return;
  // While inspecting a job, refresh its data independently of fleet history.
  if (selected && data) inspect(selected, true);
  else if (!refreshing) refresh();
}, 3000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});

function roleButton(k) {
  if (!data.admin || !data.role_changes || !["agent", "submit"].includes(k.role)) return "";
  return '<button data-change-role="' + esc(k.id) + '" data-previous="' + k.role + '">Change role</button>';
}
async function changeRole(button) {
  const {changeRole:id, previous} = button.dataset;
  const key = data.keys.find(k => k.id === id);
  if (!data.admin || !data.role_changes || button.disabled) return;
  if (!key || key.role !== previous || !["submit", "agent"].includes(previous))
    throw Error("The key changed. Reopen Access keys to review its current role.");
  const agent = previous === "submit";
  const reserved = nodes().filter(k => k.agent_ids?.includes(id));
  if (!agent && reserved.length)
    throw Error("Remove this agent in Fleet → Choose agents first on " + reserved.map(k => k.name).join(", ") + ".");
  const next = agent ? "Agent" : "Submitter";
  const effect = agent ? "It will only manage jobs submitted with this key. It can still read fleet logs and results." :
    "It will be able to cancel, reprioritize and rerun other agents’ jobs across the fleet.";
  if (!confirm("Change " + key.name + " (" + id + ") to " + next + "?\n\n" +
    effect + "\n\nThe key stays the same. Running and queued jobs continue. Untrusted access stays " +
    (key.allow_untrusted ? "enabled." : "disabled."))) return;
  button.disabled = true;
  try {
    const result = await api("/dashboard/keys/" + id + "/role", {previous, role:agent ? "agent" : "submit"});
    if (button.isConnected) {
      const badge = button.parentElement.querySelector(".tag");
      badge.className = "tag " + result.role;
      badge.textContent = result.role;
      button.dataset.previous = result.role;
      $("issue").textContent = "";
    }
    await refresh();
  } finally {
    button.disabled = false;
  }
}
function keys(worker) {
  show(
    worker ? "Add worker" : "Access keys",
    "<p>" +
      (worker
        ? "Create a separate key for each worker. Use the key and coordinator address with the macOS app or the Linux service. " +
          (data.linux_download ? '<a href="/orchard-linux.tar.gz" download>Download Linux worker</a> · ' : '') +
          '<a href="/docs#docs/access/connect-a-linux-worker" target="_blank" rel="noopener">Linux setup</a>'
        : "All keys below can read commands, logs and outputs. <a href=\"/orchard-agent.pyz\" download>Download the agent CLI</a> and issue one named Agent key per trusted agent. Agents can run shell commands and manage their own jobs. Submitters can manage all jobs.") +
      '</p><form id="create"><label>Name<input required maxlength="64" id="keyname" placeholder="' +
      (worker ? "Build worker" : "Key name") +
      '"></label>' +
      (worker
        ? (data.worker_trust ? '<label>Host trust<select id="workerTrust" required><option value="">Choose host trust…</option><option value="untrusted">Untrusted · explicit non-sensitive jobs only</option><option value="trusted">Trusted · eligible for sensitive jobs</option></select></label><small>Trust is permanent for this key. Use a fresh untrusted key for rented hardware.</small>' : "")
        : '<label>Permission<select id="role"><option value="viewer">Viewer</option><option value="agent">Agent · own jobs</option><option value="submit">Submitter</option></select></label>') +
      '<button class="primary">Create ' +
      (worker ? "worker " : "") +
      "key</button></form>" +
      (worker
        ? ""
        : data.keys
            .map(
              (k) =>
                '<div class="row key"><b>' +
                esc(k.name) + "<small>" + esc(k.id) + "</small>" +
                "</b>" +
                tag(k.role) + roleButton(k) +
                (k.untrusted ? '<small class="overrun">Untrusted</small>' : "") +
                (["agent", "submit"].includes(k.role) ? '<div class="row keyActions">' : "") +
                (data.worker_trust && ["submit", "agent"].includes(k.role)
                  ? '<button data-permission="' + k.id + '">' + (k.allow_untrusted ? "Block untrusted" : "Allow untrusted") + "</button>" : "") +
                (["agent", "submit"].includes(k.role)
                  ? '<button data-stop="yes" data-revoke="' + k.id + '">Revoke &amp; stop</button>' : "") +
                '<button class="push" data-revoke="' +
                k.id +
                '">Revoke</button>' + (["agent", "submit"].includes(k.role) ? "</div>" : "") + "</div>",
            )
            .join("")),
  );
  $("create").onsubmit = async (e) => {
    e.preventDefault();
    const button = e.submitter;
    button.disabled = true;
    try {
      const r = await api("/keys", {
        role: worker ? "worker" : $("role").value,
        ...(worker && data.worker_trust ? {untrusted: $("workerTrust").value === "untrusted"} : {}),
        name: $("keyname").value,
      });
      show(
        "Save this key",
        '<p>Shown once. Keep it private.</p><pre id="issued">' +
          esc(r.key) +
          '</pre><button data-copy="issued">Copy key</button><h3>Coordinator</h3><code>' +
          esc(location.origin) +
          "</code><h3>Key ID</h3><code>" +
          r.id +
          "</code>",
      );
      refresh();
    } finally {
      button.disabled = false;
    }
  };
}
$("add").onclick = () => keys(true);
$("access").onclick = () => keys(false);
function workerPlatform(k) {
  const os = k.platform === "macos" ? "macOS" : k.platform === "linux" ? "Linux" : k.platform;
  return [os, k.arch].filter(Boolean).join(" ");
}
function workerHost(k) {
  const platform = workerPlatform(k);
  const host = k.host || "Waiting for first connection";
  return platform && !host.endsWith(" · " + platform) ? host + " · " + platform : host;
}
function targets(target, allowExternal = data.allow_untrusted) {
  return (
    '<label>Machine<select id="target"><option value="">' + (data.worker_trust ? "Any trusted worker" : "Any eligible worker") + '</option>' +
    nodes()
      .map(
        (k) =>
          '<option value="' +
          k.id +
          '" ' +
          (k.agent_allowed === false || (k.untrusted && !allowExternal) ? "disabled " : "") +
          (k.id === target ? "selected" : "") +
          ">" +
          esc(k.name) +
          (k.agent_allowed === false ? " · Reserved for other agents" : "") +
          (k.untrusted ? " · Untrusted" : "") +
          (workerPlatform(k) ? " · " + esc(workerPlatform(k)) : "") +
          (k.restricted ? " · Restricted offline" : "") +
          (workerState(k) === "online" ? "" : " (" + esc(workerState(k)) + ")") +
          "</option>",
      )
      .join("") +
    "</select></label>"
  );
}
function confirmHost(id, sensitive, restricted) {
  const host = nodes().find((n) => n.id === id);
  if (host?.agent_allowed === false) throw Error("This worker is reserved for other agents. Choose another machine.");
  if (!host?.untrusted) return true;
  if (sensitive || restricted || !data.allow_untrusted)
    throw Error("Choose a trusted worker. Only authorized, non-sensitive native jobs may use untrusted hosts.");
  return confirm("Send this job to untrusted worker " + host.name + " (" + id + ")? Its operator can read the command and all inputs, keep copies and return altered results. Check the entire archive for secrets.");
}
function resourcePicker(field, label) {
  const names = [...new Set(nodes().flatMap((n) => n[field + "s"] || []))].sort();
  return '<label>' + label + '<select id="' + field + '"><option value="">None</option>' +
    names.map((name) => "<option>" + esc(name) + "</option>").join("") + "</select></label>";
}
function queueMessage(job) {
  return job.queue_position
    ? "Queue " + job.queue_position + " of " + job.queue_size + " · " + job.waiting
    : job.waiting;
}
function newJob() {
  const reusable = remote() && data.storage.source_reuse;
  const artifactInputs = remote() && data.storage.artifact_inputs;
  show(
    "New job",
    '<form id="submit"><label>Name<input id="name" required maxlength="100" value="Experiment"></label><label>Bash command<textarea id="cmd" required maxlength="16384" rows="3" placeholder="python3 train.py"></textarea></label><label>Project ZIP or tar.gz (optional, ' +
      (remote() ? bytes(data.storage.file_limit) : "12 MiB") +
      ' max)<input type="file" id="file" accept=".zip,.tgz,.tar.gz"></label>' +
      (reusable ? '<label>Or reuse an R2 source<input id="sourceId" list="mySources" placeholder="Select or paste a source ID" pattern="[0-9a-f]{32}"></label><datalist id="mySources"></datalist><label class="check" id="reuseLabel" hidden><input type="checkbox" id="reuse"> Make this upload reusable for 24 hours, including after success or cancellation</label>' : "") +
      (artifactInputs ? '<label>R2 input artifact ($ORCHARD_INPUT_ARTIFACT)<input id="artifactId" pattern="[0-9a-f]{32}" placeholder="Optional file ID from a job submitted with this key"></label><small>Copy a file ID from a succeeded or failed job. Keeping the project does not extend file expiry.</small>' : "") +
      '<label class="check" id="retain" hidden><input type="checkbox" id="keep"> Keep project indefinitely (failed project inputs are kept for 7 days by default)</label><label class="check"><input id="restricted" type="checkbox"> Require a Restricted offline worker (CPU only, no job network access)</label><details><summary>Dependencies</summary>' +
      resourcePicker("environment", "Prebuilt Python environment") +
      resourcePicker("dataset", "Read-only dataset ($ORCHARD_DATASET)") +
      '<label>Python requirements file<input id="requirements" placeholder="requirements.txt"></label><label>Required files, comma separated<input id="requiredFiles" placeholder="src/main.cpp, include/config.h"></label><label>Worker tools, comma separated<input id="tools" placeholder="c++, make"></label></details><div class="row"><label>CPU cores<input id="cpu" type="number" min="1" max="1024" required value="1"></label><label>RAM (GiB)<input id="ram" type="number" min="1" max="8192" required value="2"></label><label>Device<select id="device"><option>CPU</option><option>GPU</option></select></label></div>' +
      (data.worker_trust ? '<label class="check"><input id="sensitive" type="checkbox" checked> Sensitive · trusted workers only</label><small id="trustNote"></small>' : "") + '<div class="row">' +
      targets() +
      '<label>Timeout (seconds)<input type="number" id="time" min="1" max="604800" value="3600" required></label></div><p id="timeoutHint" role="status" hidden></p><div class="row"><label>Priority<input id="priority" type="number" value="0" min="-100" max="100" required></label><label>Retries<input type="number" id="retries" value="0" min="0" max="10" required></label><label>Backoff (s)<input type="number" id="backoff" value="5" min="1" max="3600" required></label></div><label>Tags<input id="tags" placeholder="training, nightly"></label><p>Higher priorities run first. Retries repeat failed commands and can repeat side effects.</p><p>Write results to <code>$ORCHARD_OUTPUT</code>. Jobs wait until a worker has enough capacity.</p><button class="primary">Queue job</button></form>',
  );
  const timeoutHint = () => {
    const file = $("file").files?.[0];
    const staged = (reusable && $("sourceId").value) || (artifactInputs && $("artifactId").value);
    const seconds = +$("time").value;
    const hint = $("timeoutHint");
    hint.hidden = !((file || staged) && (seconds === 3600 ||
      (seconds > 0 && seconds <= 300 && (staged || file?.size > 12582912))));
    hint.textContent = hint.hidden ? "" :
      (seconds === 3600 ? "The default timeout is one hour." : "The timeout is only " + seconds + " seconds.") +
      " Download and setup count toward this limit. Allow more time for multi-hour jobs.";
  };
  $("time").oninput = timeoutHint;
  function updateTrust() {
    if (!data.worker_trust) return;
    const blocked = $("sensitive").checked || $("restricted").checked || !data.allow_untrusted;
    for (const option of $("target").options) {
      const node = nodes().find(n => n.id === option.value);
      if (node?.untrusted) {
        option.disabled = blocked || node.agent_allowed === false;
        if (blocked && option.selected) $("target").value = "";
      }
    }
    $("trustNote").textContent = !data.allow_untrusted
      ? "This key can only use trusted workers."
      : blocked ? "Untrusted hosts require a non-sensitive native job and an explicit target."
      : "Only target an untrusted host with public inputs. Its operator can read all inputs and alter results.";
  }
  if (data.worker_trust) {
    $("sensitive").onchange = updateTrust;
    updateTrust();
  }
  if (artifactInputs) $("artifactId").oninput = timeoutHint;
  $("environment").onchange = () => {
    $("requirements").disabled = !!$("environment").value;
  };
  $("restricted").onchange = () => {
    const offline = $("restricted").checked;
    if (offline) {
      $("device").value = "CPU";
      $("environment").value = "";
    }
    $("device").disabled = $("environment").disabled = offline;
    $("environment").onchange();
    updateTrust();
  };
  if (reusable) {
    const list = $("mySources");
    api("/sources").then(({sources}) => {
      if (list.isConnected) list.innerHTML = sources.map(s =>
        '<option value="' + esc(s.id) + '">' + esc(s.name) + " · " + bytes(s.size) +
        " · " + date(s.created) +
        (s.reuse_until > data.now ? " · Reuse window until " + date(s.reuse_until) : " · No active reuse window") +
        "</option>"
      ).join("");
    }).catch(e => { if (list.isConnected) fail(e); });
    $("sourceId").oninput = () => {
      const existing = !!$("sourceId").value;
      $("file").disabled = existing;
      timeoutHint();
      $("retain").hidden = !existing;
      $("keep").checked = false;
    };
  }
  $("file").onchange = () => {
    timeoutHint();
    const uploading = !!$("file").files.length;
    if (reusable) {
      $("sourceId").disabled = uploading;
      $("reuseLabel").hidden = !uploading;
      $("reuse").checked = false;
    }
    $("retain").hidden = !uploading;
    $("keep").checked = false;
  };
  $("submit").onsubmit = async (e) => {
    e.preventDefault();
    const file = $("file").files[0];
    if (file?.size > (remote() ? data.storage.file_limit : 12582912))
      throw Error("Project archive exceeds the file limit");
    if (file && !file.size) throw Error("Select a nonempty ZIP or tar.gz");
    const button = e.submitter;
    button.disabled = true;
    try {
      const spec = {
        command: $("cmd").value,
        name: $("name").value,
        cpu: +$("cpu").value,
        ram: +$("ram").value,
        gpu: $("device").value === "GPU",
        restricted: $("restricted").checked,
        target: $("target").value,
        timeout: +$("time").value,
        keep_project: $("keep").checked,
        environment: $("environment").value,
        dataset: $("dataset").value,
        requirements: $("environment").value ? "" : $("requirements").value.trim(),
        required: $("requiredFiles").value.split(",").map(x=>x.trim()).filter(Boolean),
        tools: $("tools").value.split(",").map(x=>x.trim()).filter(Boolean),
        priority: +$("priority").value,
        retries: +$("retries").value,
        backoff: +$("backoff").value,
        tags: $("tags")
          .value.split(",")
          .map((t) => t.trim())
          .filter(Boolean),
      };
      if (artifactInputs && $("artifactId").value) spec.input_artifact = $("artifactId").value;
      if (data.worker_trust) spec.sensitive = $("sensitive").checked;
      if (!confirmHost(spec.target, spec.sensitive !== false, spec.restricted)) return;
      if (file && remote()) {
        spec.source = await uploadSource(file, button, reusable && $("reuse").checked);
        if (button.isConnected && reusable) {
          $("file").value = "";
          $("file").onchange();
          $("sourceId").value = spec.source;
          $("sourceId").oninput();
          $("keep").checked = spec.keep_project;
        }
        if (!button.isConnected) return;
        button.textContent = "Validating project…";
      } else if (file)
        spec.bundle = await new Promise((resolve, reject) => {
          const r = new FileReader();
          r.onload = () => resolve(r.result.split(",")[1]);
          r.onerror = reject;
          r.readAsDataURL(file);
        });
      if (reusable && !file && $("sourceId").value) spec.source = $("sourceId").value;
      const job = await api("/jobs", spec);
      if (button.isConnected) openJob(job.id);
      else refresh();
    } finally {
      button.textContent = "Queue job";
      button.disabled = false;
    }
  };
}
$("new").onclick = $("another").onclick = newJob;
function openJob(id) {
  show(
    "Job",
    `<div class="row" id="state"></div><p id="info"></p><code id="uid"></code><div id="ancestry"></div>
    <div class="row"><span id="detailNote" class="faint" role="status"></span><button hidden id="reloadJob">Retry details</button></div>
    <div class="row"><button hidden id="cancel">Cancel job</button><button hidden id="force" class="danger">Force kill</button><button hidden id="retry">Run again</button><button hidden id="changePriority">Change priority</button><button class="primary" hidden id="download">Download ZIP</button></div>
    <div id="trustWarning" class="overrun" role="status" hidden>Untrusted host · Verify logs and results independently before use. Treat downloads as untrusted data.</div>
    <div id="memoryWarning" role="status" hidden></div>
    <div id="timeoutWarning" role="status" hidden></div>
    <div id="diagnosis" role="status" hidden></div>
    <p id="reason"></p><details id="resizePanel" hidden><summary>Change reservation</summary>
    <form id="resizeForm"><div class="row">
      <label>CPU cores<input id="editCpu" type="number" min="1" max="1024" required></label>
      <label>RAM (GiB)<input id="editRam" type="number" min="1" max="8192" required></label>
      <label>Timeout (seconds)<input id="editTimeout" type="number" min="1" max="604800" required></label>
      <button class="primary">Save reservation</button>
    </div></form></details><button id="inputs" hidden>Download inputs</button>
    <div class="row"><h3>Execution</h3><select class="push" id="attempt" aria-label="Select attempt"></select></div>
    <div id="timing" class="faint"></div><div id="charts"></div><details id="processes"><summary>Processes</summary><small>100% CPU per core · RSS can count shared memory more than once.</small><div></div></details>
    <div class="row"><h3>Console</h3><button class="push" id="archive">Browse logs</button><button data-copy="log">Copy</button></div>
    <form id="searchLog" hidden><input type="search" placeholder="Search console output…" aria-label="Search console output" id="logQuery"><button>Search</button></form>
    <pre id="log"></pre><div id="logPager" class="row" hidden><button id="logBack">Previous</button><button id="logNext">Next</button><span class="faint" id="logRange"></span></div>
    <h3>Command</h3><code id="command"></code><div id="jobFiles"></div>`,
  );
  selected = id;
  metricCache = null;
  $("uid").textContent = id;
  $("cancel").onclick = async () => {
    const queued = $("cancel").textContent === "Cancel job";
    if (
      !confirm(
        queued
          ? "Cancel this queued job?"
          : "Send SIGTERM, then force stop after 10 seconds?",
      )
    )
      return;
    await api("/jobs/" + id + "/cancel", { grace: queued ? 0 : 10 });
    refresh();
  };
  $("force").onclick = async () => {
    if (
      !confirm("Kill the process group immediately? Unsaved work will be lost.")
    )
      return;
    await api("/jobs/" + id + "/cancel", { grace: 0 });
    refresh();
  };
  $("resizeForm").onsubmit = async (event) => {
    event.preventDefault();
    const changes = {};
    for (const [field, control] of [["cpu", "editCpu"], ["ram", "editRam"], ["timeout", "editTimeout"]]) {
      if ($(control).value !== $(control).defaultValue) changes[field] = +$(control).value;
    }
    if (Object.keys(changes).length) await api("/jobs/" + id + "/resources", changes);
    if (selected === id) {
      $("resizePanel").open = false;
      inspect(id);
    }
  };
  $("changePriority").onclick = async () => {
    const value = prompt(
      "Priority from −100 to 100. Higher runs first.",
      $("changePriority").dataset.value,
    );
    if (value === null) return;
    await api("/jobs/" + id + "/priority", { priority: Number(value) });
    refresh();
  };
  $("attempt").onchange = () => {
    setArchive(true);
    inspect(id);
  };
  $("archive").onclick = () => {
    setArchive($("searchLog").hidden);
    inspect(id);
  };
  $("searchLog").onsubmit = (e) => {
    e.preventDefault();
    logOffsets = [0];
    loadLog(id);
  };
  $("logBack").onclick = () => {
    if (logOffsets.length <= 1) return;
    logOffsets.pop();
    loadLog(id);
  };
  $("logNext").onclick = () => {
    $("logNext").disabled = true;
    logOffsets.push(+$("logNext").dataset.after);
    loadLog(id);
  };
  $("download").onclick = async () => {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(
      await api("/jobs/" + id + "/output", null, "GET", true),
    );
    a.download = id + ".zip";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 30000);
  };
  const cached = visibleJobs.find(j => j.id === id);
  if (cached) {
    $("title").textContent = cached.name;
    $("state").innerHTML = tag(cached.state) + " · " + esc(machine(cached));
    $("command").textContent = cached.command || "";
  }
  $("detailNote").textContent = "Loading job details…";
  $("attempt").disabled = true;
  $("log").textContent = "Loading console…";
  $("reloadJob").onclick = () => inspect(id);
  inspect(id);
}
let inspection = 0,
  logRequest = 0,
  logOffsets = [0];
function setArchive(on) {
  ++logRequest;
  logOffsets = [0];
  $("searchLog").hidden = $("logPager").hidden = !on;
  $("archive").textContent = on ? "Latest output" : "Browse logs";
  if (!on) $("attempt").value = "";
}
async function loadLog(id) {
  const seq = ++logRequest;
  const params = new URLSearchParams({
    attempt: +$("attempt").value || 0,
    after: logOffsets.at(-1),
    limit: 40,
    q: $("logQuery").value,
  });
  const page = await api("/jobs/" + id + "/logs?" + params);
  if (seq !== logRequest || selected !== id || $("searchLog").hidden) return;
  const content =
    page.records
      .filter((r) => r.text || !r.warning)
      .map(
        (r) =>
          new Date(r.time * 1000).toISOString().slice(11, 23) +
          "  #" +
          r.attempt +
          "  " +
          r.text.replace(/\n$/, ""),
      )
      .join("\n") || "No matching records in the retained log.";
  if ($("log").textContent !== content) {
    $("log").textContent = content;
    $("log").scrollTop = 0;
  }
  $("logNext").disabled = !page.more;
  $("logNext").dataset.after = page.next;
  $("logBack").disabled = logOffsets.length === 1;
  $("logRange").textContent = "UTC · Page " + logOffsets.length;
}
function plot(samples, key, label, format, reservation = 0) {
  const values = samples.map((x) => x[key]);
  const max = Math.max(1, reservation, ...values);
  const points = values.map((v, i) =>
    v === null
      ? null
      : [(i * 156) / Math.max(1, values.length - 1) + 2, 37 - (34 * v) / max],
  );
  const path = points
    .map((p, i) => (p ? (points[i - 1] ? "L" : "M") + p.join(",") : ""))
    .join(" ");
  const last = values.at(-1);
  const usage = reservation && last != null
    ? `<small class="usage${last > reservation ? " overrun" : ""}">${(100 * last / reservation).toFixed(1)}% of reservation</small>`
    : "";
  const guide = reservation
    ? `<path d="M2 ${37 - 34 * reservation / max}H158" stroke="#889b92" stroke-dasharray="4 3"/>`
    : "";
  return `<div class="chart"><span>${label}</span><strong>${last == null ? "—" : format(last)}</strong>${usage}<svg viewBox="0 0 160 40" aria-label="${label} history" role="img"><path d="M2 37H158" stroke="#dce6df"/>${guide}<path fill="none" stroke="currentColor" stroke-width="2" d="${path}"/>${points.at(-1) ? '<circle r="2" cx="' + points.at(-1)[0] + '" cy="' + points.at(-1)[1] + '" fill="currentColor"/>' : ""}</svg></div>`;
}
function measurements(m, job) {
  const rows = m.samples,
    percent = (x) => x.toFixed(1) + "%";
  const gpu = rows.some((x) => x.gpu != null);
  $("charts").innerHTML = rows.length
    ? [
        plot(rows, "cpu", "CPU · cores used", (x) =>
          (x / 100).toFixed(2) + " / " + job.cpu, job.cpu * 100),
        plot(rows, "rss", "Memory · RSS", (x) => x >= 2**30 ? (x / 2**30).toFixed(2) + " GiB" : bytes(x), job.ram * 2**30),
        plot(
          rows,
          gpu ? "gpu" : "host_gpu",
          gpu ? "GPU time" : "Host GPU",
          percent,
        ),
        plot(rows, "read", "Disk read", bytes),
        plot(rows, "written", "Disk written", bytes),
        plot(rows, "received", "Received", bytes),
        plot(rows, "sent", "Sent", bytes),
        `<div class="chart"><span>Sample span</span><strong>${duration(rows.at(-1).elapsed)}</strong><small>${rows.length} points</small></div>`,
      ].join("")
    : '<p class="faint">No samples for this attempt yet. Short jobs may finish between samples.</p>';
  if (m.truncated) $("charts").innerHTML += '<p class="faint">Some samples or RAM alerts were omitted due to rate or storage limits.</p>';
  $("processes").hidden = !m.processes.length;
  $("processes").querySelector("div").innerHTML = m.processes
    .map(
      (p) =>
        `<div class="row"><code>${p.pid}</code> ${esc(p.name)} <span class="push">${percent(p.cpu)} CPU · ${bytes(p.rss)}</span></div>`,
    )
    .join("");
}
let metricCache = null, inspecting = 0, pendingMetrics = null;
function readMetrics(query) {
  if (pendingMetrics?.query === query) return pendingMetrics.promise;
  const promise = api(query).catch(() => null).finally(() => {
    if (pendingMetrics?.promise === promise) pendingMetrics = null;
  });
  pendingMetrics = {query, promise};
  return promise;
}
async function inspect(id, background = false) {
  if (background && (inspecting || (metricCache?.ended && Date.now() - metricCache.updated < 30000))) return;
  const seq = ++inspection;
  inspecting = seq;
  const current = () => selected === id && inspection === seq;
  const attempt = +$("attempt").value || 0;
  const cache = metricCache?.id === id && metricCache.attempt === attempt ? metricCache : null;
  const since = cache && cache.samples.length < 240 ? cache.samples.at(-1)?.elapsed : null;
  const query = "/jobs/" + id + "/metrics?attempt=" + attempt +
    (since == null ? "" : "&after_elapsed=" + since);
  // Load the console and controls independently of the slower history query.
  const metrics = readMetrics(query);
  try {
    const j = await api("/jobs/" + id);
    if (!current()) return;
    $("detailNote").textContent = "";
    $("reloadJob").hidden = true;
    renderDetail(id, j);
    const number = +$("attempt").value || j.attempt;
    if (number !== j.attempt) {
      api("/jobs/" + id + "/files?attempt=" + number).then(files => {
        if (current()) renderJobFiles(id, files);
      }).catch(() => {
        if (current()) $("jobFiles").textContent = "Files unavailable. Retrying…";
      });
    }
    // The next timer tick can update the console while sharing this chart request.
    inspecting = 0;
    let m = await metrics;
    if (!current()) return;
    if (!m || m.attempt !== number || (cache && cache.number !== number && since != null)) {
      metricCache = null;
      $("detailNote").textContent = "Metrics unavailable. Retrying…";
      $("reloadJob").hidden = false;
      return;
    }
    if (since != null && cache.number === number && m.samples.length < 180 &&
        (!m.samples.length || m.samples[0].elapsed > since)) {
      if (!m.samples.length && !m.truncated) {
        cache.ended = j.ended;
        cache.updated = Date.now();
        return;
      }
      m = {...m, samples: cache.samples.concat(m.samples)};
    }
    metricCache = {id, attempt, number, samples:m.samples, ended:j.ended, updated:Date.now()};
    measurements(m, j);
  } catch (error) {
    if (!current()) return;
    $("detailNote").textContent = "Couldn’t refresh this job. " + error.message + " Retrying automatically.";
    $("reloadJob").hidden = false;
  } finally {
    if (inspecting === seq) inspecting = 0;
  }
}
function renderDetail(id, j) {
  if ($("attempt").dataset.current !== String(j.attempt)) {
    $("attempt").dataset.current = j.attempt;
    $("attempt").innerHTML =
      '<option value="">Latest attempt · ' +
      j.attempt +
      "</option>" +
      j.attempts
        .filter((a) => a.attempt !== j.attempt)
        .map(
          (a) =>
            '<option value="' +
            a.attempt +
            '">Attempt ' +
            a.attempt +
            " · " +
            a.state +
            " · exit " +
            a.code +
            "</option>",
        )
        .join("");
    $("attempt").disabled = j.attempt === 1;
  }
  const number = +$("attempt").value || j.attempt;
  const chosen = j.attempts.find((a) => a.attempt === number) || j;
  $("timing").textContent = chosen.started
    ? machine(chosen) +
      " · " +
      date(chosen.started) +
      " · " +
      duration((chosen.ended || fleetTime()) - chosen.started) +
      (chosen.ended ? " · " + chosen.state : " · active")
    : "Waiting for execution";
  if (!$("searchLog").hidden) loadLog(id);
  const log = $("log");
  const follow = log.scrollHeight - log.clientHeight - log.scrollTop < 15;
  $("title").textContent = j.name;
  $("state").innerHTML =
    tag(j.state) +
    " " +
    elapsed(j) +
    (j.code === null ? "" : " · exit " + j.code);
  $("info").textContent =
    machine(j) +
    " · " +
    resources(j) +
    " · " +
    j.timeout +
    "s timeout · Priority " +
    j.priority +
    " · " +
    j.retries +
    " retries" +
    j.tags.map((t) => " · #" + t).join("") +
    (j.agent ? " · Submitted by " + j.agent.name + " (" + j.agent.id + ")" : " · Legacy job") +
    (j.project ? " · " + j.project.format + " · " + j.project.files + " files" : "") +
    (j.restricted ? " · Restricted offline" : " · Native") +
    (data.worker_trust ? (j.sensitive === false ? " · Non-sensitive" : " · Sensitive") : "") +
    (j.environment ? " · Python " + j.environment : "") +
    (j.dataset ? " · Dataset " + j.dataset : "") +
    (j.artifact_info ? " · Input " + j.artifact_info.name + " from " + j.artifact_info.job + " attempt " + j.artifact_info.attempt : "") +
    (j.requirements ? " · pip " + j.requirements : "") + (j.tools?.length ? " · Tools " + j.tools.join(", ") : "");
  $("trustWarning").hidden = !j.untrusted;
  $("ancestry").innerHTML = j.parent
    ? '<button class="job" data-job="' +
      j.parent +
      '">Original job ' +
      j.parent +
      "</button>"
    : "";
  $("command").textContent = j.command;
  const content = j.log || (j.ended ? "No output" : "Waiting for output…");
  if ($("searchLog").hidden && content !== log.textContent) {
    log.textContent = content;
    if (follow) log.scrollTop = log.scrollHeight;
  }
  const warning = number === j.attempt && j.memory_warning;
  $("timeoutWarning").hidden = !j.timeout_warning || j.ended !== null;
  $("timeoutWarning").textContent = j.timeout_warning || "";
  const alert = $("memoryWarning");
  alert.hidden = !warning;
  if (alert.dataset.event !== (warning?.id || "")) {
    alert.dataset.event = warning?.id || "";
    alert.innerHTML = warning
      ? "<strong>" + esc(warning.message) + "</strong>" + esc(warning.hint) +
        "<small>Warning at " + esc(new Date(warning.time * 1000).toLocaleTimeString()) +
        " · Status updates about every minute. Small overruns repeat in text logs every five minutes. Orchard won’t stop the job automatically.</small>"
      : "";
  }
  const failure = chosen.failure;
  $("diagnosis").hidden = !failure;
  $("diagnosis").innerHTML = failure ? "<small>" + esc(failure.phase) + " · " + esc(failure.code) +
    "</small><strong>" + esc(failure.message) + "</strong>" + esc(failure.hint) : "";
  $("inputs").hidden = !(j.ended && (j.project_retained ?? j.replayable) && j.project && (data.admin || j.input_owner === data.key_id));
  $("inputs").onclick = async () => {
    const info = await api("/jobs/" + id + "/inputs");
    const a = document.createElement("a");
    a.download = id + "." + j.project.format;
    a.href = info.url || URL.createObjectURL(new Blob([Uint8Array.from(atob(info.bundle), c=>c.charCodeAt(0))]));
    a.click();
    if (!info.url) setTimeout(()=>URL.revokeObjectURL(a.href),30000);
  };
  $("reason").textContent = [
    queueMessage(j) || (!j.failure && j.reason),
    j.source && j.input_owner === data.key_id ? "R2 source " + j.source : "",
    j.inputs_until ? "Inputs retained until " + new Date(j.inputs_until*1000).toLocaleString() : "",
    j.artifact_available === false
      ? "Rerun unavailable. The R2 input artifact expired or is unavailable. Submit with a retained file."
      : j.ended && !j.replayable
      ? (j.source && j.input_owner === data.key_id ? "Rerun unavailable. Check your reusable sources in New job." : "Inputs unavailable for rerun. Submit a new job with the project.")
      : "",
  ]
    .filter(Boolean)
    .join(" · ");
  $("cancel").hidden =
    !controls(j) || j.ended !== null || j.state === "stopping";
  $("cancel").textContent =
    j.state === "queued" ? "Cancel job" : "Stop gracefully";
  $("force").hidden = !controls(j) || !active(j);
  $("resizePanel").hidden = !controls(j) || j.state !== "queued" || j.attempt !== 1;
  if (!$("resizePanel").open) {
    $("editCpu").value = $("editCpu").defaultValue = j.cpu;
    $("editRam").value = $("editRam").defaultValue = j.ram;
    $("editTimeout").value = $("editTimeout").defaultValue = j.timeout;
  }
  $("changePriority").hidden = !controls(j) || j.state !== "queued";
  $("changePriority").dataset.value = j.priority;
  $("retry").hidden = !controls(j) || !j.replayable || j.ended === null || (j.input_artifact && j.agent?.id !== data.key_id);
  $("retry").onclick = () => {
    show(
      "Run again",
      "<p>This creates a separate job and may repeat side effects. Check that the original process has stopped.</p><pre>" +
        esc(j.command) +
        '</pre><form id="rerun">' +
        targets(j.target, data.allow_untrusted && j.sensitive === false && !j.restricted) +
        '<button class="primary">Queue new run</button></form>',
    );
    $("rerun").onsubmit = async (e) => {
      e.preventDefault();
      if (!confirmHost($("target").value, j.sensitive !== false, j.restricted)) return;
      const button = e.submitter;
      button.disabled = true;
      try {
        openJob(
          (await api("/jobs/" + id + "/retry", { target: $("target").value }))
            .id,
        );
      } finally {
        button.disabled = false;
      }
    };
  };
  $("download").hidden = !j.inline || number !== j.attempt;
  renderJobFiles(id, number === j.attempt ? j.files : []);
}
function renderJobFiles(id, files) {
  const list = $("jobFiles");
  const html = files?.length
    ? "<h3>R2 files</h3>" + files.map((f) => fileRow(f, id)).join("")
    : "";
  if (list.innerHTML !== html) list.innerHTML = html;
}
document.addEventListener("click", async (e) => {
  const target = e.target.closest("[data-job],[data-revoke],[data-copy],[data-permission],[data-change-role]");
  if (!target) return;
  if (target.dataset.changeRole) return changeRole(target);
  const { job, revoke, copy, permission } = target.dataset;
  if (permission) {
    const key = data.keys.find(k => k.id === permission);
    if (!key || !confirm((key.allow_untrusted ? "Block future untrusted dispatch for " : "Allow explicitly targeted non-sensitive jobs on untrusted hosts for ") + key.name + "? Running jobs continue.")) return;
    await api("/keys/" + permission + "/untrusted-access", {allow_untrusted: !key.allow_untrusted});
    $("modal").close();
    await refresh();
    keys(false);
  }
  if (copy) {
    await navigator.clipboard.writeText($(copy).textContent);
    const old = target.textContent;
    target.textContent = "Copied";
    setTimeout(() => (target.textContent = old), 1200);
  }
  if (revoke) {
    const stop = target.dataset.stop === "yes";
    const key = data.keys.find(k => k.id === revoke);
    const message = ["agent", "submit"].includes(key.role)
      ? "Both options cancel queued jobs and prevent retries. Revoke lets active attempts finish. Revoke & stop requests immediate termination. " +
        (stop ? "Revoke and stop active jobs now?" : "Revoke and let active jobs finish?")
      : "Revoke this key? For a worker, targeted queued jobs will be cancelled and active work may be interrupted.";
    if (!confirm(key.name + " — " + message)) return;
    await api("/keys/" + revoke + (stop ? "?cancel_active=true" : ""), null, "DELETE");
    $("modal").close();
    refresh();
  }
  if (job) openJob(job);
});

const remote = () => data?.storage?.backend === "r2";
function bytes(n) {
  const scale = Math.min(4, Math.floor(Math.log10(Math.max(n, 1)) / 3));
  return (
    Number((n / 1000 ** scale).toFixed(2)) +
    " " +
    ["B", "KB", "MB", "GB", "TB"][scale]
  );
}
async function uploadSource(file, button, reuse) {
  button.textContent = "Preparing upload…";
  // Web Crypto hashes the whole buffer at once. Keep large archives streaming.
  let digest;
  if (data.storage.source_digest_lookup && file.size <= 12 * 1024 ** 2 &&
      globalThis.crypto?.subtle && file.arrayBuffer) {
    button.textContent = "Checking for an existing upload…";
    const hash = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
    digest = Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, "0")).join("");
    if (!button.isConnected) throw Error("Upload stopped");
  }
  const { id, part_size, reused } = await api("/sources", {
    name: /\.(tgz|tar\.gz)$/i.test(file.name) ? "project.tar.gz" : "project.zip",
    size: file.size,
    kind: "source",
    ...(digest ? {reuse_sha256: digest} : {}),
    ...(reuse ? {reuse_hours: 24} : {}),
  });
  if (reused) return id;
  const parts = [];
  const route = "/uploads/" + id;
  for (let start = 0; start < file.size; start += part_size) {
    const blob = file.slice(start, start + part_size);
    for (let attempt = 0; attempt < 4; attempt++) {
      if (!button.isConnected) throw Error("Upload stopped");
      button.textContent =
        (attempt ? "Retrying" : "Uploading") +
        " · " +
        Math.floor((100 * start) / file.size) +
        "%";
      const { url } = await api(route + "/part", { number: parts.length + 1 });
      try {
        const res = await fetch(url, {
          method: "PUT",
          body: blob,
          credentials: "omit",
          redirect: "error",
          referrerPolicy: "no-referrer",
        });
        const etag = res.headers.get("ETag");
        if (!res.ok || !etag) throw Error("Part upload failed");
        parts.push(etag);
        break;
      } catch {
        if (attempt === 3)
          throw Error(
            "R2 upload failed. Check your connection and the bucket CORS policy for PUT and ETag.",
          );
        await new Promise((resolve) =>
          setTimeout(resolve, 1000 * 2 ** attempt),
        );
      }
    }
  }
  button.textContent = "Verifying upload…";
  await api(route + "/complete", { parts, ...(digest ? {sha256: digest} : {}) });
  return id;
}
function fileRow(f, job) {
  const path = "/jobs/" + job + "/files/" + f.id;
  const status = f.pinned
    ? "Pinned"
    : f.expires
      ? "Expires " + date(f.expires)
      : "In progress";
  const source = f.title
    ? '<button class="job" data-job="' +
      job +
      '">' +
      esc(f.title) +
      "</button> · "
    : "";
  const pin = data.admin
    ? '<button data-pin="' +
      path +
      '" aria-pressed="' +
      Boolean(f.pinned) +
      '">' +
      (f.pinned ? "Unpin" : "Pin") +
      "</button>"
    : "";
  return (
    '<div class="fileRow row"><div><b>' +
    esc(f.name) +
    "</b><small>" +
    source +
    (f.untrusted ? '<strong class="overrun">Untrusted output · Verify before use</strong> · ' : "") +
    (f.attempt ? "Attempt " + f.attempt + " · " : "") +
    (f.kind === "log" ? "Log · " : "") +
    bytes(f.size) +
    " · " +
    status +
    "</small></div>" +
    (data.storage.artifact_inputs && f.kind === "artifact"
      ? '<button data-file-id="' + esc(f.id) + '">Copy file ID</button>' : "") +
    pin +
    '<button data-get="' +
    path +
    '">Download</button></div>'
  );
}
let offset = 0,
  generation = 0;
async function loadFiles() {
  const current = ++generation;
  const s = data.storage;
  $("usage").innerHTML =
    '<div class="row"><b>Cloudflare R2</b><span class="push">' +
    bytes(s.used) +
    " of " +
    bytes(s.budget) +
    "</span></div>" +
    meter(s.used, s.budget) +
    "<small>Includes project files and pending uploads. Unpinned results expire " +
    s.days +
    " days after completion.</small>";
  const res = await api(
    "/artifacts?" +
      new URLSearchParams({
        q: $("findFile").value,
        offset,
        pinned: $("fileFilter").selectedIndex === 1,
      }),
  );
  if (current !== generation) return;
  const html =
    res.files.map((f) => fileRow(f, f.job)).join("") ||
    "<p>No matching files.</p>";
  if ($("fileList").innerHTML !== html) $("fileList").innerHTML = html;
  $("filePages").hidden = !res.more && !offset;
  $("backFiles").disabled = !offset;
  $("moreFiles").disabled = !res.more;
}
$("storageTab").onclick = () => (location.hash = "files");
$("findFile").oninput = $("fileFilter").onchange = () => {
  offset = 0;
  loadFiles();
};
$("backFiles").onclick = () => {
  offset = Math.max(0, offset - 25);
  loadFiles();
};
$("moreFiles").onclick = () => {
  offset += 25;
  loadFiles();
};
document.addEventListener("click", async (e) => {
  const { get, pin, fileId } = e.target.dataset;
  if (fileId) {
    await navigator.clipboard.writeText(fileId);
    e.target.textContent = "Copied";
    setTimeout(() => (e.target.textContent = "Copy file ID"), 1200);
  }
  if (get) {
    const { url } = await api(get);
    const a = document.createElement("a");
    a.href = url;
    a.rel = "noreferrer";
    a.click();
  }
  if (pin) {
    const pinned = e.target.getAttribute("aria-pressed") !== "true";
    if (
      !pinned &&
      !confirm(
        "Return this file to normal retention? Expired files will be removed on the next cleanup.",
      )
    )
      return;
    await api(pin + "/pin", { pinned });
    await refresh();
  }
});

$("hooks").onclick = async () => {
  const config = await api("/webhook");
  show(
    "Completion webhook",
    `<p>Send signed notifications for all finished jobs. Saving a new destination or disabling delivery clears pending events.</p>
 <form id="hookForm"><label>Endpoint<input type="url" required placeholder="https://…" id="hookUrl"></label><label>Signing secret<input type="password" autocomplete="new-password" required minlength="32" maxlength="256" placeholder="At least 32 printable characters" id="hookSecret"></label>
 <button class="primary">Save webhook</button></form>
 ${config.url ? '<button id="disableHook">Disable webhook</button>' : ""}
 <h3>Recent deliveries</h3>${config.deliveries.map((d) => "<p><code>" + esc(d.job) + "</code> · " + esc(d.status) + " · " + d.tries + " attempts</p>").join("") || "<p>No deliveries yet.</p>"}`,
  );
  $("hookUrl").value = config.url || "";
  $("hookForm").onsubmit = async (e) => {
    e.preventDefault();
    await api("/webhook", {
      url: $("hookUrl").value,
      secret: $("hookSecret").value,
    });
    $("modal").close();
  };
  if ($("disableHook"))
    $("disableHook").onclick = async () => {
      if (confirm("Stop notifications and clear pending deliveries?")) {
        await api("/webhook", null, "DELETE");
        $("modal").close();
      }
    };
};

// Validate the saved key before displaying the fleet. Only an explicit login
// can save a new key, so an in-flight refresh cannot undo another tab's logout.
$("connectAgain").onclick = () => refresh();
$("changeKey").onclick = signOut;
token = savedKey();
$("login").hidden = !!token;
$("connecting").hidden = !token;
if (token) {
  remembered = true;
  refresh();
}
