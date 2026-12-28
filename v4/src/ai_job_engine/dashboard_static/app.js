"use strict";

const $ = (id) => document.getElementById(id);
const launchParams = new URLSearchParams(location.hash.slice(1));
const launchGrant = launchParams.get("launch");
const legacySession = launchParams.get("session");
if (legacySession && /^[\w-]{43}$/.test(legacySession)) {
  sessionStorage.setItem("job-engine-session", legacySession);
  history.replaceState(null, "", "#home");
}
if (launchGrant) history.replaceState(null, "", "#home");
let token = launchGrant ? null : sessionStorage.getItem("job-engine-session");
let presence, presenceTimer;
let state, activeApp, confirmationApp, pursuitApp, reportApp, recoveryTarget, stopped = false, busy = false;
let timer, detailSignature = "", tableSignature = "", queueTimer, stateRequest, detailRequest, detailLoadedAt = 0;
let pageOffset = 0, stateQuery = "";
const pageCache = new Map(), applicationCache = new Map();

async function keepDashboardPresent() {
  if (!token || stopped || presence) return;
  clearTimeout(presenceTimer);
  const request = new AbortController();
  presence = request;
  try {
    const response = await fetch("/api/tab-presence", {headers: {Authorization: "Bearer " + token},
      cache: "no-store", signal: request.signal});
    if (response.status === 401) markStale();
    if (response.status === 404 || response.status === 401) return;
    if (response.ok) await response.body.pipeTo(new WritableStream(), {signal: request.signal});
    if (!stopped && !request.signal.aborted) presenceTimer = setTimeout(keepDashboardPresent, 1500);
  } catch {
    if (!stopped && !request.signal.aborted) presenceTimer = setTimeout(keepDashboardPresent, 1500);
  } finally {
    if (presence === request) presence = undefined;
  }
}

function cached(cache, key) {
  const item = cache.get(key);
  return item && performance.now() - item.time < 8000 ? item.value : undefined;
}

function remember(cache, key, value) {
  cache.delete(key);
  cache.set(key, {value, time: performance.now()});
  if (cache.size > 12) cache.delete(cache.keys().next().value);
}

const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (character) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[character]);
const appPath = (id) => "/api/application/" + encodeURIComponent(id);

function setText(id, value) {
  const node = $(id);
  if (node.textContent !== String(value)) node.textContent = value;
}

function alertBox(id, message, error = false) {
  setText(id, message);
  $(id).hidden = !message;
  $(id).dataset.error = error;
}

// A page opened before a restart can no longer read anything, so say its numbers are old.
function markStale() {
  if ($("stale-page")) return;
  const banner = document.createElement("p");
  banner.id = "stale-page";
  banner.setAttribute("role", "alert");
  banner.textContent = "These numbers are out of date: the dashboard restarted after this page opened. Open it again from the launcher.";
  document.body.prepend(banner);
}

