# AI Job Application Engine

A local Windows system that finds roles across data engineering, analytics engineering, data analytics, and applied AI/ML, rates them against verified experience, coordinates AI agents
that tailor documents and fill employer forms, and keeps a duplicate-safe record of what was actually submitted.

![V4 home page with entirely fictional data](v4/docs/screenshots/home.png)

*Every name, employer, posting and answer in the screenshots and demo is fictional.*

## Engineering at a glance

- **Data pipeline:** ingest and normalize vacancy records, score fit against verified experience and hard requirements, and maintain an auditable SQLite queue.
- **Applied AI:** coordinate specialist research, writing, browser and review roles around a deterministic workflow; require evidence for claims and explicit approval for user-owned decisions.
- **Reliability:** duplicate prevention, receipt-based confirmation, recoverable worker claims, safe failure handling and automated regression checks.
- **Portfolio boundary:** the public demo and interface use fictional records; live account integrations, personal data and real submission automation remain private.

## What it does

Parts marked *private* run in the working system and are **not** in this repository.

- **Finds and rates jobs.** The rating and public-feed code is here; reading job-alert email is *private*.
  An unmet hard requirement caps the rating.
- **Shows the whole pipeline** as an airport: one traveler per job, one flight per fifteen confirmed applications.
- **Coordinates agents**: a lead session, a researcher, a writer, up to two form fillers and an independent reviewer.
  The role definitions and queue are here; running the agents and filling real employer forms is *private*.
- **Asks only what it must**: one question at a time, with an editable draft that counts only after approval.
- **Checks claims** against a career record before writing or review.
- **Refuses to apply twice**, and calls a job Applied only when there is a receipt.
- **Recovers**: expired worker claims are reassigned, repeated failures stop, and the queue says when nothing is watching.

## Architecture

```mermaid
flowchart LR
  S[Job alerts and public feeds] --> P[Python engine<br/>discovery, rating, history]
  P <--> DB[(SQLite)]
  DB <--> UI[Local dashboard]
  DB <--> CMD[Validated commands]
  CMD <--> L[Lead agent]
  L --> A[Researcher / writer /<br/>form fillers / reviewer]
  A --> F[Employer form]
  UI <--> U((Applicant))
```

Details: [architecture, queue states and recovery](v4/docs/architecture.md) ·
[agent roles, review and submission rules](v4/docs/orchestration.md) · [agent definitions](v4/agents)

## Try the demo

Windows, Python 3.11 or later and Google Chrome.

```powershell
cd v4
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock -r requirements-browser.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe demo.py
```

`demo.py` builds a throwaway workspace, prints three checks and serves the dashboard on `127.0.0.1:8790`
(`--port` to change, `--checks` for the text output only). Ctrl+C stops it and deletes the data.

```text
Duplicate protection
  same posting under a tracking link: new record created = False
  duplicate = True: A prior submission exists. Reconciliation only; never retry.

Evidence checks on a deliberately bad draft (deterministic, no model)
  number-not-in-bank: 4000
  paid-limit: At Northwind Freight I ran Spark pipelines in production and saved 4000 hours.
  unconfirmed-feeling: I am thrilled
  unconfirmed-feeling: passionate

Recovery: a worker takes a queued job and then stops responding
  handed to worker-1: Foxglove Transit
  claim lapsed, so the job was handed out again: Foxglove Transit
```

The demo starts no agent and submits nothing, and its Python process refuses network connections that leave your computer.

<img src="v4/docs/screenshots/home-mobile.png" alt="Home at phone width" width="260">

## Dashboard walkthrough

After `demo.py` opens the dashboard:

1. **Home** shows every job as a traveler moving from posting check to confirmation, with counts above and the table below.
2. **Needs your answer**, on the right, asks one question at a time. Try the approval steps below.
3. **Your step on the employer form** lists filled forms where only consent and Submit remain. The demo has no real form.
4. **Applications** lists every record and its status; **Search Results** holds discovery results, empty in this demo.

## Human approval for open-ended questions

An agent may draft a written answer, but the draft is not an answer until the applicant acts on it.

| 1. Draft, not approved | 2. Edit it | 3. Saved, next question |
|---|---|---|
| ![Draft marked as not approved](v4/docs/screenshots/approval-1-draft.png) | ![The edited answer](v4/docs/screenshots/approval-2-edit.png) | ![The next question](v4/docs/screenshots/approval-3-saved.png) |

- **Approve & continue** accepts the draft as written; **Edit**, then **Save & continue**, stores your wording.
- **Approve as my standard answer** also reuses it for the same question on other jobs. It is off unless you tick it.
- A job is queued to resume only when all its questions are answered.
- Consent, certification and Submit cannot be answered here; they stay on the employer's form.
- **Skip for now** and **Skip application** leave a question, or drop the whole job.

## Test results

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

Run from `v4` on Windows 11 with Python 3.11 in a new virtual environment: **351 tests, 341 pass, 10 expected
failures**. The 10 expected failures also fail in the private working project and are
[listed by name](docs/v4-release.md#expected-failures). The earlier V3
suite: 24 of 24 pass with `AJE_CHROME_TESTS=1` (without it, one browser test is skipped). Method and scope: [release notes](docs/v4-release.md).

## My role

I am the independent developer. I built this with AI-assisted coding: Claude Code, and earlier ChatGPT/Codex, wrote
implementation under my direction. What I designed and directed:

- The problem and priorities: fewer, better applications over raw volume.
- The split between a deterministic Python record and agent judgment, including moving form filling from custom
  browser automation to supervised agents.
- The rules: who may submit, what always stops for me, how claims must be evidenced, and duplicate protection.
- The agent roles, the independent review gate and the handoff and recovery process.
- The dashboard's direction, including the review inbox and the airport view.
- The verification approach, including reviews of the runs against real use.

## Limitations

- The public copy cannot run a real application, and the demo fills no employer form: account connectors, employer-specific code and the retired browser
  autofill stay private. See [publication scope](docs/v4-release.md#publication-scope).
- Agent orchestration needs Claude Code with its in-app browser and private instructions; the demo only simulates the
  queue.
- A role reposted under a different address on some applicant systems may not be flagged as a duplicate.
- Ratings summarize recognized requirements; they do not predict hiring.
- The writing checks recognize paid work only for the demo's fictional employer names and a fixed tool list, so
  another career record needs `local_quality.py` edited first.
- Local `packet` and `semantic` checks need Ollama with suitable models; `lint` does not.
- Windows is the only verified platform.

## Earlier versions

The V3 offline demo (`src/aje_v3`) and the first quick replay (`src/ai_job_engine` at the root) remain runnable with
their original commands: [V3 README](docs/v3-README.md).

## Licensing and privacy

The source is visible without an open-source license declaration. No applicant data, database, document, email,
credential or private history is included. [Third-party notices](THIRD_PARTY_NOTICES.md).
