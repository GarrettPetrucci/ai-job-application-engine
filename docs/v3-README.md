> This is the V3 front page, kept as published. The current system is described in the [root README](../README.md).

# AI Job Application Engine

AI Job Application Engine V3 ingests **LinkedIn job alerts through Gmail**, resolves and qualifies job postings, and uses **ChatGPT-assisted document generation** to tailor resumes and cover letters from approved evidence. **Playwright** prepares supported forms for **human-controlled submission**. The engine reconciles employer receipts in **SQLite** and exports an **Excel** tracker.

The public demo runs the original V3 dashboard and workflow coordinator with fictional data, a synthetic mailbox, scripted writing responses, and local forms. Live Gmail and ChatGPT connections are part of the private working application.

![V3 Home with synthetic search and preparation counts](screenshots/v3-home.png)

I’m the independent developer. I directed AI-assisted implementation, chose the architecture and data contracts, defined the applicant-control and validation rules, and designed and reviewed the verification runs.

[![Engine architecture from job alert to confirmation and Excel](portfolio-media/architecture.svg)](portfolio-media/architecture.svg)

## Contents

1. [Project overview](#project-overview)
2. [System architecture](#system-architecture)
3. [Job discovery and data acquisition](#job-discovery-and-data-acquisition)
4. [Job qualification and matching](#job-qualification-and-matching)
5. [AI engineering](#ai-engineering)
6. [Resume and cover letter generation](#resume-and-cover-letter-generation)
7. [Browser automation and ATS integration](#browser-automation-and-ats-integration)
8. [Human review and application lifecycle](#human-review-and-application-lifecycle)
9. [Data engineering and persistence](#data-engineering-and-persistence)
10. [Interactive dashboard](#interactive-dashboard)
11. [End-to-end demonstration](#end-to-end-demonstration)
12. [Engineering decisions](#engineering-decisions)
13. [Testing and reliability](#testing-and-reliability)
14. [Installation and usage](#installation-and-usage)
15. [Current status and limitations](#current-status-and-limitations)
16. [Privacy and publication scope](#privacy-and-publication-scope)

## Project overview

The engine was developed around a workflow problem. Job boards can describe the same opening differently, job descriptions often omit eligibility details, and application forms vary by employer. The demonstrable engineering work is to turn that uncertain input into a traceable record, ground each proposed claim in approved evidence, preserve the exact artifacts a human reviews, and distinguish preparation from a confirmed application.

| Stage | Implemented scope and evidence |
| --- | --- |
| Early evidence workflow | The retained Phase 1 source baseline established applicant-owned evidence, a job record, structured drafts, validation and review. V2 documented a read-only import path for an earlier evidence bank. |
| V2 | Added discovery adapters and qualification, durable application packages and the Excel tracker, then supervised browser preparation and an Answer Bank. November handoff records document provider-specific experiments and controlled submission checks. Those paths belonged to individual checkpoints. |
| V3 | Added the local Chrome dashboard, LinkedIn Gmail alert intake as the normal search lane, documents-first preparation, multiple retained forms, applicant-controlled handoff, and receipt-based reconciliation. The December operational notes distinguish the running prior process from the updated source and later fixture verification. |
| Portfolio | The original quick replay remains available for a small ingestion-to-validation walkthrough. The V3 demo runs the full stateful workflow against disposable synthetic services. |

## System architecture

The loopback HTTP server serves V3’s HTML, CSS and JavaScript and takes same-origin, token-authorized actions. The dashboard projects stored state through query and detail endpoints. A coordinator owns queues, schedules work, publishes progress, and responds to pause, stop, and tab detachment.

| Worker or boundary | Responsibility | Durable evidence |
| --- | --- | --- |
| Search and control executor | Fetch bounded source slices, normalize, resolve, qualify, and checkpoint a discovery batch | Batch and lease, source results, posting observation, qualification |
| Document worker pool | Process independent applications, run structured writing and factual validation, and produce DOCX artifacts | Run IDs, pinned evidence and posting, validation outcome and SHA-256 |
| Dedicated Playwright executor | Own browser objects, prepare one form operation at a time, and retain eligible form windows for review | Pinned session, document version, verified fields, attachment checks and blockers |
| Receipt worker | Read bounded confirmation candidates, detect ambiguity, reconcile one qualifying receipt and refresh Excel | Confirmation scope, deduplicated receipt reference, history and export status |
| Local server and presence monitor | Authorize tabs, serve projections and static assets, and govern detach and shutdown | Workspace ownership, persisted queue and lifecycle events |

The operational code has a configurable pool of one to five document workers. The portfolio defaults to three. Its external service adapters are an in-memory mailbox, synthetic ATS transport, deterministic analysis, a scripted writer, and allowlisted Chrome pages served on a second loopback port. Native Word layout and live provider transport are private operational capabilities. [Coordinator](../src/aje_v3/dashboard_workflow.py) · [Worker pool](../src/aje_v3/preparation_workers.py) · [Detailed architecture](v3-architecture.md)

## Job discovery and data acquisition

**Current V3.** Normal Start Searching reads enabled LinkedIn alert messages through a configured, read-only Gmail connection in the working application. Intake verifies message source and freshness, parses MIME and HTML, extracts multiple listings, and records a processed-message checkpoint after the source slice is saved. A listing can retain a snippet with provenance even when the original posting cannot be verified.

**Other implemented lanes.** The broader V2-era search machinery remains in the working source. Its ten public adapter families are Ashby, Greenhouse, Lever, SmartRecruiters, Himalayas, Remotive, Remote OK, Jobicy, Adzuna, and NYC Open Data. Adzuna requires configured credentials. The inbox framework also recognizes configured alert formats for Indeed, Glassdoor, and ZipRecruiter, with different evidence and coverage than LinkedIn. An applicant can supply an exact link or details through the private Add Job route. Workday is a targeted employer-tenant lookup for existing leads. Employer career links and structured posting metadata can help prove identity.

Normalization keeps the source identifier, canonical posting URL, description quality, timestamps, employer identity, and the separately checked application destination. The coordinator tracks bounded source work, cache reuse, deferred candidates, and retry windows. Ordinary batches are capped at 250 normalized opportunities in current source. Broader collection also applies a 25-per-employer limit. The live registry, account state, and provider credentials stay outside the portfolio.

**Worked fixture.** Two alerts point to synthetic LinkedIn listing `7532000` for Alder Metric Works. The parser canonicalizes the listing link and retains a single lead. The resolver checks the fictional employer’s ATS board, exact role and location, then reads requisition `640101`. The saved posting can carry the original discovery URL and official posting identity together. If a verified board record arrives independently, shared canonical URL or requisition evidence can join it to the same opportunity. Competing official matches such as the Mica Transit Systems fixture stay unresolved. Birch Ledger Works demonstrates a provider cooldown. [Alert parser](../src/aje_v3/job_alerts.py) · [Coordinator](../src/aje_v3/discovery_pipeline.py) · [Posting resolver](../src/aje_v3/posting_resolution.py)

## Job qualification and matching

Python separates eligibility from fit. It extracts requirement phrases from the saved description, ranks evidence-backed technical terms and alternatives, and distinguishes explicit gaps from missing proof. Career direction, location, remote residence eligibility, employment type, legal requirements, seniority, and applicant preferences affect gating or rank according to the specific rule. A preferred salary influences prioritization when supported compensation data is available. Uncertain values stay visible for review.

The UI maps scores to Strong at 80–100%, Target at 50–79%, Reach at 25–49%, and Super Reach at 0–24%. The score summarizes coverage of recognized requirements. Missing descriptions and unresolved employer routes have separate labels and controls. Saved reassessments can pin current profile, policy, answer and evidence revisions while leaving the original batch assessment intact.

| Fictional example | Result | Reason |
| --- | --- | --- |
| Alder Metric Works, Data Engineer | Strong and eligible for preparation | The full posting’s Python, SQL and data-validation requirements match approved evidence for the fictional transit lab. |
| Mica Transit Systems, Data Engineer | Requires verification | Two employer requisitions share the same title and the lead supplies insufficient identity information. The resolver avoids selecting an arbitrary form. |
| Opal Measure Lab, Senior Physics Researcher | Not pursued by the engine | The title falls outside the fixture applicant’s engineering target. No browser preparation is scheduled. |

The public fixture analyzer is deterministic. AI writing can use the resulting job context and cite evidence, but Python controls scoring, eligibility, and routing. The applicant can review deferred work and make permitted pursuit decisions. [Qualification engine](../src/aje_v3/qualification.py) · [Policy](../src/aje_v3/qualification_policy.py) · [Saved assessment overlays](../src/aje_v3/saved_qualification.py)

## AI engineering

The evidence bank is an applicant-approved Markdown import. Python checks the owner, hashes the input, creates a versioned snapshot, and parses stable facts with employer, project and status. Retrieval ranks eligible excerpts against the job’s requirements. A writing brief assembles employer needs, suggested contributions, and evidence options. Draft contracts require cited claims and scope experience sections to authorized employers or projects. Python assembles contact details in the output document.

| Boundary | Responsibility |
| --- | --- |
| Analysis and request construction | Deterministic requirements extraction or a configured analysis adapter, selected evidence, prompt and schema versions, approved writing context, and the saved job description |
| Writing adapter | Propose a job-specific summary, experience bullets and letter using the supplied facts. The working source includes hosted and local provider paths. The public workflow uses a scripted response adapter. |
| Factual validation | Python checks relevant facts, ownership, employer attribution, metrics and units, skill support, dates, and professional versus personal scope. Advisory writing and layout items remain distinct from hard factual failures. |
| Correction and acceptance | Eligible failures permit one correction based on pinned evidence followed by full revalidation. Unsupported content can block output. A failed upgrade can restore the pointer to a previous validated package. |

**Worked example.** The fictional transit lab evidence says the applicant built Python and SQL pipelines, validated incoming records, and published reporting tables. The job requires Python, SQL and data validation. Retrieval selects the relevant lab fact, and the draft cites its ID when describing that work. The Juniper Signal Lab scenario replaces a proposed summary with a claim about managing 900 Kubernetes clusters. The fact ID exists, but its text does not support the technology or metric. Validation rejects the claim, the scripted correction restores the grounded response, and the engine rechecks the package before any form work.

<details>
<summary>Representative safe prompt and response contract</summary>

An abbreviated prompt says to use only selected evidence, attach citations to each claim, preserve employer and ownership scope, and omit metrics or technologies that the evidence cannot establish. Job context and approved evidence are separate request fields. The live prompt also carries task and writing instructions.

```json
{
  "job": {"title": "Data Engineer", "requirements": ["Python", "SQL", "data validation"]},
  "approved_evidence": [
    {"id": "fact_example", "employer": "Example Transit Lab",
     "excerpt": "Built Python and SQL data pipelines to validate incoming transportation records."}
  ],
  "illustrative_claim": {
    "text": "Built Python and SQL data pipelines to validate incoming transportation records.",
    "fact_ids": ["fact_example"]
  }
}
```

The illustrative ID is shortened. The runnable adapter uses real synthetic fact IDs and the original typed contracts. Validation checks the text independently of the citation. No model inference runs in the public demo.

</details>

[Evidence and selection](../src/aje_v3/evidence.py) · [Typed provider boundary](../src/aje_v3/providers.py) · [Validation](../src/aje_v3/validation.py) · [Preparation and correction](../src/aje_v3/workflow.py)

## Resume and cover letter generation

The document workflow pins an evidence revision, job observation, draft and validation report to a run. The resume selects supported experience and skills. The letter uses the employer and role context and stays within the same evidence rules. Full-posting tailoring uses the verified description. Role-targeted tailoring uses a reliable lead when detail retrieval is incomplete. A later verified posting can create a new document version through Improve Tailoring.

Python generates two DOCX files and records their hashes under the run. The working application also has an applicant-bound resume template path with a verified template hash and an optional native Word pagination check. Readable employer and role folders project canonical files for applicant access, while an application receipt stays pinned to the actual submitted version. In the public demo, Python reopens the DOCX files and verifies the recorded digests. Native Word acceptance belongs to the separately documented operational process.

The illustrated documents were produced by the same V3 engine with an independently authored structured fixture reply. Advisory wording and layout checks remain in the run report. The images render the generated DOCX text as review previews.

| Generated fictional resume | Generated fictional cover letter |
| --- | --- |
| [Open the resume preview](portfolio-media/synthetic-resume.png) | [Open the cover letter preview](portfolio-media/synthetic-cover-letter.png) |

[Document generation and workbook writer](../src/aje_v3/documents.py) · [Readable application folders](../src/aje_v3/application_folders.py)

## Browser automation and ATS integration

One worker owns Playwright and launches a fresh managed Chrome context. Preparation binds the page to a verified employer and document run, inspects rendered controls, identifies required inputs, maps safe fields, and verifies readback. It attempts the resume and requested cover letter using the pinned files. A native file selection, browser SHA-256 match and a provider’s remote upload acceptance are separate evidence states.

The working source includes distinct Greenhouse and Lever form paths, an Ashby attachment path, and a generic adaptive form. Provider-specific operations and private compatibility material stay outside the public code. Sign-in, CAPTCHA, verification codes, policy restrictions, missing facts, legal or sensitive questions, and unsupported workflows require applicant involvement. Optional OCR is experimental in the working source. The portfolio uses original generic DOM inspection and file verification on fictional forms.

| Fixture | Automated result | Applicant boundary |
| --- | --- | --- |
| Alder Metric Works | Contact fields and resume verified in Chrome | Review the exact retained page and choose the local completion action. |
| Juniper Signal Lab | Contact fields, resume and cover letter verified | A required narrative needs a fictional answer supplied by the human. |
| Copper Current Studio | No accessible form selected | Validated documents stay available for review. |

[Adaptive form logic](../src/aje_v3/adaptive_form.py) · [Field and attachment handling](../src/aje_v3/form_completion.py) · [Loopback browser fixture](../src/aje_v3/fixture_browser.py)

## Human review and application lifecycle

**Discovery → qualification → document preparation → form preparation → Ready for Review → applicant action → reconciliation and tracking.**

Ready for Review is a preparation milestone. Fully Filled and Partially Filled describe independently checked progress on the retained form. Documents Ready means the package remains accessible even when a browser form is unavailable or unsuitable. The working dashboard exposes on-disk application folders. The portfolio exposes document previews and generates versioned files in the disposable workspace.

Continue Prepared Application returns the applicant to the same managed Chrome form. The workflow pins the application, document version and form identity for the handoff. Its durable attempt record prevents duplicate submission even if browser or receipt evidence is uncertain. A receipt classifier distinguishes an acknowledgment from unrelated mail and checks sender evidence, recipient, timing, role or requisition. Strong matches reconcile once. Credible ambiguity is held for human review. The visible Applied state comes from confirmed receipt evidence. In the public fixture, the human’s local button emits a simulation event, and a separate in-memory mailbox delivers the synthetic acknowledgment. [Handoff](../src/aje_v3/handoff.py) · [Receipt decisions](../src/aje_v3/email_confirmation.py)

## Data engineering and persistence

[![Core SQLite entities and derived Excel tracking](portfolio-media/data-model.svg)](portfolio-media/data-model.svg)

SQLite is the system of record. Foreign keys, WAL, transactional transitions, and unique identities enforce ownership and preserve history. Schema version 9 supports migration from older supported schemas with a consistent rollback backup. The current V3 fixture starts at 28 application tables and adds the processed-alert table on first use. Workbook state is rebuilt from committed records and can be refreshed after a write problem.

| Record | Example or integrity purpose |
| --- | --- |
| Lead and official observation | Synthetic listing `7532000` and official requisition `640101` retain provenance under one verified opportunity. |
| Application and document run | The applicant plus job scopes an application. A given run pins the job snapshot, evidence revision, validation outcome, and exact artifacts. |
| Browser session and attempt | The session points to the accepted run. A single attempt is reserved for a simulated local completion. |
| Confirmed receipt and tracker | The stored receipt reference is deduplicated. Excel’s Applications sheet derives its confirmed row and document association from SQLite. |

[Database and migrations](../src/aje_v3/database.py) · [Application queue](../src/aje_v3/application_queue.py) · [Receipt transaction and export call](../src/aje_v3/email_confirmation.py)

## Interactive dashboard

Home shows progress, preparation stages and readiness totals. Search Results shows qualification and source provenance with expandable job detail. Applications shows filters, document previews, the checklists and the retained form action. Needs Attention exposes unresolved outcomes such as ambiguous receipts. History shows saved activity and confirmed applications. Settings exposes fixture-safe search, preparation, and mail-check controls. Public account connection controls and live posting actions are disabled or hidden. The original UI layout and frontend are preserved.

[Search Results](screenshots/v3-search-results.png) · [Ready for Review](screenshots/v3-ready-for-review.png) · [Needs Attention](screenshots/v3-needs-attention.png) · [History](screenshots/v3-history-applied.png) · [Settings](screenshots/v3-settings.png) · [Mobile Home](portfolio-media/mobile-home.png) · [Mobile review](portfolio-media/mobile-review.png)

## End-to-end demonstration

1. Choose **Start Searching**. The synthetic run reads three messages, preserves seven distinct leads, and exercises a malformed listing, a duplicate, ambiguity, missing details, a provider cooldown, and an unrelated role.
2. Inspect **Search Results**. Choose Alder, Mica or Opal to compare the qualification and resolution decisions.
3. Inspect **Applications**. Compare full-posting and role-targeted documents, open a resume preview, and review the filled fields and outstanding questions. Juniper also exercises bounded correction and a pinned cover-letter attachment.
4. Continue the **Alder Metric Works** application and choose **Complete synthetic application** on the retained local form. The demo observes the local event and classifies the synthetic acknowledgment. Applied appears after reconciliation. A disposable Excel projection is updated.
5. Use **Additional fixture scenarios** to load Sable Ridge Research’s revised posting for a full-posting upgrade, or add an ambiguous Juniper receipt for manual review.
6. Close the prepared windows and stop the dashboard. Ctrl+C also exits the disposable demonstration.

The quick replay is separate. It demonstrates normalized observation history, a rejected unsupported claim and two hashed document artifacts with a small read-only report. [Local Chrome handoff](screenshots/v3-local-human-handoff.png) · [Quick replay screens](screenshots/pipeline.png)

## Engineering decisions

| Problem and observed failure | Alternatives and implemented decision | Verification and limit |
| --- | --- | --- |
| Similar openings across source feeds can create duplicate preparation or false merges. | A title-only key is easy to compute and loses requisition identity. Store immutable observations and merge only with stronger official-link or requisition evidence. Hold conflicting identities. | The replay retains a changed observation and drops a duplicate. Multi-posting ambiguity remains visible and unresolved. |
| A well-formed draft can attach a valid citation to an unsupported metric or technology. | Prompt-only enforcement leaves the artifact dependent on the writer. Apply deterministic checks after the adapter, allow bounded correction, and preserve a previous good package on failed upgrade. | Juniper fails factual validation on the first proposal. Separate upgrade checks preserve the previous document hashes. Rule coverage is bounded to recognized evidence and attributes. |
| An incomplete form can already contain useful verified work. Restarting could duplicate an upload or lose state. | Reopening a form discards browser state. Keep the exact page, isolate the browser worker, pin artifacts, and surface a checklist. Release only in a supported context. | Local Chrome verifies both file shapes and same-session handoff. The historical private partial-form and attachment checks cover selected flows. Provider-specific compatibility remains bounded. |
| Closing a page or missing a receipt makes submission certainty unclear. | A retry on an uncertain result risks submitting twice. Retain the attempt, classify acknowledgment evidence, show credible ambiguity, and reconcile once before exporting. | Synthetic exact and parent-organization receipt matches, ambiguous holds, repeat suppression, and Excel checks pass. Historical mail acceptance involved selected records only. |
| Large saved-ledger reads delayed initial navigation and result selection. | Recomputing all projections on repeated requests consumed work. Reuse saved qualification projections, index history, paginate, and avoid long control-lock work during reads. | November 23 isolated Chrome medians were 10,151 to 371 ms for Search Results, 6,999 to 13.7 ms for application selection, and 10,584 to 21 ms for saved job selection. This was a copied Windows DEV workload with the coordinator disabled. Source, schema and saved qualification projections differed across the checkpoints. |

## Testing and reliability

The portfolio suite has **24 passing tests** in the verified Windows and Chrome environment. It covers normalized identities, evidence ownership, factual correction, migration backup and rollback, paused discovery, concurrent preparation, interrupted queues, browser route blocking, retained sessions, handoff, ambiguous and exact receipts, duplicate suppression, and SQLite-to-Excel integrity. The quick replay accounts for 16 cases. The V3 lifecycle and migration module accounts for seven, and the Chrome workflow adds one.

The private audit separately collected **1,013** tests across 79 modules and ran a focused set of **96** with all passing. A separate private migration check exhibited a stale version-8 expectation beside a passing rollback check. The public version-9 check verifies actual migration semantics. The November 23 working-project run recorded **37 validated packages from 38 opportunities** and **74 one-page DOCX files verified in native Word**. These are dated working-project results. They do not describe the public fixture’s volume.

## Installation and usage

Use **Python 3.11 or later** and **installed Google Chrome** for the V3 workflow. The verified environment was Windows. Install dependencies online or from a local wheelhouse. The fixture runs offline after installation.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install ".[v3]"
.\.venv\Scripts\python.exe -m aje_v3
```

Use `--no-open` to print the one-use dashboard launch URL without opening a browser. The quick replay only needs the base package and can be run with the virtual environment’s Python.

```powershell
.\.venv\Scripts\python.exe -m ai_job_engine demo
.\.venv\Scripts\python.exe -m ai_job_engine serve
$env:AJE_CHROME_TESTS = "1"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The quick report defaults to loopback port 8765. The V3 dashboard chooses a free loopback port. Its temporary workspace and browser contexts are cleaned up on normal exit.

## Current status and limitations

| Status | Scope |
| --- | --- |
| Runnable portfolio | Original V3 workflow, local forms and browser verification, scripted drafting, factual correction, receipt reconciliation and tracker. |
| Verified historical working-project operation | Selected live discovery, partial employer form preparation, a verified attachment, authenticated receipt matching, and native Word layout checks. |
| Limited or experimental | Broader ATS compatibility, optional OCR, the alternative local-model writing path, and provider-specific assumptions. |
| Inactive or intentionally omitted from the portfolio | Live mail and model accounts, captured vendor contracts and code, private browser profiles, verification-code flows, and supervised earlier write paths. |
| Environment limits | Expanded testing used Windows with installed Chrome. Portable fixture documents exercise content and hashing. The synthetic examples include readable visual previews. Native Word pagination for this handoff is unverified. |

## Privacy and publication scope

The V3 CLI uses a disposable applicant workspace and pins its allowed Python and managed-Chrome connections to loopback. Fixture HTTP POST requests are rejected. The synthetic mailbox, posting responses, applicant data and forms are authored examples. Operational credentials, browser state, private records, resumes, and employer-specific write logic are excluded. Source remains visible under the repository’s existing licensing posture. [Release scope and historical evidence](v3-release.md) · [Third-party notices](../THIRD_PARTY_NOTICES.md) · [Exact publication manifest](PUBLIC_FILE_MANIFEST.md)
