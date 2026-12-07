# AI Job Application Engine V3

A Python and SQLite portfolio project that turns job-posting data into a traceable, evidence-checked application package. The demo runs on fictional data and presents the results in a local browser.

The engineering problem is preserving the chain of evidence from a source posting and an approved experience record to each claim in a generated document. The engine keeps posting revisions, records the evidence behind a match, and checks the draft before recording artifacts. A test case shows an unsupported metric and technology being rejected even when the claim cites a real fixture fact.

This is an independent, AI-assisted engineering project. I defined the workflow, data contracts, validation rules, and test scenarios, and reviewed the outputs.

## Demo

The pipeline view shows fixture replay, deduplication, role fit, and the resulting package.

![Synthetic pipeline report with posting versions, matched skills, and gaps](docs/screenshots/pipeline.png)

The grounding view shows a supported excerpt, a rejected claim, and the generated artifacts' hash prefixes.

![Synthetic grounding report showing pass and hard fail outcomes](docs/screenshots/grounding.png)

## Architecture and data flow

```mermaid
flowchart LR
    F["Synthetic ATS-shaped JSON"] --> N["Normalize and identify postings"]
    N --> DB[("SQLite jobs and observations")]
    E["Approved synthetic evidence"] --> S["Content-addressed evidence"]
    S --> DB
    DB --> Q["Score requirement coverage"]
    DB --> B["Retrieve evidence and build request"]
    Q --> R["Local review"]
    B --> W["Deterministic fixture writer"]
    W --> V["Validate claims and citations"]
    V -->|Pass| D["Generate temporary DOCX"]
    V -->|Hard fail| R
    D --> A["Register artifact hashes"]
    A --> DB
    A --> R
```

1. **Normalize and deduplicate.** Map fictional Ashby, Greenhouse, and Lever payloads into Pydantic records. Canonical URLs and source identifiers group observations under stable job identities. An exact replay reuses its observation. Changed posting text can be retained separately.
2. **Version and qualify.** Content-addressed evidence revisions are scoped to an applicant. Requirement coverage records matches, gaps, and supporting fact IDs. The score measures recognized requirements in the fixture.
3. **Draft and validate.** Build a structured model request locally. The demo writer takes exact excerpts from the selected evidence. Rules check citation ownership, employment scope, metric units, and recognized technologies.
4. **Record and review.** Generate two synthetic Word files in a disposable workspace, hash them, and link the hashes to their run and evidence revision. The package ends at `NEEDS_REVIEW`. The loopback report reads the replay results and exposes two read-only pages.

See the [architecture notes](docs/architecture.md) for the database relationships, validation limits, and differences from the working application.

## Technology stack

| Layer | Technology |
| --- | --- |
| Runtime and contracts | Python 3.11+, Pydantic |
| Storage | SQLite, foreign keys, unique constraints, explicit transactions |
| Document output | python-docx, SHA-256 artifact hashing |
| Review | Python HTTP server on loopback, HTML and CSS |
| Verification | unittest, optional Playwright and Chromium |

## Install and run

From the checkout root on Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m ai_job_engine demo
.\.venv\Scripts\python.exe -m ai_job_engine serve
```

On macOS or Linux:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m ai_job_engine demo
.venv/bin/python -m ai_job_engine serve
```

Open <http://127.0.0.1:8765> for the two review pages. Use `serve --port 8766` if needed. The setup installs dependencies. The replay itself needs only the bundled fixtures. Its SQLite file and generated documents live in a temporary directory and are removed on exit.

## Testing and validation

The replay uses **7 fixture rows**. It normalizes 5 rows into **3 distinct postings and 4 observations**, deduplicates 1 exact replay, skips 1 unlisted row, and rejects 1 malformed row. One fixture draft passes the factual checks and produces two hashed artifacts. A separate draft variant fails the unsupported-claim checks.

Run the tests with the virtual environment's Python:

```sh
python -m unittest discover -s tests -v
```

The suite covers normalized posting identity, observation history, evidence ownership, qualification gaps, draft validation, database rollback, document integrity, and the loopback review routes. The replay test denies socket creation, DNS, and connection attempts. The browser check traverses both pages, checks mobile-width navigation, and captures the screenshots.

```sh
python -m pip install -e ".[browser-test]"
python -m playwright install chromium
python tools/capture_demo.py
```

Use `--channel chrome` to capture with installed Google Chrome. Use the same virtual-environment Python as above.

## Development status and scope

| Status | Scope |
| --- | --- |
| Implemented and exercised here | Fixture adapters, immutable observations, evidence retrieval, rule-based qualification, structured request assembly, claim checks, temporary DOCX generation, SQLite receipts, and read-only review. |
| Implemented in the working V3 application | Live posting intake, model-provider connections, a dashboard and preparation queue, and supervised browser handoff with the applicant responsible for final submission. The public replay exercises their offline data and document components. |
| Experimental in the working project | Provider coverage, local-model writing alternatives, and employer-specific form compatibility. Recorded checks cover selected flows and failures. |
| Planned portfolio work | Add schema-drift examples and recovery fixtures, expand cross-platform installation checks, and evaluate draft quality on a documented synthetic benchmark. |

The public snapshot contains fictional postings, original fixture evidence, and screenshots of the local review. See [third-party notices and source scope](THIRD_PARTY_NOTICES.md) for dependencies and redistribution details.
