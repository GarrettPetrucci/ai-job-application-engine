# V4 architecture

## Parts

```mermaid
flowchart LR
  S[Job alerts and public job feeds] --> D[Discovery and normalization]
  D --> Q[Qualification<br/>hard-requirement cap]
  Q --> DB[(SQLite<br/>system of record)]
  DB <--> UI[Local dashboard<br/>127.0.0.1]
  DB <--> CLI[review-* and pipeline-* commands]
  CLI <--> L[Lead agent session]
  L --> R[job-researcher]
  L --> C[career-specialist]
  L --> W[application-worker x2]
  L --> V[quality-reviewer]
  W --> F[Employer form in a browser]
  UI <--> U((Applicant))
```

Python owns state. The agents never write the database directly: every claim, step, verdict and receipt goes through a
command that validates it.

| Concern | Module |
|---|---|
| Schema, migrations, identity aliases | `database.py` |
| Discovery and posting resolution | `discovery.py`, `job_search.py`, `job_alerts.py`, `posting_resolution.py` |
| Eligibility and fit | `qualification.py`, `qualification_policy.py`, `career_relevance.py` |
| Append-only step record and duplicate check | `pipeline.py`, `application_queue.py` |
| Review inbox, claims, dispatch, supervision | `review_answers.py` |
| Receipts | `receipts.py`, `email_confirmation.py`, `receipt_platform.py`, `employer_confirmation.py` |
| Evidence and writing checks | `evidence.py`, `validation.py`, `local_quality.py` |
| Dashboard server and pages | `dashboard_server.py`, `dashboard_workflow.py`, `dashboard_static/`, `terminal.py` |

## Queue and resume

```mermaid
stateDiagram-v2
  [*] --> Questions: review-add with questions
  [*] --> Ready: review-add queued
  Questions --> Ready: applicant saves every answer
  Ready --> Working: review-dispatch claims it
  Working --> Ready: claim lapses (30 min without review-renew)
  Working --> Failed: third lapsed claim
  Working --> Questions: a new question appears
  Working --> Manual: form filled, only the applicant's step left
  Manual --> Done: confirmation recorded
  Questions --> Skipped: Skip application
```

- At most two jobs are claimed at once and five forms are kept open.
- Interrupted forms resume first, then answered jobs, then newly queued postings.
- Every claim has a fresh worker name, so a stale worker cannot release its successor's claim.
- `review-wait` blocks until there is work, rides out a locked database and refuses to run twice.
- The dashboard states whether the queue is active, watching, waiting for the agent session, or failed.

## Duplicate protection

- One posting has one job record. Canonical URLs, requisition IDs and stored aliases join copies; similar titles are
  never merged automatically.
- Submission evidence blocks another attempt, including for linked copies. An uncertain outcome also blocks.
- The duplicate check runs again immediately before a Submit click.
- Only a receipt (confirmation page, email seen, or a matched employer email) makes a job **Applied**.

## Recovery

| Failure | Behavior |
|---|---|
| A worker stops responding | Claim lapses and the job is handed out again; after three times it is marked failed |
| The agent session closes | Saved answers stay queued; Home says nothing is watching |
| The dashboard page is out of date | A warning is shown on the page |
| No success page or confirmation email | Recorded as unconfirmed, never resubmitted |
| Flight history file unreadable | No flight departs and the file is not overwritten |