async function api(path, data, binary = false, signal) {
  if (!token) throw new Error("Open the private dashboard tab from the launcher.");
  const headers = {Authorization: "Bearer " + token};
  const options = {headers, cache: "no-store", signal};
  if (data !== undefined) {
    headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  if (response.status === 401) markStale();
  if (!response.ok) throw new Error((await response.json()).error || "The local action could not finish.");
  if (data !== undefined) {
    pageCache.clear();
    applicationCache.clear();
    stateRequest?.abort();
    detailRequest?.abort();
    detailSignature = "";
    window.dispatchEvent(new Event("dashboard-data-changed"));
  }
  return binary ? response : response.json();
}

const inHistory = () => location.hash === "#history";
const allRecords = () => location.hash === "#applications-all";
const recordScope = () => inHistory() ? "history" : allRecords() ? "all" : "current";
const fitLabel = (fit) => ({"Strong Match": "Strong", "Growth Opportunity": "Target"})[fit] || fit || "Unclassified";
const providerIcons = {linkedin: "in", indeed: "i", glassdoor: "G", ziprecruiter: "Z", nyc: "NYC", workday: "W", official: "↗"};
function providerIcon(provider) {
  const name = String(provider || "").toLowerCase();
  const id = Object.keys(providerIcons).find((key) => name.startsWith(key));
  return id ? `<span class="provider-icon" data-provider="${id}" aria-hidden="true">${providerIcons[id]}</span>` : "";
}

function openPostingImport(job) {
  location.hash = "home";
  showPage();
  $("posting-url").value = job.source_url;
  const fields = $("add-job-form").elements;
  for (const key of ["company", "title", "location", "salary"]) fields[key].value = job[key] || "";
  fields.employment_type.value = "";
  fields.description.value = "";
  fields.confirmed_open.checked = false;
  $("posting-details").open = true;
  fields.description.focus();
}
let lastWorkspacePage, homeMailChecked = 0;

function showPage() {
  const pages = ["home", "search-results", "applications", "settings"];
  const route = location.hash.slice(1);
  const historySearch = route === "history-searches";
  const page = inHistory() || allRecords() ? "applications" : historySearch ? "search-results" : pages.includes(route) ? route : "home";
  for (const id of pages) {
    $(id).hidden = id !== page;
    if (id === page && !historySearch || id === "search-results" && historySearch) $("nav-" + id).setAttribute("aria-current", "page");
    else $("nav-" + id).removeAttribute("aria-current");
  }
  for (const link of $("scope-links").querySelectorAll("a")) {
    if (link.hash === "#" + (page === "applications" ? route || "applications" : "")) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  $("history-links").hidden = !inHistory();
  $("back-to-history").hidden = !historySearch;
  setText("search-heading", historySearch ? "Historical searches" : "Search Results");
  if (route !== lastWorkspacePage) openDetail(false);
  // Each set of records starts at its first page.
  if (route !== lastWorkspacePage) pageOffset = 0;
  if (inHistory() && lastWorkspacePage !== route) {
    $("filter").value = "All";
    $("query").value = "";
    activeApp = undefined;
  }
  lastWorkspacePage = route;
  if (page !== "applications") detailRequest?.abort();
  if (page === "applications" || page === "home") {
    const query = currentQuery(), saved = cached(pageCache, query);
    if (saved) renderState(saved, query);
    else if (page === "applications" && stateQuery !== query) clearApplicationList();
  }
  if (page === "home") refreshHomeMail();
  if (page === "settings") window.loadSettings?.();
}

async function refreshHomeMail() {
  if (Date.now() - homeMailChecked < 30_000) return;
  homeMailChecked = Date.now();
  try {
    const gmail = await api("/api/settings/gmail", undefined, false, AbortSignal.timeout(8000));
    $("home-gmail").dataset.connected = gmail.connected && !gmail.storage_blocked && !gmail.replacement_pending;
    setText("home-gmail", gmail.storage_blocked ? "Gmail status unavailable. See Settings." :
      gmail.replacement_pending ? "Gmail authorization pending. See Settings." :
      gmail.connected ? "Gmail connected" : "Gmail not connected");
  } catch {
    setText("home-gmail", "Gmail status unavailable. See Settings.");
  }
}

let historyEventOffset = 0;
async function loadHistoryActivity(offset) {
  $("newer-events").disabled = $("older-events").disabled = true;
  stableMarkup("history-events", '<li>Loading archived activity…</li>');
  try {
    const data = await api("/api/history/activity?offset=" + offset, undefined, false, AbortSignal.timeout(8000));
    const {events} = data;
    historyEventOffset = data.offset;
    $("newer-events").disabled = !data.offset;
    $("older-events").disabled = !data.next;
    stableMarkup("history-events", events.map((entry) => `<li><strong>${escape(entry.company)} · ${escape(entry.title)}</strong>
      <span>${escape(entry.stage)} · ${escape(entry.message)}</span><small>${escape(new Date(entry.created_at).toLocaleString())}</small></li>`).join("") || '<li>No archived activity.</li>');
    $("history-events").scrollTop = 0;
  } catch (error) {
    stableMarkup("history-events", `<li>${escape(error.message)}</li>`);
  }
}
$("history-activity").addEventListener("toggle", () => {
  if ($("history-activity").open) loadHistoryActivity(historyEventOffset);
});
$("newer-events").addEventListener("click", () => loadHistoryActivity(Math.max(0, historyEventOffset - 40)));
$("older-events").addEventListener("click", () => loadHistoryActivity(historyEventOffset + 40));

function showFilter(category, application, query = "") {
  alertBox("action-feedback", "");
  $("filter").value = category;
  $("query").value = query;
  activeApp = application;
  clearApplicationDetails();
  pageOffset = 0;
  // Applied means every confirmed record, so it opens across all of them.
  location.hash = category === "Applied" ? "applications-all" : "applications";
  showPage();
  openDetail(Boolean(application));
  refresh();
}

// Beside the list on a wide window; a drawer over it on a narrow one.
function openDetail(open) {
  $("detail-drawer").toggleAttribute("data-open", open);
}

$("close-detail").addEventListener("click", () => openDetail(false));
document.addEventListener("keydown", (event) => { if (event.key === "Escape" && !document.querySelector("dialog[open]")) openDetail(false); });
$("status-chips").addEventListener("click", (event) => {
  const chip = event.target.closest("[data-chip]");
  if (!chip) return;
  $("filter").value = chip.dataset.chip;
  $("filter").dispatchEvent(new Event("change"));
});

function clearApplicationDetails() {
  detailRequest?.abort();
  detailSignature = "";
  $("application-detail").innerHTML = '<p class="empty">Select an application to see its status and documents.</p>';
}

function clearApplicationList() {
  tableSignature = "";
  $("application-rows").replaceChildren();
  $("queue-pages").hidden = true;
  $("empty-queue").hidden = true;
  setText("visible-count", "Loading applications…");
  clearApplicationDetails();
}

function stableMarkup(id, html) {
  const node = $(id);
  if (node.dataset.contents !== html) {
    node.innerHTML = html;
    node.dataset.contents = html;
  }
}

function badge(status) {
  return `<span class="status" data-status="${escape(status)}">${escape(status)}</span>`;
}

// Controls of the former Python preparation workflow stay hidden while it is off.
function showLegacy(enabled) {
  for (const node of document.querySelectorAll("[data-legacy]")) node.hidden = !enabled;
}

function renderHome() {
  setText("environment", state.environment + " workspace");
  if (($("home").hidden && $("search-results").hidden) || !state.home) return;
  const legacy = state.legacy_preparation;
  const {status, mode, browser, search, counts, funnel, home, home_results: results} = state;
  const running = status === "Running", paused = status === "Paused";
  const interrupted = ["RUNNING", "PAUSED"].includes(search);
  const confirmed = browser.confirmed;
  const indicator = ["Blocked", "Waiting for progress", "Completed", "Stopped"].includes(home.stage) ? home.stage : status;
  setText("engine-status", indicator);
  $("engine-status").dataset.status = indicator;
  const main = $("main-work");
  const action = running ? "pause" : paused || interrupted ? "resume" : "start";
  main.dataset.action = action;
  setText("main-work", running ? (mode === "search" || !legacy ? "Pause Searching" : "Pause Preparation")
    : action === "resume" ? (mode === "queue" && legacy ? "Resume Preparation" : "Resume Searching") : "Start Searching");
  main.disabled = busy || status === "Stopping" || (browser.active && !running && !paused) || (search === "STOPPING" && !running);
  $("prepare-work").disabled = busy || !state.saved_work || running || paused || browser.active || status === "Stopping";
  $("add-job").disabled = busy || running || paused || browser.active || status === "Stopping" || interrupted;
  $("stop-work").disabled = busy || (!running && !paused && !interrupted && !mode);
  $("prepare-work").hidden = !legacy || !state.saved_work && !running && !paused;
  $("stop-work").hidden = $("stop-work").disabled && !running;
  $("home-progress").hidden = !running && !paused && status !== "Stopping" && !home.problem;
  $("home-preparation").hidden = !legacy || !running && !paused && !browser.active;
  $("home-log").hidden = !home.events.length;
  const sources = state.sources || {alerts: [], nyc: false};
  stableMarkup("source-availability", [
    ...Object.entries({linkedin: "LinkedIn", indeed: "Indeed", glassdoor: "Glassdoor", ziprecruiter: "ZipRecruiter"})
      .map(([id, name]) => [name, sources.alerts.includes(id) ? "Gmail alerts enabled" : "Gmail alerts not enabled"]),
    ["NYC Open Data", sources.nyc ? "Enabled" : "Disabled by preferences"],
    ["Official career sites", "Targeted lookup for LinkedIn leads"], ["Workday", "Public employer postings only"],
  ].map(([name, status]) => `<div><dt>${providerIcon(name)}${name}</dt><dd>${status}</dd></div>`).join(""));
  const alertNotice = ({"no fresh job alerts": "No LinkedIn job alerts were available in the last search. LinkedIn sends alerts on its own schedule.",
    "alerts need review": "The last search found LinkedIn alerts that need posting details.",
    "mailbox unavailable": "The last LinkedIn search could not read Gmail. Check the connection in Settings.",
    "authentication required": "Connect Gmail to search LinkedIn alerts."})[sources.linkedin_status] ||
    (sources.linkedin_status === "retrieved" && Number.isInteger(sources.linkedin_retained) && sources.linkedin_retained > 0
      ? `Saved ${sources.linkedin_retained} LinkedIn ${sources.linkedin_retained === 1 ? "listing" : "listings"} from the last search.` : "");
  $("linkedin-discovery-note").hidden = !alertNotice;
  setText("linkedin-discovery-note", alertNotice || "");
  for (const [id, key] of [["count-progress", "In Progress"], ["count-ready", "Ready for My Review"],
    ["count-fully", "Fully Filled"], ["count-partially", "Partially Filled"], ["count-documents", "Documents Ready"],
    ["count-applied", "Applied"], ["count-attention", "Needs Attention"]]) {
    setText(id, key === "Applied" ? state.applied_total ?? counts[key] : counts[key]);
  }
  renderHomeProgress(home, funnel, state.notice, running, confirmed);
  renderHomeActivity(home, results);
  const browserRole = browser.label || home.browser_task.role;
  const retained = browser.retained ? `${browser.retained} prepared ${browser.retained === 1 ? "form" : "forms"} open in Chrome` : "";
  setText("browser-label", browserRole || retained || (browser.active ? "A saved browser session occupies the slot." : "No managed form is open."));
  const browserNote = confirmed ? "Employer confirmation recorded." : browser.released ? "You control Chrome"
    : home.browser_task.stage || (browser.active ? "Waiting for a verified handoff." : "");
  setText("browser-note", browserNote);
  $("browser-note").hidden = !browserNote;
  $("browser-attachments").hidden = browser.attachments == null;
  const required = browser.required_remaining == null ? "" : ` · ${browser.required_remaining} required actions remaining`;
  const readiness = browser.review_level ? `${browser.review_level === "Documents Ready" ? "Not Filled" : browser.review_level} · ` : "";
  setText("browser-attachments", browser.attachments == null ? "" : `${readiness}${browser.attachments} verified attachments${required}`);
  $("browser-remaining").hidden = !browser.remaining?.length;
  stableMarkup("browser-remaining", (browser.remaining || []).map((label) => `<li>${escape(label)}</li>`).join(""));
  const links = browser.application ? `<button data-action="continue" data-app="${escape(browser.application)}">${confirmed ? "Open Confirmation Tab" : browser.released ? "Continue Application" : "Open Existing Browser"}</button>
      <button data-action="recheck" data-app="${escape(browser.application)}">Recheck Browser</button>
      ${browser.can_close_preparation ? `<button data-action="close-preparation" data-app="${escape(browser.application)}">Close Preparation Browser</button>` : ""}` : "";
  stableMarkup("browser-actions",links);
}

const progressTime = new Intl.DateTimeFormat(undefined,{hour:"numeric",minute:"2-digit",second:"2-digit",month:"short",day:"numeric"});
const providerName = {ashby:"Ashby",greenhouse:"Greenhouse",lever:"Lever",himalayas:"Himalayas",jobicy:"Jobicy",
  adzuna:"Adzuna",remotive:"Remotive",remoteok:"Remote OK",nyc:"NYC Open Data"};

function renderHomeProgress(home, funnel, notice, running, confirmed) {
  setText("live-stage", home.stage);
  const {role, source} = home.search;
  const evaluating = home.stage === "Evaluating qualifications";
  const searching = evaluating || ["Discovering jobs","Screening job descriptions"].includes(home.stage);
  const context = [source && `${searching ? "Provider" : "Last provider"} · ${providerName[source] || source}`,
    role && `${evaluating ? "Evaluating" : "Last evaluated"} · ${role}`].filter(Boolean).join("  /  ");
  setText("live-context", context);
  $("live-context").hidden = !context;
  setText("last-progress", home.last_progress ? "Last progress · " + progressTime.format(new Date(home.last_progress)) : "No progress recorded this session");
  const hint = confirmed ? "The receipt is saved. You can close the employer tab when finished." : notice;
  $("work-hint").hidden = !hint || hint === home.problem;
  setText("work-hint", hint);
  $("live-problem").hidden = !home.problem;
  setText("live-problem",home.problem);
  $("batch-progress").hidden = !home.batch_limit;
  if (home.batch_limit) {
    setText("batch-screening-label", running && home.search.stage && !home.search.complete ? "Current batch screening" : "Saved batch screening");
    const progress = $("discovery-progress");
    if (progress.max !== home.batch_limit) progress.max = home.batch_limit;
    if (progress.value !== funnel.screened) progress.value = Math.min(funnel.screened,home.batch_limit);
    setText("live-screened", `${funnel.screened} / ${home.batch_limit} screened`);
  }
  for (const [id,key] of [["live-retrieved","retrieved"],["live-discovered","discovered"],["live-eligible","eligible"],["live-queued","queued"],
    ["live-documents","documents"],["live-forms","forms"],["live-direct","direct_routes"],["live-manual","manual_routes"],
    ["live-failed","failed"]]) setText(id, home.batch_limit ? funnel[key] : "—");
  const fitCounts = ["Strong","Target","Reach","Super Reach"];
  if (funnel.matches["Not Yet Assessed"]) fitCounts.push("Not Yet Assessed");
  setText("live-matches",home.batch_limit ? fitCounts.map((key) => `${(funnel.matches[key] || 0)} ${key}`).join(" · ") : "");
}

function renderHomeActivity(home, results) {
  setText("live-workers", `Document workers ${home.document_workers} / ${home.document_limit}`);
  setText("live-browser-workers", `Browser worker ${home.browser_workers} / 1`);
  $("lanes").hidden = !home.lanes.length;
  stableMarkup("lanes",home.lanes.map((lane) => `<li><div class="home-section-title"><strong>${escape(lane.employer)} · ${escape(lane.title)}</strong>
    <span class="lane-status" data-lane-state="${escape(lane.state)}">${escape(lane.state === "stalled" ? "No recent progress" : lane.state)}</span></div>
    <span>${escape(lane.stage)}</span><small>Resume ${escape(lane.resume)} · Cover letter ${escape(lane.cover_letter)} · Validation ${escape(lane.validation)}</small></li>`).join(""));
  const events = home.events.map((event) => `<li><time>${escape(progressTime.format(new Date(event.time)))}</time><span>${escape(event.label)}</span></li>`);
  $("latest-activity").hidden = !events.length;
  stableMarkup("latest-events",events.slice(0,2).join(""));
  stableMarkup("activity",events.join("") || '<li class="muted">No activity has been recorded this session.</li>');
  stableMarkup("home-results",results.length ? results.map((result) => {
    const title = `${result.company} · ${result.title}`;
    const query = `${result.company} ${result.title}`;
    const label = result.label === "Documents Ready" && state.legacy_preparation ? "Not Filled" : result.label;
    const name = result.search ? `<a href="#search-results" data-search-role="${escape(query)}">${escape(title)}</a>`
      : `<button class="row-title" data-filter="${escape(result.filter)}" data-app="${escape(result.application)}" data-query="${escape(query)}">${escape(title)}</button>`;
    return `<li><div>${name}${result.note ? `<small>${escape(result.note)}</small>` : ""}</div>${badge(label)}</li>`;
  }).join("") : '<li class="muted">No applications or search results are ready to advance.</li>');
}

function renderApplications() {
  if (!state || $("applications").hidden || stateQuery !== currentQuery()) return;
  const review = ["Ready for My Review", "Fully Filled", "Partially Filled", "Documents Ready"].includes($("filter").value);
  setText("applications-heading", review ? "Ready for Review" : "Applications");
  for (const [scope, total] of Object.entries(state.totals || {})) setText("total-" + scope, total);
  for (const chip of $("status-chips").children) {
    chip.querySelector("b").textContent = state.filter_counts?.[chip.dataset.chip] ?? "";
    chip.setAttribute("aria-pressed", String(chip.dataset.chip === $("filter").value));
  }
  const rows = state.rows;
  const {offset, size, total} = state.page;
  if (!rows.some((r) => r.application_id === activeApp)) {
    activeApp = rows[0]?.application_id;
    clearApplicationDetails();
  }
  setText("visible-count", total > size ? `${offset + 1}–${offset + rows.length} of ${total} applications` : `${total} ${total === 1 ? "application" : "applications"}`);
  $("queue-pages").hidden = total <= size;
  $("previous-page").disabled = offset === 0;
  $("next-page").disabled = offset + size >= total;
  $("empty-queue").hidden = rows.length !== 0;
  const html = rows.map((r) => `<tr class="${r.application_id === activeApp ? "selected" : ""}"><td>
    <button class="row-title" aria-pressed="${r.application_id === activeApp}" data-select="${escape(r.application_id)}" aria-label="${escape(r.company)} · ${escape(r.title)}">${escape(r.title)}</button>
    <span class="row-location">${escape(r.location)}</span></td><td class="row-company">${escape(r.company)}</td><td>${badge(r.display_status)}${r.progress_stage ? `<span class="row-location">${escape(r.progress_stage)}</span>` : ""}</td></tr>`).join("");
  if (tableSignature !== html) {
    const focused = document.activeElement?.dataset?.select;
    tableSignature = html;
    $("application-rows").innerHTML = html;
    if (focused) [...$("application-rows").querySelectorAll("button")].find((b) => b.dataset.select === focused)?.focus({preventScroll: true});
  }
  if (!activeApp) clearApplicationDetails();
  else updateDetails();
}

async function updateDetails() {
  const id = activeApp;
  const row = state.rows.find((r) => r.application_id === id);
  const signature = JSON.stringify([row, state.browser.released, state.browser.application]);
  if (!row || signature === detailSignature && (detailRequest || performance.now() - detailLoadedAt < 8000)) return;
  detailRequest?.abort();
  const request = new AbortController();
  detailRequest = request;
  detailSignature = signature;
  try {
    const retained = cached(applicationCache, signature);
    const data = retained ?? await api(appPath(id), undefined, false, request.signal);
    if (request.signal.aborted || $("applications").hidden || id !== activeApp || signature !== detailSignature) return;
    if (!retained) remember(applicationCache, signature, data);
    detailLoadedAt = performance.now();
    const next = data.issues || [];
    const summary = data.preparation_summary || {};
    const browser = data.retained_form || state.browser.application === id;
    const buttons = [];
    const documents = [];
    const destination = data.review_destination;
    const failure = data.preparation_failure;
    if (data.can_restore) buttons.push(`<button class="primary" data-action="restore" data-app="${escape(id)}">Restore to Ready for Review</button>`);
    if (failure?.retryable) buttons.push(`<button class="primary" data-action="retry-preparation" data-app="${escape(id)}" data-run="${escape(failure.run)}">Retry Preparation</button>`);
    if (data.can_retry_form) buttons.push(`<button data-action="retry-form" data-app="${escape(id)}">Retry Form Preparation</button>`);
    if (data.unsubmitted_recovery_session) buttons.push(`<button data-recover-unsubmitted="${escape(data.unsubmitted_recovery_session)}">I Did Not Submit — Retry Preparation</button>`);
    if (data.tailoring_upgrade_run) buttons.push(`<button class="primary" data-action="improve-tailoring" data-app="${escape(id)}" data-run="${escape(data.tailoring_upgrade_run)}">Improve Tailoring</button>`);
    if (state.legacy_preparation && data.session_available && browser && !data.archived && data.display_status !== "Applied") {
      documents.push(`<button class="primary" data-action="continue" data-app="${escape(id)}">${data.review_level ? "Continue Prepared Application" : "Continue Application"}</button>`);
      if (data.retained_form && !data.handoff_released) buttons.push(`<button data-action="close-preparation" data-app="${escape(id)}">Close Prepared Form</button>`);
    }
    if (data.review_documents?.length || data.documents_generated || (!data.candidate && data.archived)) {
      documents.push(`<button data-preview="resume" data-app="${escape(id)}">View Resume</button><button data-preview="cover_letter" data-app="${escape(id)}">View Cover Letter</button>`,
        `<button data-action="documents-folder" data-app="${escape(id)}">Open Documents Folder</button>`);
      buttons.push(`<button data-copy-path="resume" data-app="${escape(id)}">Copy Resume Path</button>
        <button data-copy-path="cover_letter" data-app="${escape(id)}">Copy Cover Letter Path</button>`);
    }
    if (data.can_record_confirmation) buttons.push('<button data-confirmation="open">Record Employer Confirmation</button>');
    if (data.can_report_submission) buttons.push('<button data-report-submission="open">I Already Submitted</button>');
    if (data.review_level) buttons.push('<button data-pursuit="open">Not Pursuing</button>');
    if (data.display_status === "Not Pursuing") buttons.push(`<button data-action="reconsider" data-app="${escape(id)}">Reconsider</button>`);
    const attached = new Map((data.completed_attachments || []).map(item => [item.kind, item.received]));
    const attachmentLabel = kind => attached.has(kind)
      ? (attached.get(kind) ? "Attached · upload accepted" : "Attached in form")
      : (kind === "cover_letter" && (summary.cover_letter_requested ?? data.cover_letter_requested) === false ? "Not requested" : "Not attached");
    const progress = state.legacy_preparation && (data.review_level || (data.documents_generated && data.display_status !== "Applied"))
      ? `<dl class="technical preparation-summary">
      <dt>Resume</dt><dd>${attachmentLabel("resume")}</dd>
      <dt>Cover letter</dt><dd>${attachmentLabel("cover_letter")}</dd>
      <dt>Fields completed</dt><dd>${escape(summary.verified_fields ?? (data.completed_fields || []).length)}</dd>
      <dt>Remaining required items</dt><dd>${escape(summary.remaining_required ?? "Unknown")}</dd>
      </dl>` : "";
    const previous = data.historical_preparation_summary || {};
    const previousProgress = previous.verified_fields || previous.verified_attachments
      ? `<p>Previous session · ${escape(previous.verified_fields || 0)} verified fields · ${escape(previous.verified_attachments || 0)} verified attachments</p>` : "";
    const completed = [...(data.completed_fields || []), ...(data.completed_attachments || []).map((item) =>
      `${item.kind === "resume" ? "Resume" : "Cover letter"} ${item.received ? "received by the upload service" : "verified in the form"}`)];
    const history = [...data.submissions.map((event) => ({...event, step: event.status})), ...data.history];
    const source = data.discovery_reference
      ? `<p>Source <a href="${escape(data.discovery_reference.url)}" target="_blank" rel="noopener noreferrer">${escape(data.discovery_reference.name)}</a></p>` : "";
    const manual = data.manual_destination
      ? `<p><a href="${escape(data.manual_destination.url)}" target="_blank" rel="noopener noreferrer">${escape(data.manual_destination.label)}</a>${data.manual_destination.verified ? "" : " · Employer destination still needs confirmation"}</p>` : "";
    const email = data.email_review;
    const emailReview = email ? `<details class="email-review"><summary>Review email match</summary>
      <p>Likely match · ${escape(data.title)} at ${escape(data.company)}</p>
      <p>Sender domain · ${escape(email.sender_domain)}</p>
      <p>Received · ${escape(new Date(email.received_at).toLocaleString())}</p>
      ${email.matched_evidence?.length ? `<p>${email.matched_evidence.map(escape).join(" · ")}</p>` : ""}
      <ul>${email.reasons.map((reason) => `<li>${escape(reason)}</li>`).join("")}</ul>
      <form data-email-review="${escape(email.message_id_sha256)}" data-app="${escape(id)}">
        ${email.can_confirm ? `<label class="check"><input type="checkbox" name="witnessed" required>
        I checked the original employer receipt and verified it identifies this exact application.</label>` : ""}
        <div class="button-row">
          ${email.can_confirm ? '<button type="submit">Confirm email match</button>' : ""}
          <button type="button" data-email-dismiss>Dismiss email match</button>
        </div>
      </form></details>` : "";
    const wasOpen = $("application-detail").querySelector("#application-technical[open]") !== null;
    const postingOpen = $("application-detail").querySelector("#application-posting[open]") !== null;
    const checklistOpen = $("application-detail").querySelector("#application-checklist[open]") !== null;
    const evidenceOpen = $("application-detail").querySelector("#application-evidence[open]") !== null;
    $("application-detail").innerHTML = `<p class="employer-name">${escape(data.company)}</p><h2>${escape(data.title)}</h2>
      ${documents.length ? `<div class="button-row">${documents.join("")}</div>` : ""}
      <p>${escape(data.location)}${data.salary && data.salary !== "Not specified" ? ` · ${escape(data.salary)}` : ""}</p>${badge(data.display_status)}
      ${data.review_level && data.match_category ? badge(fitLabel(data.match_category)) : ""}
      ${data.fit_score != null ? `<span class="muted"> ${escape(data.fit_score)}% match</span>` : ""}
      ${progress}
      <div class="button-row">${buttons.join("")}</div>
      <p id="copy-path-feedback" role="status" hidden></p>
      ${destination ? `<p class="application-destination">${data.review_level === "Documents Ready"
        ? `<a href="${escape(destination.url)}" target="_blank" rel="noopener noreferrer">${escape(destination.label || "Open Application")}</a>`
        : `Official application · ${escape(destination.url)}`}</p>` : ""}
      ${source}
      ${manual}
      ${data.posting_checked_at ? `<p class="muted">Posting reviewed ${escape(new Date(data.posting_checked_at).toLocaleString())}</p>` : ""}
      ${data.manual_destination?.instructions ? `<p class="muted">${escape(data.manual_destination.instructions)}</p>` : ""}
      <p>${escape(data.next)}</p>
      ${completed.length ? `<details><summary>Completed fields and attachments</summary><ul>${completed.map((item) => `<li>${escape(item)}</li>`).join("")}</ul></details>` : ""}
      ${failure ? `<h3>Document preparation failed</h3><p>${escape(failure.next)}</p>
        <details id="application-evidence"${evidenceOpen ? " open" : ""}><summary>Original failure evidence</summary>
        ${failure.reason && !failure.issues.length ? `<p>${escape(failure.reason)}</p>` : ""}
        ${failure.issues.length ? `<ul class="clean-list">${failure.issues.map(issue => `<li><strong>${escape(issue.rule)}</strong>
          <p>${escape(issue.message)}</p>${issue.quote ? `<p>${escape(issue.quote)}</p>` : ''}</li>`).join('')}</ul>` : ''}</details>` : ''}
      ${data.pursuit_reason ? `<p>Reason · ${escape(data.pursuit_reason)}</p>` : ""}
      ${next.length ? `<details id="application-checklist"${checklistOpen ? " open" : ""}><summary>Review checklist</summary><ul>${next.map((item) => `<li>${escape(item)}</li>`).join("")}</ul></details>` : ""}
      ${emailReview}
      ${data.job_description ? `<details id="application-posting"${postingOpen ? " open" : ""}><summary>Job description</summary><p style="white-space:pre-wrap">${escape(data.job_description)}</p></details>` : ""}
      <details id="application-technical"${wasOpen ? " open" : ""}><summary>Technical details and history</summary><dl class="technical">
        <dt>Application reference</dt><dd>${escape(data.technical.reference)}</dd><dt>Saved state</dt><dd>${escape(data.technical.saved_status)}</dd>
        ${data.technical.receipt ? `<dt>Confirmation reference</dt><dd>${escape(data.technical.receipt)}</dd>` : ""}
        ${data.technical.source ? `<dt>Confirmation source</dt><dd>${escape(data.technical.source)}</dd>` : ""}
        ${data.technical.export_pending ? "<dt>Excel export</dt><dd>Pending</dd>" : ""}
        ${data.match ? `<dt>Fit</dt><dd>${escape(data.match)}</dd>` : ""}</dl>
        ${previousProgress}
        ${history.length ? `<ul class="clean-list">${history.map((event) => `<li>${escape(event.step)}<time>${escape(event.created_at)}</time></li>`).join("")}</ul>` : ""}
      </details>`;
  } catch (error) {
    if (!request.signal.aborted && id === activeApp && !$("applications").hidden) {
      $("application-detail").textContent = error.message;
      detailSignature = "";
    }
  } finally {
    if (detailRequest === request) detailRequest = undefined;
  }
}

function currentQuery() {
  if (!$('home').hidden || !$("search-results").hidden) return 'scope=home';
  const params = new URLSearchParams({filter: $("filter").value, query: $("query").value, offset: pageOffset});
  if (recordScope() !== "current") params.set("scope", recordScope());
  return params.toString();
}

function scheduleQueueRefresh(delay = 0) {
  clearTimeout(queueTimer);
  stateRequest?.abort();
  clearApplicationList();
  const query = currentQuery(), saved = cached(pageCache, query);
  if (saved) renderState(saved, query);
  queueTimer = setTimeout(refresh, delay);
}

function renderState(value, query) {
  state = value;
  stateQuery = query;
  showLegacy(state.legacy_preparation);
  renderHome();
  renderApplications();
}

async function refresh() {
  clearTimeout(timer);
  if (stopped || document.hidden || !$("settings").hidden) {
    stateRequest?.abort();
    return;
  }
  stateRequest?.abort();
  const request = new AbortController(), query = currentQuery();
  stateRequest = request;
  try {
    const endpoint = query === 'scope=home' ? '/api/state' : '/api/applications';
    const value = await api(endpoint + "?" + query, undefined, false, AbortSignal.any([request.signal, AbortSignal.timeout(45000)]));
    if (request.signal.aborted || query !== currentQuery()) return;
    if (query !== 'scope=home' && pageOffset !== value.page.offset) {
      pageOffset = value.page.offset;
    }
    const effectiveQuery = currentQuery();
    remember(pageCache, effectiveQuery, value);
    alertBox("connection", "");
    renderState(value, effectiveQuery);
  } catch (error) {
    if (!request.signal.aborted) alertBox("connection", error.name === "TimeoutError" ? "The dashboard update timed out. Waiting for the next update." : error.message, true);
  } finally {
    if (stateRequest === request) {
      stateRequest = undefined;
      if (!request.signal.aborted && !stopped && token) timer = setTimeout(refresh, state?.status === "Running" || state?.browser.active || state?.browser.retained ? 2400 : 12000);
    }
  }
}

async function action(name, application, run) {
  if (busy || stopped) return;
  busy = true;
  if (state) renderHome();
  try {
    const outcome = await api("/api/" + name, application ? {application, ...(run ? {run} : {})} : {});
    if (name === "restore") showFilter("Ready for My Review", application);
    else if (name === "reconsider" && recordScope() === "current") showFilter("All", application);
    alertBox("action-feedback", outcome.message);
    if (outcome.stopping) {
      stopped = true;
      clearTimeout(timer);
      clearTimeout(presenceTimer);
      presence?.abort();
      alertBox("connection", "Local dashboard stopped. Use the launcher to open it again.");
    }
  } catch (error) {
    alertBox("action-feedback", error.message, true);
  } finally {
    busy = false;
    if (!stopped) refresh();
  }
}

$("add-job-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  if (busy || stopped || $("add-job").disabled) return;
  busy = true;
  renderHome();
  try {
    const data = {url: $("posting-url").value.trim()};
    if ($("posting-details").open) {
      data.posting_details = Object.fromEntries(new FormData(form));
      data.posting_details.confirmed_open = form.elements.confirmed_open.checked;
    }
    const outcome = await api("/api/add-job", data);
    form.reset();
    $("posting-details").open = false;
    alertBox("action-feedback", outcome.message);
  } catch (error) {
    alertBox("action-feedback", error.message, true);
    if (error.message.includes("posting details")) $("posting-details").open = true;
  } finally {
    busy = false;
    refresh();
  }
});

async function preview(kind, application) {
  if (!application || application !== activeApp) return;
  const url = appPath(application) + "/" + kind;
  try {
    const doc = await api(url + "/preview");
    if (application !== activeApp) return;
    setText("preview-title", kind === "resume" ? "Resume" : "Cover letter");
    $("preview-content").innerHTML = `<p class="muted">${escape(doc.name)} · Readable preview</p><button id="download-document">Download original DOCX</button>
      <article class="paper">${doc.paragraphs.map((p) => /^Heading/i.test(p.style) ? `<h3>${escape(p.text)}</h3>` : `<p>${escape(p.text)}</p>`).join("")}
      ${doc.tables.map((table) => `<table><tbody>${table.map((row) => `<tr>${row.map((cell) => `<td>${escape(cell)}</td>`).join("")}</tr>`).join("")}</tbody></table>`).join("")}</article>`;
    $("download-document").onclick = async () => {
      try {
        const response = await api(url + "/download", undefined, true);
        const blob = URL.createObjectURL(await response.blob());
        const link = document.createElement("a");
        link.href = blob; link.download = doc.name; link.click();
        setTimeout(() => URL.revokeObjectURL(blob), 1000);
      } catch (error) { alertBox("action-feedback", error.message, true); }
    };
    $("preview-dialog").showModal();
  } catch (error) { alertBox("action-feedback", error.message, true); }
}

async function copyDocumentPath(kind, application) {
  const feedback = $("copy-path-feedback");
  try {
    const {path} = await api(appPath(application) + "/" + kind + "/path");
    if (application !== activeApp || !feedback.isConnected) return;
    try {
      await navigator.clipboard.writeText(path);
      feedback.textContent = "File path copied. Paste it into the file picker.";
    } catch {
      const input = document.createElement("input");
      input.readOnly = true;
      input.value = path;
      input.setAttribute("aria-label", "Document file path");
      feedback.replaceChildren("Press Ctrl+C to copy the selected path. ", input);
      feedback.hidden = false;
      input.select();
    }
  } catch (error) {
    feedback.textContent = error.message;
  }
  feedback.hidden = false;
}

document.addEventListener("click", (event) => {
  const searchRole = event.target.closest("[data-search-role]")?.dataset.searchRole;
  if (searchRole) {
    $("search-view").value = "all";
    $("search-view").dispatchEvent(new Event("change"));
    $("search-batch").value = "";
    $("search-query").value = searchRole.slice(0,120);
    $("search-query").dispatchEvent(new Event("input"));
  }
  const target = event.target.closest("button");
  if (!target) return;
  if (target.hasAttribute("data-email-dismiss")) updateEmailMatch(target.form, "dismiss");
  const {filter, select, action: name, app, preview: kind, copyPath, close, confirmation, pursuit, reportSubmission, recoverUnsubmitted} = target.dataset;
  if (filter) showFilter(filter, app, target.dataset.query);
  if (select) openDetail(true);
  if (select && select !== activeApp) { activeApp = select; clearApplicationDetails(); renderApplications(); }
  if (name) action(name, app, target.dataset.run);
  if (kind) preview(kind, app);
  if (copyPath) copyDocumentPath(copyPath, app);
  if (close) $(close).close();
  if (confirmation && activeApp) {
    confirmationApp = activeApp;
    const row = state.rows.find((r) => r.application_id === confirmationApp);
    $("confirmation-form").reset();
    setText("confirmation-error", "");
    setText("confirmation-application", `${row.company} · ${row.title}`);
    $("confirmation-dialog").showModal();
  }
  if (reportSubmission && activeApp) {
    reportApp = activeApp;
    const row = state.rows.find((r) => r.application_id === reportApp);
    $("report-submission-form").reset();
    setText("report-submission-error", "");
    setText("report-submission-role", `${row.company} · ${row.title}`);
    $("report-submission-dialog").showModal();
  }
  if (recoverUnsubmitted && activeApp) {
    const row = state.rows.find((r) => r.application_id === activeApp);
    if (!row) return;
    recoveryTarget = {application: activeApp, session: recoverUnsubmitted};
    $("recover-unsubmitted-form").reset();
    setText("recover-unsubmitted-error", "");
    setText("recover-unsubmitted-role", `${row.company} · ${row.title}`);
    $("recover-unsubmitted-dialog").showModal();
  }
  if (pursuit && activeApp) {
    pursuitApp = activeApp;
    const row = state.rows.find((r) => r.application_id === pursuitApp);
    $("not-pursuing-form").reset();
    setText("not-pursuing-error", "");
    setText("not-pursuing-application", `${row.company} · ${row.title}`);
    $("not-pursuing-dialog").showModal();
  }
  if (target.id === "stop-server") action("stop-server");
});

async function updateEmailMatch(form, actionName) {
  if (form.dataset.working) return;
  form.dataset.working = "true";
  try {
    const application = form.dataset.app;
    const result = await api("/api/confirmation-email/" + actionName, {application,
      email_match: form.dataset.emailReview, witnessed: new FormData(form).has("witnessed")});
    if (actionName === "confirm") showFilter("Applied", application);
    alertBox("action-feedback", result.message);
    detailSignature = "";
    refresh();
  } catch (error) { alertBox("action-feedback", error.message, true); }
  finally { delete form.dataset.working; }
}

document.addEventListener("submit", (event) => {
  if (event.target.matches("form[data-email-review]")) {
    event.preventDefault();
    updateEmailMatch(event.target, "confirm");
  }
});

$("confirmation-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const fields = new FormData(form);
  const file = fields.get("evidence");
  const submit = form.querySelector('button[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  try {
    let screenshot;
    if (file?.size) {
      if (file.size > 12_000_000) throw new Error("Choose a PNG screenshot under 12 MB.");
      screenshot = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(",", 2)[1]);
        reader.onerror = () => reject(new Error("The screenshot could not be read."));
        reader.readAsDataURL(file);
      });
    }
    const again = fields.get("submitted_again");
    const result = await api("/api/confirmation", {application: confirmationApp, url: fields.get("url"),
      kind: fields.get("kind"), submitted_at: new Date(fields.get("submitted_at")).toISOString(),
      evidence: fields.get("evidence_text"), submitted_again: again ? again === "yes" : null,
      witnessed: fields.has("witnessed"), screenshot});
    $("confirmation-dialog").close();
    showFilter("Applied");
    alertBox("action-feedback", result.message);
    refresh();
  } catch (error) { setText("confirmation-error", error.message); }
  finally { submit.disabled = false; }
});

