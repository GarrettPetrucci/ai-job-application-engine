// Ready for Review answer queue in Home's sidebar. Answers are saved against the job; nothing is ever submitted.
(() => {
  const list = $("review-queue");
  const inbox = $("review-inbox");
  let jobs = [], loadedAt = 0, claude = false, openForms = 0, formLimit = 5;
  let watcher = null;
  let holdUntil = 0;   // a double-click must not approve the question that just appeared
  let opened = false;   // open the panel once when something is waiting, then leave it to the user
  let current = "", note = "", drawn = "";
  const touched = new Set();   // jobs saved on this page stay listed, so Previous can revisit them
  const skipped = new Set(JSON.parse(sessionStorage.getItem("ibSkipped") || "[]"));

  const link = (job, words) => `<a href="${escape(job.form_url)}" target="_blank" rel="noopener noreferrer">${words}</a>`;
  const label = (name) => name.startsWith("Receipt") ? "Receipt" : name.startsWith("Posting") ? "Posting link"
    : name.startsWith("Answers") ? "Saved answers" : /cover/i.test(name) ? "Cover letter" : "Résumé";
  const files = (jobId, names) => (names || []).map((name) =>
    `<button type="button" data-file="${escape(name)}" data-owner="${escape(jobId)}" title="${escape(name)}">${label(name)}</button>`).join("");

  // When something last really happened to this job, and when its open form was last read back.
  function since(value) {
    const minutes = Math.floor((Date.now() - new Date(value).getTime()) / 60000);
    if (!value || Number.isNaN(minutes)) return "";
    if (minutes < 1) return "just now";
    if (minutes < 60) return `${minutes}m ago`;
    return minutes < 1440 ? `${Math.floor(minutes / 60)}h ago` : `${Math.floor(minutes / 1440)}d ago`;
  }
  const progress = (job) => [since(job.progress_at) && `Last progress ${since(job.progress_at)}`,
    job.form === "open" && since(job.checked_at) && `form checked ${since(job.checked_at)}`].filter(Boolean).join(" · ");

  // Typed text is kept in the browser until it is saved, so a refresh or an update never loses it.
  const store = (item) => `ib:${item.job.job_id}:${item.q.id}:${item.q.text}`;
  const offered = (q) => q.answer || q.approved || q.suggestion || "";
  const typed = (item) => localStorage.getItem(store(item)) ?? offered(item.q);

  // Open forms come first, then the job with the fewest answers left, so one job is finished before the next.
  const left = (job) => job.questions.filter((q) => (q.kind === "text" || q.kind === "choice") && !q.answer).length;
  const first = (a, b) => Boolean(left(a)) - Boolean(left(b)) || (b.form === "open") - (a.form === "open") || left(a) - left(b);
  const items = () => jobs.filter((job) => !job.locked && (job.section === "questions" || touched.has(job.job_id)))
    .sort(first).flatMap((job) => job.questions.filter((q) => q.kind === "text" || q.kind === "choice")
      .map((q) => ({job, q, key: `${job.job_id}|${q.id}`})));

  // The next unanswered, unskipped question after `from`, wrapping around once.
  function following(all, from) {
    const start = all.findIndex((i) => i.key === from) + 1;
    return [...all.slice(start), ...all.slice(0, start)].find((i) => !i.q.answer && !skipped.has(i.key));
  }

  function control(item) {
    const {q} = item, value = typed(item);
    if (q.kind === "choice") {
      return `<fieldset style="border:0;padding:0;margin:0" aria-label="Answer choices">${q.options.map((o) =>
        `<label class="ib-choice"><input type="radio" name="ib-choice" value="${escape(o)}"${o === value ? " checked" : ""}> ${escape(o)}` +
        (o === q.approved ? ' <span class="ib-tag ok">your confirmed answer</span>' : o === q.suggestion && !q.answer ? ' <span class="ib-tag">suggested</span>' : "") +
        `</label>`).join("")}</fieldset>`;
    }
    return `<textarea id="ib-answer" maxlength="4000" aria-labelledby="ib-question">${escape(value)}</textarea>`;
  }

  const source = (q) => q.answer ? '<span class="ib-tag ok">Saved answer</span>'
    : q.approved ? '<span class="ib-tag ok">Your confirmed reusable answer</span>'
    : q.suggestion ? '<span class="ib-tag">Suggested by Claude, not approved</span>'
    : '<span class="ib-tag">No draft: your answer</span>';

  // The main button says what it will do: approve what is offered, or save what you changed.
  function retitle() {
    const item = items().find((i) => i.key === current), go = inbox.querySelector(".ib-go");
    if (!item || !go) return;
    const value = inbox.querySelector("textarea")?.value ?? inbox.querySelector("input[name=ib-choice]:checked")?.value ?? "";
    go.disabled = !value.trim() || Date.now() < holdUntil;
    go.textContent = item.q.answer && value === item.q.answer ? "Saved: next"
      : offered(item.q) && value === offered(item.q) ? "Approve & continue" : "Save & continue";
  }

  function drawInbox() {
    const all = items(), open = all.filter((i) => !i.q.answer);
    let item = all.find((i) => i.key === current);
    if (!item) { item = following(all, "") || open[0]; current = item ? item.key : ""; }
    // Leave the card alone while its question is unchanged, so the cursor stays where you are typing.
    const signature = JSON.stringify([current, item && [item.q, item.job.status, item.job.form_note, item.job.files],
      open.length, all.map((i) => [i.key, Boolean(i.q.answer), skipped.has(i.key)]), note, claude]);
    if (signature === drawn) return;
    drawn = signature;
    const listing = inbox.querySelector("details")?.open;
    const index = !all.length ? "" : `<details${listing ? " open" : ""}><summary>All questions (${all.length})</summary><ul>${all.map((i) =>
      `<li${i.key === current ? ' aria-current="true"' : ""}><button type="button" data-go="${escape(i.key)}">` +
      `${i.q.answer ? "✓ " : skipped.has(i.key) ? "Skipped · " : ""}${escape(i.job.company)}: ${escape(i.q.text.slice(0, 70))}</button></li>`).join("")}</ul></details>`;
    let card = `<p class="muted">${open.length ? "You skipped everything left. Open the list below to go back." : "Nothing needs your answer."}</p>`;
    if (item) {
      const same = all.filter((i) => i.job === item.job);
      card = `<div class="ib-card"><p class="ib-who"><b>${escape(item.job.company)}</b> · ${escape(item.job.title)}<br>` +
        `Question ${same.indexOf(item) + 1} of ${same.length} for this job · ${link(item.job, "posting")}</p>` +
        (item.job.form_note ? `<p class="rq-note">${escape(item.job.form_note)}</p>` : "") +
        `<span class="ib-q" id="ib-question">${escape(item.q.text)}</span>` + source(item.q) +
        (item.q.needs_user ? `<p class="rq-note">Only you know this: ${escape(item.q.needs_user)}</p>` : "") + control(item) +
        `<label class="rq-reuse"><input type="checkbox" id="ib-reuse"> Approve as my standard answer</label>` +
        `<div class="ib-buttons"><button type="button" class="ib-go" data-ib="save">Approve &amp; continue</button>` +
        (item.q.kind === "text" && offered(item.q) ? `<button type="button" data-ib="edit">Edit</button>` : "") +
        (item.q.kind === "text" && item.q.suggestion ? `<button type="button" data-ib="copy">Copy for AI Review</button>` : "") +
        `<button type="button" data-ib="previous">Previous</button><button type="button" data-ib="skip">Skip for now</button>` +
        `<button type="button" data-ib="drop" title="Stop pursuing this whole job. You can restore it below.">Skip application</button></div>` +
        `<p class="rq-docs">${files(item.job.job_id, item.job.files)}</p></div>`;
    }
    // An update must not move the cursor or untick a box on the question being worked on.
    const before = inbox.querySelector("textarea"), same = inbox.dataset.key === current;
    const caret = same && before && document.activeElement === before ? [before.selectionStart, before.selectionEnd] : null;
    const reuse = same && $("ib-reuse")?.checked;
    inbox.dataset.key = current;
    inbox.innerHTML = `<h3 class="ib-count">Needs your answer (${open.length})</h3>` +
      `<p class="rq-note" role="status">${escape(note)}</p>` + card + index;
    if (reuse) $("ib-reuse").checked = true;
    if (caret) { const box = inbox.querySelector("textarea"); box?.focus(); box?.setSelectionRange(...caret); }
    retitle();
  }

  function show(key) { current = key; note = ""; drawInbox(); }

  async function save() {
    const item = items().find((i) => i.key === current);
    const value = inbox.querySelector("textarea")?.value ?? inbox.querySelector("input[name=ib-choice]:checked")?.value ?? "";
    if (!item || !value.trim()) return;
    const go = inbox.querySelector(".ib-go");
    go.disabled = true;
    try {
      await api("/api/review-answers", {job_id: item.job.job_id, answers: {[item.q.id]: value},
        reusable: $("ib-reuse").checked ? [item.q.id] : []});
      touched.add(item.job.job_id);
      localStorage.removeItem(store(item));
      skipped.delete(item.key);
      const all = items();
      const left = all.some((i) => i.job.job_id === item.job.job_id && i.key !== item.key && !i.q.answer);
      note = left ? "Saved." : `Saved. ${item.job.company} is queued to resume.` +
        (claude ? "" : " Claude is not running: open the AI Job Engine | Lead session and say “resume the queue”.");
      current = "";   // the reload below picks the highest priority question
      holdUntil = Date.now() + 700;
      setTimeout(retitle, 750);
      await load(true);
    } catch (error) {
      note = error.message; drawn = ""; drawInbox();
    }
  }

  // Reads the card only: nothing is saved, approved or sent, so the job's place in the queue is unchanged.
  async function copy() {
    const item = items().find((i) => i.key === current), button = inbox.querySelector('[data-ib="copy"]');
    if (!item || !button) return;
    const text = [`Company: ${item.job.company}`, `Job title: ${item.job.title}`, `Question: ${item.q.text}`,
      item.q.char_limit ? `Character limit: ${item.q.char_limit}` : "",
      `Suggested answer:\n${inbox.querySelector("textarea").value}`].filter(Boolean).join("\n\n");
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = "Copied";
    } catch (error) {
      button.textContent = "Copy failed";
    }
    setTimeout(() => { button.textContent = "Copy for AI Review"; }, 2000);
  }

  async function drop() {
    const item = items().find((i) => i.key === current), button = inbox.querySelector('[data-ib="drop"]');
    if (!item || Date.now() < holdUntil) return;   // a double-click must not drop the next job too
    if (!confirm(`Stop pursuing ${item.job.company}: ${item.job.title}? You can restore it later.`)) return;
    button.disabled = true;
    try {
      note = (await api("/api/review-mark", {job_id: item.job.job_id, what: "skip_application"})).message +
        " Restore it under Not pursuing in the application queue.";
      current = "";
      holdUntil = Date.now() + 700;
      setTimeout(retitle, 750);
      await load(true);
    } catch (error) {
      note = error.message; drawn = ""; drawInbox();
    }
  }

  inbox.addEventListener("input", (event) => {
    const item = items().find((i) => i.key === current);
    if (item && event.target.matches("textarea, input[name=ib-choice]")) {
      localStorage.setItem(store(item), event.target.value);
      skipped.delete(item.key);   // answering it again takes it off the skipped list
      sessionStorage.setItem("ibSkipped", JSON.stringify([...skipped]));
      retitle();
    }
  });
  inbox.addEventListener("click", (event) => {
    const go = event.target.closest("button[data-go]");
    if (go) return show(go.dataset.go);
    const what = event.target.closest("button[data-ib]")?.dataset.ib;
    if (!what) return;
    const all = items(), at = all.findIndex((i) => i.key === current);
    if (what === "save") save();
    if (what === "edit") inbox.querySelector("textarea").focus();
    if (what === "previous" && all.length) show(all[(at - 1 + all.length) % all.length].key);
    if (what === "drop") drop();
    if (what === "copy") copy();
    if (what === "skip") {
      skipped.add(current);
      sessionStorage.setItem("ibSkipped", JSON.stringify([...skipped]));
      show(following(all, current)?.key || "");
    }
  });

  // Jobs that need something other than an answer: your step on the employer form, or nothing from you.
  function row(job) {
    const steps = job.questions.filter((q) => q.kind === "employer" || q.kind === "submit").map((q) => q.text).join(" · ");
    const check = job.section !== "manual" || job.held ? "" : job.reviewed_at ? "Quality check passed." : "Quality check pending.";
    const buttons = job.section !== "manual" ? "" : `<div class="rq-buttons">` +
      (job.form === "open" && !job.held ? `<button type="button" data-do="show" data-job="${escape(job.job_id)}">Open Application</button>` : "") +
      `<button type="button" data-do="submitted" data-job="${escape(job.job_id)}">I submitted it</button></div>`;
    return `<li><b>${escape(job.company)}</b><small>${escape(job.title)}</small>` +
      `<span class="rq-status ready">${escape(job.status)}</span>` +
      (job.section === "manual" ? `<p class="rq-note">${escape([job.form_note, steps, check].filter(Boolean).join(" "))}</p>` +
        (job.form === "open" ? "" : `<p class="rq-note">No filled form is kept. ${link(job, "Open the blank employer form")}</p>`) : "") +
      `<p class="rq-docs">${files(job.job_id, job.files)}</p>${buttons}</li>`;
  }

  function draw() {
    $("review-queue-count").textContent = jobs.filter((j) => !j.locked).length;
    drawInbox();
    if (!opened && items().some((i) => !i.q.answer)) $("review-panel").open = opened = true;
    const offline = watcher ? watcher.text : claude ? "A Claude worker is watching this queue."
      : "Claude is not running. Saved answers stay queued. To resume, open the AI Job Engine | Lead session and say “resume the queue”.";
    const limit = openForms >= formLimit
      ? ` ${openForms} filled forms are open (limit ${formLimit}), so no new one starts until one is submitted.` : "";
    const titles = {manual: "Your step on the employer form", working: "In progress", ready: "Queued to fill"};
    const groups = Object.entries(titles).map(([section, title]) => {
      const mine = jobs.filter((j) => j.section === section);
      return mine.length ? `<li class="rq-head">${title} (${mine.length})</li>` + mine.map(row).join("") : "";
    }).join("");
    const dropped = jobs.filter((j) => j.not_pursuing);
    const aside = !dropped.length ? "" : `<li class="rq-head">Not pursuing (${dropped.length})</li>` + dropped.map((job) =>
      `<li><b>${escape(job.company)}</b><small>${escape(job.title)}</small>` +
      (job.stopping ? `<p class="rq-note">A worker is still letting go of its form.</p>` : "") +
      `<p class="rq-docs">${files(job.job_id, job.files)}</p><div class="rq-buttons">` +
      `<button type="button" data-do="restore" data-job="${escape(job.job_id)}">Restore</button></div></li>`).join("");
    const unheard = jobs.filter((j) => j.no_receipt && !j.archived);
    const waiting = !unheard.length ? "" : `<li class="rq-head">Submitted, no email yet (${unheard.length})</li>` +
      unheard.map((job) => `<li><b>${escape(job.company)}</b><small>${escape(job.title)}</small>` +
        `<p class="rq-note">Not counted as applied until a confirmation arrives. Do not apply again.</p>` +
        `<div class="rq-buttons"><button type="button" data-do="archive" data-job="${escape(job.job_id)}">Archive</button></div></li>`).join("");
    setText("tm-noemail", unheard.length ? `${unheard.length} submitted, no email yet` : "");
    stableMarkup("review-queue", `<li><p class="rq-note">${escape(offline + limit)}</p></li>` + waiting + groups + aside);
  }

  async function load(force) {
    if ($("home").hidden || document.hidden || (!force && Date.now() - loadedAt < 15000)) return;
    loadedAt = Date.now();
    try {
      ({jobs, claude_watching: claude, open_forms: openForms, open_form_limit: formLimit,
        watcher = null} = await api("/api/review-queue"));
      $("review-queue-error").textContent = "";
      draw();
    } catch (error) { $("review-queue-error").textContent = error.message; }
  }

  list.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-do]");
    if (!button) return;
    if (button.dataset.do === "submitted" && !confirm("Lock this job as submitted by you? It will not be applied to again.")) return;
    try {
      note = (await api("/api/review-mark", {job_id: button.dataset.job, what: button.dataset.do})).message;
      list.dataset.contents = "";
      await load(true);
    } catch (error) { $("review-queue-error").textContent = error.message; }
  });
  async function loadSubmitted() {
    if ($("home").hidden || document.hidden) return;
    try {
      const {applications, total} = await api("/api/submitted-documents");
      $("submitted-count").textContent = total;
      stableMarkup("submitted-list", applications.map((a) =>
        `<li><b>${escape(a.company)}</b><small>${escape(a.title)}</small><span class="rq-docs">` +
        files(a.job_id, a.files) +
        `<a href="${escape(a.posting)}" target="_blank" rel="noopener noreferrer">Posting</a></span>` +
        a.missing.map((m) => `<p class="rq-note">${escape(m)}</p>`).join("") + `</li>`).join("") ||
        '<li class="muted">None yet.</li>');
    } catch (error) { $("review-queue-error").textContent = error.message; }
  }
  $("review-panel").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-file]");
    if (!button) return;
    try {
      const reply = await api(`/api/submitted-documents/${button.dataset.owner}/${encodeURIComponent(button.dataset.file)}`, undefined, true);
      const url = URL.createObjectURL(await reply.blob());
      Object.assign(document.createElement("a"), {href: url, download: button.dataset.file}).click();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (error) { $("review-queue-error").textContent = error.message; }
  });
  setInterval(loadSubmitted, 30000);
  window.addEventListener("hashchange", loadSubmitted);
  loadSubmitted();
  setInterval(load, 15000);
  window.addEventListener("hashchange", () => load(false));
  document.addEventListener("visibilitychange", () => load(false));
  load(false);
})();
