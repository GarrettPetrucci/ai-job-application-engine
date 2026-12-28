"use strict";

let mailStatusTimer, mailRequest, preferencesRequest, mailState;
let preferencesReady = false, savedAutoCheck = false, mailActionInFlight = false, mailActionError = "";
const editorInputs = [...document.querySelectorAll("#settings form:not(#settings-email) :is(input, textarea, button)")];
for (const input of editorInputs) input.disabled = true;

async function settingsRequest(path, data, signal) {
  const timeout = AbortSignal.timeout(6500);
  try {
    return await api(path, data, false, signal ? AbortSignal.any([signal, timeout]) : timeout);
  } catch (error) {
    if (timeout.aborted) throw new Error("The dashboard did not respond in time. Wait for any current operation, then try again.");
    if (error instanceof SyntaxError || error instanceof TypeError)
      throw new Error("The local dashboard could not be reached. Reopen it from the launcher and try again.");
    throw error;
  }
}

function renderGmail(gmail) {
  mailState = gmail;
  const busy = gmail.busy || mailActionInFlight;
  const canCheck = gmail.available && gmail.connected && !gmail.replacement_pending;
  setText("gmail-state", gmail.status + (gmail.connected && gmail.email ? " · " + gmail.email : ""));
  setText("gmail-result", mailActionError || gmail.problem || gmail.message || gmail.dependency_warning || "");
  const diagnostics = gmail.diagnostics;
  $("gmail-diagnostics").hidden = !Number.isInteger(diagnostics?.messages);
  if (Number.isInteger(diagnostics?.messages)) {
    const comparisons = Number.isInteger(diagnostics.comparisons) ? ` Application comparisons: ${diagnostics.comparisons}.` : "";
    const deferred = diagnostics.deferred_search_windows ? ` Busy supplemental time windows skipped: ${diagnostics.deferred_search_windows}.` : "";
    setText("gmail-diagnostic-counts", `Gmail searches: ${diagnostics.searches}. Unique messages: ${diagnostics.messages}.${comparisons}${deferred}`);
    const items = [
      ...Object.entries(diagnostics.decisions || {}),
      ...Object.entries(diagnostics.rejected_comparisons || {}).map(([reason, count]) => [reason + " (comparisons)", count]),
    ].map(([reason, count]) => {
      const item = document.createElement("li");
      item.textContent = reason + " · " + count;
      return item;
    });
    $("gmail-diagnostic-results").replaceChildren(...items);
  }
  $("gmail-setup").hidden = gmail.configured || gmail.storage_blocked;
  $("gmail-client").disabled = gmail.storage_blocked || busy;
  $("gmail-connect").disabled = !gmail.available || !gmail.configured || busy;
  $("gmail-check").disabled = !canCheck || busy;
  $("gmail-disconnect").disabled = !gmail.connected && !gmail.busy || mailActionInFlight;
  const settings = $("settings-email");
  const enabled = settings.elements.email_confirmation_auto_check;
  enabled.disabled = settings.querySelector('button[type="submit"]').disabled = !preferencesReady || (!canCheck && !savedAutoCheck);
  clearTimeout(mailStatusTimer);
  if (gmail.busy && !$("settings").hidden) mailStatusTimer = setTimeout(refreshGmail, 1500);
}

async function refreshGmail() {
  clearTimeout(mailStatusTimer);
  mailRequest?.abort();
  const request = new AbortController();
  mailRequest = request;
  $("gmail-refresh").disabled = true;
  try {
    const gmail = await settingsRequest("/api/settings/gmail", undefined, request.signal);
    if (!gmail || typeof gmail.status !== "string") throw new Error("The dashboard returned an incomplete Gmail status. Reopen it from the launcher and try again.");
    if (!request.signal.aborted && !$("settings").hidden) renderGmail(gmail);
  } catch (error) {
    if (!request.signal.aborted && !$("settings").hidden)
      renderGmail({status:"Gmail status unavailable. Select Retry status.", storage_blocked:true, problem:error.message});
  } finally {
    if (mailRequest === request) $("gmail-refresh").disabled = false;
  }
}