$("not-pursuing-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('button[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  try {
    const result = await api("/api/not-pursuing", {application: pursuitApp, reason: new FormData(form).get("reason")});
    $("not-pursuing-dialog").close();
    showFilter("Not Pursuing", pursuitApp);
    alertBox("action-feedback", result.message);
    refresh();
  } catch (error) { setText("not-pursuing-error", error.message); }
  finally { submit.disabled = false; }
});

$("report-submission-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('button[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  try {
    const fields = new FormData(form);
    const date = fields.get("submitted_at");
    const result = await api("/api/report-submission", {application: reportApp, witnessed: fields.has("witnessed"),
      submitted_at: date ? new Date(date).toISOString() : null});
    $("report-submission-dialog").close();
    showFilter("Confirmation pending", reportApp);
    alertBox("action-feedback", result.message);
    refresh();
  } catch (error) { setText("report-submission-error", error.message); }
  finally { submit.disabled = false; }
});

$("recover-unsubmitted-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('button[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  const target = recoveryTarget;
  try {
    setText("recover-unsubmitted-error", "Checking saved submission evidence…");
    const result = await api("/api/recover-unsubmitted", {...target, confirmed: form.elements.confirmed.checked});
    $("recover-unsubmitted-dialog").close();
    showFilter("All", target.application);
    alertBox("action-feedback", result.message);
    refresh();
  } catch (error) { setText("recover-unsubmitted-error", error.message); }
  finally { submit.disabled = false; }
});

