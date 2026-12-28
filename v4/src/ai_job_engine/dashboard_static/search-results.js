"use strict";

{
  const root = "/api/search-results";
  const dialog = $("search-detail-dialog");
  const time = new Intl.DateTimeFormat("en-US", {dateStyle: "medium", timeStyle: "short", timeZone: "America/New_York"});
  const date = (value) => value ? time.format(new Date(value)) + " ET" : "—";
  const jobColumns = [
    ["company", "Employer and title"], ["location", "Location"], ["salary", "Salary"], ["source", "Source"],
    ["fit", "Fit"], ["readiness", "Application readiness"], ["status", "Workflow status"], ["reason", "Reason or next step"],
  ];
  const providerColumns = [
    ["provider", "Provider / search"], ["outcome", "Request outcomes"], ["requests", "Requests / cache"],
    ["returned", "Returned"], ["retained", "Retained / relevant"], ["duplicates", "Duplicates"],
    ["error_count", "Errors"], ["retry_at", "Cooldown until"],
  ];
  const metrics = [
    ["screened", "Screened"], ["eligible", "Broadly eligible"], ["actionable", "Eligible for Preparation"],
    ["manual_completion", "Manual Completion"], ["needs_verification", "Needs Verification"],
    ["excluded", "Historical/Excluded"], ["verified_direct", "Verified direct routes"], ["verified_manual", "Verified manual routes"],
    ["queued", "Queued for preparation"], ["documents", "Documents prepared"],
  ];
  let current, offset = 0, historyPage, sort = "fit", direction = "asc";
  let timer, generation = 0, detailGeneration = 0, historyGeneration = 0, listRequest, detailRequest;
  const resultsCache = new Map(), jobCache = new Map();
  const isCoverage = () => $("search-view").value === "providers";
  const scope = () => location.hash === "#history-searches" ? "history" : "active";
  let lastScope = scope();
  const isVisible = () => !$("search-results").hidden && !document.hidden && !stopped;
  const value = (text) => escape(text || "—");
  const li = (items) => items.map((item) => `<li>${escape(item)}</li>`).join("");
  const link = (url, label) => `<a href="${escape(url)}" target="_blank" rel="noopener noreferrer">${escape(label)}</a>`;
  const sortLabel = (column) => sort === column ? (direction === "asc" ? " ↑" : " ↓") : "";

  function updateMarkup(id, markup) {
    const node = $(id);
    if (markup === node.dataset.contents) return;
    node.innerHTML = markup;
    node.dataset.contents = markup;
  }

  async function history(offset = 0) {
    const request = ++historyGeneration;
    try {
      const data = await api(root + "/batches?" + new URLSearchParams({offset, scope: scope()}));
      if (request !== historyGeneration) return;
      historyPage = data.page;
      const selected = $("search-batch").value;
      const available = data.batches.some((batch) => batch.id === selected);
      const previous = $("search-batch").selectedOptions[0]?.textContent;
      updateMarkup("search-batch", '<option value="">Latest run</option>' +
        (selected && !available ? `<option value="${escape(selected)}">${escape(previous)}</option>` : "") +
        data.batches.map((batch) => `<option value="${escape(batch.id)}">${escape(date(batch.created_at))} · ${escape(batch.status)}</option>`).join(""));
      $("search-batch").value = selected;
      $("search-history-pages").hidden = historyPage.total <= historyPage.size;
      $("newer-batches").disabled = !historyPage.offset;
      $("older-batches").disabled = historyPage.offset + historyPage.size >= historyPage.total;
      setText("search-history-count", historyPage.total > historyPage.size
        ? `Historical batches ${historyPage.offset + 1}–${historyPage.offset + data.batches.length} of ${historyPage.total}`
        : "");
    } catch (error) {
      if (request === historyGeneration) alertBox("search-feedback", error.message, true);
    }
  }

  function renderSummary(batch, totals) {
    $("search-summary").hidden = !batch;
    if (!batch) return;
    const historical = Boolean($("search-batch").value);
    setText("search-run-title", historical ? "Historical run" : "Latest run");
    setText("search-run-meta", `${date(batch.created_at)} · ${batch.status}${batch.mode === "test" ? " · Test batch" : ""}`);
    setText("search-run-error", batch.error || "");
    updateMarkup("search-milestones", metrics.map(([key, label]) =>
      `<div><dt>${label}</dt><dd>${totals[key]}</dd></div>`).join(""));
    setText("search-discovery-milestones", `${totals.complete} complete descriptions · ${totals.authorized_qualified} authorized and qualified · ${totals.ready_for_review} ready for review`);
    setText("search-summary-note", historical
      ? "Qualifications and descriptions are from this run. Preparation gates and duplicate protection reflect the current workspace. Queue records may have moved to a later batch."
      : "Broad eligibility is the saved fit and eligibility assessment. Preparation also depends on workspace authorization and the applicable job and workflow gates.");
    const holds = Object.entries(totals.unqueued_reasons);
    const unqueued = holds.reduce((total, [, count]) => total + count, 0);
    const composition = ["Strong", "Target", "Reach", "Super Reach"].map((fit) => `${totals.fits[fit] || 0} ${fit}`).join(" · ");
    $("search-held").hidden = !holds.length;
    if (holds.length) {
      const heading = `${unqueued} broadly eligible jobs still have preparation holds`;
      setText("search-held-title", heading);
      updateMarkup("search-held-reasons", `<li class="muted">${escape(composition)}</li>` +
        holds.map(([reason, count]) => `<li><strong>${count}</strong> ${escape(reason)}</li>`).join(""));
    }
  }

  function jobCells(row) {
    return `<td><button class="row-title" data-search-job="${escape(row.id)}">${escape(row.title)}</button>
      <span class="row-location">${escape(row.company)}</span></td>
      <td>${value(row.location)}</td><td>${value(row.salary)}</td>
      <td class="search-job-source"><span class="provider-label">${providerIcon(row.source)}${row.attribution_url ? link(row.attribution_url, row.source) : escape(row.source)}</span></td>
      <td>${badge(row.fit)}${row.score == null ? '' : `<span class="row-location">${escape(row.score)}%</span>`}</td><td>${escape(row.readiness)}</td><td>${escape(row.status)}
        ${row.posting_status === row.status ? '' : `<span class="row-location">${escape(row.posting_status)}</span>`}
        ${row.qualification_status ? `<span class="row-location">${escape(row.qualification_status)}</span>` : ''}</td><td><span class="reason-preview">${value(row.reason)}</span></td>`;
  }

  function providerCells(row) {
    const terms = [row.query, row.location, row.category, row.seniority].filter(Boolean).join(" · ");
    const exclusions = Object.entries(row.intake).filter(([name]) => name !== "Duplicate source observations");
    return `<td><strong>${escape(row.provider || row.board)}</strong>
        ${row.provider && row.board ? `<span class="row-location">${escape(row.board)}</span>` : ""}
        ${row.endpoint_labels?.length ? `<span class="row-location">${escape(row.endpoint_labels.join(" · "))}</span>` : ""}
        ${terms ? `<span class="row-location">${escape(terms)}</span>` : ""}</td>
      <td>${value(row.states.join(", "))}${row.truncated ? '<span class="row-location">Bounded sample</span>' : ""}</td>
      <td>${row.requests} requests<span class="row-location">${row.cache_hits} cache hits</span></td>
      <td>${row.responses ? row.returned : "—"}</td>
      <td>${row.visits ? row.retained : "—"}${row.visits ? `<span class="row-location">${row.relevant} relevant</span>` : ""}${exclusions.map(([reason, count]) =>
        `<span class="row-location">${count} ${escape(reason)}</span>`).join("")}</td>
      <td>${row.duplicates ?? "—"}</td>
      <td>${row.error_count ? escape(row.errors.join(" · ")) : "—"}${row.error_count > 1
        ? `<span class="row-location">${row.error_count} saved errors</span>` : ""}</td>
      <td>${escape(date(row.retry_at))}</td>`;
  }

  function render(data) {
    const coverage = isCoverage();
    const {batch, rows, page, summary} = data;
    const focused = document.activeElement?.dataset;
    renderSummary(batch, summary);
    setText("search-count", page.total ? `${page.offset + 1}–${page.offset + rows.length} of ${page.total} ${coverage ? "provider searches" : "jobs"}` : "");
    setText("search-empty", !batch ? (scope() === "history" ? "No historical searches." : "No searches in this workspace yet.") : coverage
      ? "No saved provider diagnostics match this view."
      : $("search-view").value === "actionable" && !$("search-query").value
        ? "No saved jobs are ready to advance. Check Needs Verification for the saved holds."
        : "No saved jobs match this view.");
    $("search-empty").hidden = rows.length !== 0;
    $("search-scroll").hidden = !batch;
    $("search-pages").hidden = page.total <= page.size;
    $("previous-results").disabled = page.offset === 0;
    $("next-results").disabled = page.offset + page.size >= page.total;
    $("coverage-note").hidden = !coverage || !batch;
    updateMarkup("search-columns", (coverage ? providerColumns : jobColumns).map(([key, label]) =>
      `<th scope="col"${sort === key ? ` aria-sort="${direction === "asc" ? "ascending" : "descending"}"` : ""}>
        <button class="row-title" data-search-sort="${key}">${label}${sortLabel(key)}</button></th>`).join(""));
    updateMarkup("search-rows", rows.map((row) => `<tr>${coverage ? providerCells(row) : jobCells(row)}</tr>`).join(""));
    if (focused?.searchJob) [...$("search-rows").querySelectorAll("button")]
      .find((button) => button.dataset.searchJob === focused.searchJob)?.focus({preventScroll: true});
    if (focused?.searchSort) $("search-columns").querySelector(`[data-search-sort="${focused.searchSort}"]`)?.focus({preventScroll: true});
  }

  function parameters() {
    return new URLSearchParams({scope: scope(), batch: $("search-batch").value, view: $("search-view").value,
      query: $("search-query").value, sort, direction, offset}).toString();
  }

  function applyResults(data) {
    if (current?.batch?.id !== data.batch?.id && !$("search-batch").value && current) history(historyPage?.offset);
    offset = data.page.offset;
    current = data;
    alertBox("search-feedback", "");
    render(data);
  }

  async function refresh() {
    clearTimeout(timer);
    timer = undefined;
    if (!isVisible() || dialog.open) return;
    listRequest?.abort();
    const request = new AbortController(), version = generation, params = parameters();
    listRequest = request;
    try {
      const data = await api(root + "?" + params, undefined, false, request.signal);
      if (request.signal.aborted || version !== generation || !isVisible() || dialog.open) return;
      applyResults(data);
      remember(resultsCache, parameters(), data);
    } catch (error) {
      if (!request.signal.aborted && version === generation && isVisible()) alertBox("search-feedback", error.message, true);
    } finally {
      if (listRequest === request) listRequest = undefined;
      if (!request.signal.aborted && isVisible() && !dialog.open && timer === undefined) {
        const live = ["RUNNING", "STOPPING"].includes(current?.batch?.status);
        timer = setTimeout(refresh, live ? 4000 : 30000);
      }
    }
  }

  function schedule(delay = 0, clear = true) {
    generation++;
    listRequest?.abort();
    clearTimeout(timer);
    if (!isVisible()) return;
    const saved = cached(resultsCache, parameters());
    if (saved) applyResults(saved);
    else if (clear) {
      updateMarkup("search-rows", "");
      $("search-pages").hidden = true;
      $("search-empty").hidden = true;
      setText("search-count", "Loading saved results…");
    }
    timer = setTimeout(refresh, delay);
  }

  function requirementList(qualification, priority) {
    const requirements = qualification.requirements.filter((item) => item.priority === priority);
    return requirements.length ? `<ul class="clean-list">${requirements.map((item) =>
      `<li><strong>${escape(item.quote)}</strong>
      ${item.matched.length ? `<div>Supported · ${escape(item.matched.join(", "))}</div>` : ""}
      ${item.missing.length ? `<div>Missing or unsupported · ${escape(item.missing.join(", "))}</div>` : ""}
      ${item.confirmed_gaps.length ? `<div>Confirmed gap · ${escape(item.confirmed_gaps.join(", "))}</div>` : ""}
      ${item.transferable.length ? `<div>Transferable · ${escape(item.transferable.join(", "))}</div>` : ""}
      </li>`).join("")}</ul>` : '<p>No requirements in this category were recorded.</p>';
  }

  function evidenceMarkup(facts) {
    return facts.map((fact) => `<li><strong>${escape(fact.project || fact.employer)}</strong>
      <span class="row-location">${escape([fact.employer !== fact.project ? fact.employer : "",
        fact.personal ? "Personal project" : "", fact.status === "completed" ? "" : fact.status].filter(Boolean).join(" · "))}</span>
      ${fact.text ? `<div class="fact-text">${escape(fact.text)}</div>` : ''}</li>`).join("");
  }

  function detailMarkup(job) {
    const q = job.qualification;
    const verification = job.verification || {};
    const provider = job.provider_verification || {};
    const application = job.application;
    const existing = [application.application_status, application.confirmation, application.attempt_state && "Submission attempt " + application.attempt_state]
      .filter(Boolean).join(" · ");
    const evidence = evidenceMarkup(job.evidence);
    const destination = job.destination
      ? `<p>${link(job.destination.url, job.destination.label)} · ${job.destination.publisher ? "Publisher application route" : job.destination.verified ? "Verified destination" : "Verification pending"}</p>
        ${job.destination.instructions ? `<p>${escape(job.destination.instructions)}</p>` : ""}`
      : job.review_level
        ? '<p>Continue the existing employer form from <a href="#applications">Applications</a>.</p>'
        : "<p>No Apply action is available for this saved posting.</p>";
    const preparation = job.reason || (job.forms ? "This batch reached Ready for Review."
      : job.documents ? "This batch prepared documents." : job.queued ? "The batch has a saved preparation queue entry."
        : "No preparation decision was saved.");
    return `<p>${escape([job.company, job.location, job.salary, job.source].filter(Boolean).join(" · "))}</p>
      <div class="button-row">${badge(job.fit)}${badge(job.readiness)}</div>
      <h3>Preparation decision</h3><p>${escape(preparation)}</p>
      ${job.gate && job.gate !== job.reason ? `<p>Applicable gate · ${escape(job.gate)}</p>` : ""}
      <h3>Application and duplicate status</h3>
      ${job.exclusion_status ? `<p>${escape(job.exclusion_status)} · ${escape(job.status)}</p>` : ""}
      <p>${escape(existing ? "Existing application · " + existing : job.duplicate
        ? "Submission history is linked to this exact employer posting."
        : "No application for this job in the current ledger.")}</p>
      <p>${escape(job.duplicate_reason || (job.duplicate ? "Protected by submission history." : "No duplicate protection was found for this job."))}</p>
      <h3>Application destination</h3>${destination}
      ${verification.route ? `<p>${escape(verification.route)}</p>` : ""}
      ${job.source_url && job.source_url !== job.destination?.url ? `<p>${link(job.source_url, "Open saved source listing")}</p>` : ""}
      ${job.source_url && job.source.startsWith("LinkedIn") && !job.excluded && !job.destination?.verified
        ? '<button data-import-posting>Paste posting details</button>' : ""}
      <h3>Posting verification</h3><p>${escape(job.posting_status)}</p>
      ${verification.verification_reason ? `<p>${escape(verification.verification_reason)}</p>` : ""}
      ${verification.reused_from ? '<p>Evidence from a matching saved observation.</p>' : ""}
      ${verification.code ? `<p>${escape([verification.endpoint_label, verification.code, verification.http_status && "HTTP " + verification.http_status,
        verification.retry_at && "Retry after " + date(verification.retry_at)].filter(Boolean).join(" · "))}</p>` : ""}
      ${provider.status ? `<p>${escape([provider.endpoint, provider.status, provider.http && "HTTP " + provider.http,
        provider.retry_at && "Retry after " + date(provider.retry_at)].filter(Boolean).join(" · "))}</p>` : ""}
      ${provider.reason && provider.reason !== provider.status ? `<p>${escape(provider.reason)}</p>` : ""}
      ${verification.checked_at ? `
        <p>${escape([verification.availability, verification.employment, date(verification.checked_at)].filter(Boolean).join(" · "))}</p>
        ${verification.finding ? `<p>${escape(verification.finding)}</p>` : ""}
        ${verification.salary_note ? `<p>${escape(verification.salary_note)}</p>` : ""}
        ${job.employer_reference ? `<p>${link(job.employer_reference, "Employer posting evidence")}</p>` : ""}
        ${job.verification_reference ? `<p>${link(job.verification_reference, "Public verification source")}</p>` : ""}` : ""}
      <h3>Qualification reasoning</h3>
      ${job.qualification_checked_at ? `<p>Reassessed ${escape(date(job.qualification_checked_at))}</p>` : ""}
      ${job.original_assessment?.outcome ? `<p>Original batch assessment · ${escape(job.original_assessment.outcome)} ${escape(job.original_assessment.score)}% · ${escape(job.original_assessment.version)}</p>` : ""}
      ${job.qualification_status ? `<p>${escape(job.qualification_status)}</p>` : ""}
      ${q ? `<p>${escape(q.outcome)} · Score ${q.score} · Career ${escape(q.career_status)} · Geography ${escape(q.geography_status)} · Eligibility ${escape(q.eligibility_status)}</p>
        <ul>${li([...new Set([...q.reasons, ...q.eligibility_issues, ...q.unverified])])}</ul>
        <h3>Matching approved skills and experience</h3><p>${escape(q.matched_skills.join(", ") || "No matched skills were recorded.")}</p>
        ${evidence ? `<ul id="search-evidence" class="clean-list">${evidence}</ul><button data-full-evidence>Show full evidence</button>` : ""}
        ${job.evidence_unavailable ? "<p>Some cited evidence is unavailable in the saved Career Bank revision.</p>" : ""}
        <h3>Missing or unsupported skills</h3><p>${escape(q.missing_skills.join(", ") || "No missing skills were recorded.")}</p>
        <h3>Mandatory requirements</h3>${requirementList(q, "required")}
        <h3>Preferred requirements</h3>${requirementList(q, "preferred")}`
        : job.description_quality !== "full" ? "<p>Not Yet Assessed</p>" : "<p>No saved qualification assessment is available.</p>"}
      <h3>Saved job description</h3>
      ${job.description_quality !== "full" ? `<p>Description quality · ${escape(job.description_quality)}</p>` : ""}
      <p class="saved-description">${escape(job.description)}</p>`;
  }

  async function openJob(id) {
    const batch = current?.batch;
    if (!batch || dialog.open) return;
    const request = ++detailGeneration;
    detailRequest?.abort();
    const controller = new AbortController();
    detailRequest = controller;
    clearTimeout(timer);
    setText("search-detail-title", "Job details");
    setText("search-detail", "Loading saved job…");
    dialog.showModal();
    try {
      const path = root + "/" + encodeURIComponent(batch.id) + "/" + encodeURIComponent(id);
      const retained = cached(jobCache, path);
      const data = retained ?? await api(path + "?evidence=summary", undefined, false, controller.signal);
      if (request !== detailGeneration || !dialog.open) return;
      if (!retained) remember(jobCache, path, data);
      setText("search-detail-title", data.title);
      $("search-detail").innerHTML = detailMarkup(data);
      $("search-detail").querySelector('[data-import-posting]')?.addEventListener('click', () => {
        dialog.close();
        openPostingImport(data);
      });
      const evidenceButton = $("search-detail").querySelector('[data-full-evidence]');
      evidenceButton?.addEventListener('click', async () => {
        evidenceButton.disabled = true;
        try {
          const full = await api(path + '?evidence=only', undefined, false, controller.signal);
          if (request !== detailGeneration || !dialog.open) return;
          $('search-evidence').innerHTML = evidenceMarkup(full.evidence);
          evidenceButton.hidden = true;
        } catch (error) {
          if (request === detailGeneration && !controller.signal.aborted) {
            evidenceButton.textContent = 'Retry loading full evidence';
            evidenceButton.disabled = false;
          }
        }
      });
    } catch (error) {
      if (!controller.signal.aborted && request === detailGeneration && dialog.open) setText("search-detail", error.message);
    }
  }

  $("search-scroll").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (button?.dataset.searchJob) openJob(button.dataset.searchJob);
    if (button?.dataset.searchSort) {
      const column = button.dataset.searchSort;
      direction = sort === column && direction === "asc" ? "desc" : "asc";
      sort = column;
      offset = 0;
      schedule();
    }
  });
  $("search-view").addEventListener("change", () => {
    const previouslyCoverage = providerColumns.some(([column]) => column === sort);
    const coverage = isCoverage();
    if (coverage !== previouslyCoverage) {
      sort = coverage ? "provider" : "fit";
      direction = "asc";
      $("search-query").value = "";
    }
    setText("search-label", coverage ? "Find a provider search" : "Find a job");
    $("search-query").placeholder = coverage ? "Provider, query, or outcome" : "Employer, title, or location";
    offset = 0;
    schedule();
  });
  $("search-batch").addEventListener("change", () => { offset = 0; schedule(); });
  $("search-query").addEventListener("input", () => { offset = 0; schedule(180); });
  $("refresh-results").addEventListener("click", () => { resultsCache.clear(); jobCache.clear(); history(historyPage?.offset); schedule(); });
  for (const [id, step] of [["previous-results", -1], ["next-results", 1]]) {
    $(id).addEventListener("click", () => {
      if (!current) return;
      offset = current.page.offset + step * current.page.size;
      schedule();
    });
  }
  for (const [id, step] of [["newer-batches", -1], ["older-batches", 1]]) {
    $(id).addEventListener("click", () => history(historyPage.offset + step * historyPage.size));
  }
  dialog.addEventListener("close", () => { detailGeneration++; detailRequest?.abort(); schedule(0, false); });
  window.addEventListener("hashchange", () => {
    if (isVisible()) {
      if (lastScope !== scope()) {
        lastScope = scope();
        historyGeneration++;
        historyPage = current = undefined;
        offset = 0;
        $("search-batch").value = "";
        $("search-query").value = "";
        $("search-view").value = "all";
        sort = "fit";
        direction = "asc";
        if (dialog.open) dialog.close();
      }
      if (!historyPage) history();
      schedule();
    }
    else { generation++; listRequest?.abort(); clearTimeout(timer); if (dialog.open) dialog.close(); }
  });
  window.addEventListener("dashboard-data-changed", () => { resultsCache.clear(); jobCache.clear(); if (isVisible()) schedule(); });
  document.addEventListener("visibilitychange", () => { if (isVisible()) schedule(); else listRequest?.abort(); });
  if (isVisible()) {
    if (scope() === "history") $("search-view").value = "all";
    history();
    schedule();
  }
}