window.loadSettings = async () => {
  preferencesRequest?.abort();
  const request = new AbortController();
  preferencesRequest = request;
  if (!mailState) setText("gmail-state", "Loading Gmail connection…");
  void refreshGmail();
  try {
    const saved = await settingsRequest("/api/settings?scope=preferences", undefined, request.signal);
    if (request.signal.aborted || $("settings").hidden) return;
    showLegacy(saved.legacy_preparation);
    for (const key of ["name","email","location","linkedin"]) setText("setting-"+key, saved.profile[key] || "Unavailable");
    $("settings-profile").elements.github.value = saved.profile.github;
    const fields = $("settings-search").elements;
    fields.target_titles.value = saved.search.target_titles.join("\n");
    fields.include_us_remote.checked = saved.search.include_us_remote;
    fields.salary_attractive_min.value = saved.search.salary_attractive_min ?? "";
    setText("setting-locations", "Saved location priorities · " + saved.location_priorities.map((group) => group.join(", ")).join(" / "));
    setText("setting-employment", saved.full_time_only ? "Employment policy · Full-time only" : "Employment policy · See saved preferences");
    const preparation = $("settings-preparation").elements;
    for (const key of ["preparation_enabled", "automatic_form_preparation", "automatic_document_attachment"]) preparation[key].checked = saved[key];
    preparation.max_qualified.value = saved.discovery.max_qualified;
    preparation.retained_application_forms.value = saved.retained_application_forms;
    setText("setting-workers", `${saved.search.preparation_workers} document workers · 1 employer browser worker`);
    const writing = saved.writing;
    if (writing) $("writer-settings").innerHTML = `<dt>Writer</dt><dd>${escape(writing.writer === "chatgpt" ? "ChatGPT" : writing.writer)}${writing.model ? " · " + escape(writing.model) : ""}</dd>
      <dt>Ollama fallback</dt><dd>${writing.ollama_fallback ? "On" : "Off"}</dd>`;
    savedAutoCheck = saved.email_confirmation_auto_check;
    $("settings-email").elements.email_confirmation_auto_check.checked = savedAutoCheck;
    const discovery = $("settings-discovery").elements;
    for (const [key, value] of Object.entries(saved.discovery)) {
      if (key === "discover_job_alerts") discovery[key].checked = value;
      else discovery[key].value = value;
    }
    for (const key of ["linkedin","indeed","glassdoor","ziprecruiter"])
      discovery["alert_"+key].checked = saved.job_alert_providers.includes(key);
    const names = {nyc:"NYC Open Data",himalayas:"Himalayas",jobicy:"Jobicy",remotive:"Remotive",remoteok:"Remote OK",
      greenhouse:"Greenhouse",lever:"Lever",ashby:"Ashby",smartrecruiters:"SmartRecruiters",adzuna:"Adzuna"};
    $("provider-settings").innerHTML = saved.providers.map(provider =>
      `<label class="check"><input type="checkbox" name="provider_${provider.id}" ${provider.enabled ? "checked" : ""}> ${providerIcon(provider.id)}${names[provider.id]} <small>${escape(provider.enabled ? provider.status : "Disabled")}</small></label>`).join("");
    for (const input of editorInputs) input.disabled = false;
    preferencesReady = true;
    if (mailState) renderGmail(mailState);
  } catch (error) {
    if (!request.signal.aborted && !$("settings").hidden) alertBox("settings-status", error.message, true);
  }
};

for (const section of ["profile","search","preparation","email","discovery"]) {
  $("settings-"+section).addEventListener("submit", async (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(event.currentTarget));
    if (section === "search") {
      data.target_titles = data.target_titles.split(/\r?\n/).map((title) => title.trim()).filter(Boolean);
      data.salary_attractive_min = data.salary_attractive_min === "" ? null : Number(data.salary_attractive_min);
    }
    for (const input of event.currentTarget.querySelectorAll('[type="checkbox"]')) data[input.name] = input.checked;
    if (section === "preparation") {
      data.max_qualified = Number(data.max_qualified);
      data.retained_application_forms = Number(data.retained_application_forms);
    }
    if (section === "discovery") {
      const selected = prefix => Object.keys(data).filter(key => key.startsWith(prefix) && data[key]).map(key => key.slice(prefix.length));
      data.providers = selected("provider_");
      data.job_alert_providers = selected("alert_");
      for (const name of ["job_alert_lookback_days","max_discovery_jobs","max_qualified"]) data[name] = Number(data[name]);
    }
    try {
      const result = await settingsRequest("/api/settings", {section, ...data});
      alertBox("settings-status", result.message);
      if (section === "email") {
        savedAutoCheck = data.email_confirmation_auto_check;
        await refreshGmail();
      }
    } catch (error) { alertBox("settings-status", error.message, true); }
  });
}

async function gmailAction(name, data = {}) {
  if (mailActionInFlight) return;
  mailActionInFlight = true;
  mailActionError = "";
  if (mailState) renderGmail(mailState);
  try {
    const result = await settingsRequest("/api/settings/gmail/"+name, data);
    setText("gmail-result", result.message);
  } catch (error) { mailActionError = error.message; }
  finally {
    mailActionInFlight = false;
    await refreshGmail();
  }
}

$("gmail-refresh").addEventListener("click", () => {
  mailActionError = "";
  refreshGmail();
});

for (const action of ["connect","check","disconnect"]) {
  $("gmail-"+action).addEventListener("click", () => gmailAction(action));
}

$("gmail-client").addEventListener("change", async (event) => {
  const file = event.target.files[0];
  try {
    if (file?.size > 32768) throw new Error("Choose a Google Desktop OAuth JSON file under 32 KB.");
    if (file) await gmailAction("import", {client: await file.text()});
  } catch (error) { setText("gmail-result", error.message); }
  finally { event.target.value = ""; }
});

if (!$("settings").hidden) window.loadSettings();