for (const [id, event] of [["filter", "change"], ["query", "input"]]) {
  $(id).addEventListener(event, () => { pageOffset = 0; activeApp = undefined; scheduleQueueRefresh(event === "input" ? 120 : 0); });
}
for (const [id, direction] of [["previous-page", -1], ["next-page", 1]]) {
  $(id).addEventListener("click", () => {
    pageOffset = Math.max(0, state.page.offset + direction * state.page.size);
    activeApp = undefined;
    clearApplicationDetails();
    scheduleQueueRefresh();
  });
}
window.addEventListener("hashchange", () => {
  showPage();
  refresh();
});
window.addEventListener("pagehide", () => {
  clearTimeout(presenceTimer);
  presence?.abort();
  presence = undefined;
});
window.addEventListener("pageshow", keepDashboardPresent);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) keepDashboardPresent();
  refresh();
});

async function openDashboard() {
  if (launchGrant) {
    try {
      const response = await fetch("/api/launch", {method: "POST", cache: "no-store", signal: AbortSignal.timeout(10000),
        headers: {"Content-Type": "application/json"}, body: JSON.stringify({grant: launchGrant})});
      if (!response.ok) throw new Error();
      token = (await response.json()).session;
      sessionStorage.setItem("job-engine-session", token);
    } catch {
      alertBox("connection", "This launch link expired. Open Job Engine from the launcher again.", true);
      return;
    }
  }
  keepDashboardPresent();
  showPage();
  refresh();
  if (launchGrant) window.dispatchEvent(new Event("dashboard-data-changed"));
}

openDashboard();
