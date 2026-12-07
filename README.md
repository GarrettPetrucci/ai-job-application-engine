# AI Job Application Engine V3

AI Job Application Engine V3 is a Python platform that ingests LinkedIn job alerts through Gmail, resolves employer postings, generates evidence-grounded application documents, prepares supported browser forms, and reconciles employer confirmations into SQLite and Excel. Final submission remains under human control.

This source-visible portfolio edition runs the original V3 dashboard and workflow coordinator against fictional applicant data and synthetic services. It includes the original public quick replay for a shorter walkthrough of posting normalization, factual validation, and artifact hashing.

I am the independent developer. I direct AI-assisted implementation, define the architecture and data contracts, make technical decisions, design the verification scenarios, and review implementation and test results. This is an ongoing project.

## Run V3 and the quick replay

The V3 demonstration requires **Python 3.11 or newer** and **Google Chrome**. The expanded Chrome workflow was verified on Windows. Install the dependencies while online or from a local wheelhouse. The demonstrations run offline once installed. Microsoft Word, Microsoft Excel, Gmail, and model accounts are unnecessary.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install ".[v3]"
.\.venv\Scripts\python.exe -m aje_v3
```

The launcher opens a dashboard on a dynamically selected loopback port. The console also prints the short-lived, one-use launch link. Use `--no-open` to launch without opening a tab automatically. The ledger, mock mailbox, and generated documents belong to a disposable session. Stop the dashboard after closing its prepared Chrome forms, or press Ctrl+C in the console to end the fixture session.

1. On **Home**, select **Start Searching**. Three fictional alert messages contain seven distinct leads after deduplication, including an ambiguous posting, an incomplete listing, a provider cooldown and an unrelated role.
2. Inspect **Search Results** for the saved source, match category, evidence, and resolution diagnostics. **Applications** shows the fully filled Alder Metric Works form, the partially filled Juniper Signal Lab form, and applications with documents ready and no form filled.
3. Select **Alder Metric Works** and **Continue Prepared Application**. In the same managed Chrome page, review the approved values and locally selected resume. Select **Complete synthetic application** yourself. The action emits a local event, which produces a synthetic acknowledgment for receipt matching.
4. Inspect **Applied** in Applications or **History**. The reconciler records the receipt and refreshes the Excel projection. **Settings** shows receipt diagnostics and includes **Check Now**.
5. Under **Additional fixture scenarios** on Home, load Sable Ridge Research’s revised posting to make a full-posting document upgrade available. Add the ambiguous Juniper receipt to see a confirmation hold. For the normal Juniper path, complete the required custom answer yourself with fictional text before clicking the local completion button.

The quick replay requires the base install only. It normalizes seven input rows, stores three unique postings and four observations, and demonstrates factual rejection and checked artifact hashes.

```powershell
.\.venv\Scripts\python.exe -m ai_job_engine demo
.\.venv\Scripts\python.exe -m ai_job_engine serve
```

The quick replay serves two read-only report pages at `http://127.0.0.1:8765`. Its separate data and report implementation remain available under `src/ai_job_engine`. The expanded dashboard and coordinator live under `src/aje_v3`.

## V3 dashboard

[![V3 Home with synthetic search and preparation counts](docs/screenshots/v3-home.png)](docs/screenshots/v3-home.png)

| Screen | What it shows |
| --- | --- |
| [Search Results](docs/screenshots/v3-search-results.png) | Saved synthetic observations, fit categories, posting resolution and deferred work |
| [Ready for Review](docs/screenshots/v3-ready-for-review.png) | Verified resume and cover letter, approved fields, and a required unanswered question |
| [Local Chrome handoff](docs/screenshots/v3-local-human-handoff.png) | Same-session review and the applicant-controlled fixture completion button |
| [Needs Attention](docs/screenshots/v3-needs-attention.png) | A receipt requiring human review |
| [History](docs/screenshots/v3-history-applied.png) | Confirmed synthetic application and audit information |
| [Settings](docs/screenshots/v3-settings.png) | Fictional profile, preparation controls, and synthetic mailbox status |

## Engineering workflow

```mermaid
flowchart LR
  A["Fixture alert messages"] --> B["Parse, normalize, deduplicate"]
  C["Mock career sites and ATS responses"] --> D["Resolve exact employer posting"]
  B --> D --> E["Qualify and queue"]
  F["Approved evidence revision"] --> E
  F --> G["Retrieve and construct structured writing request"]
  E --> G --> H["Scripted writer"]
  H --> I["Validate claims and ownership"]
  I -->|One correction| H
  I --> J["Version and hash DOCX"]
  J --> K["Prepare allowlisted Chrome form"]
  K --> L["Human reviews and completes local form"]
  L --> M["Synthetic acknowledgment"]
  M --> N["Reconcile and export"]
  B & E & J & K & N --> O[("SQLite ledger")]
  N --> P["Excel projection"]
  O --> Q["V3 dashboard"]
```

Python and Pydantic define the data contracts. SQLite holds the ledger and enforces ownership and state constraints. python-docx creates the two document kinds, openpyxl writes the workbook, and Playwright drives Chrome on the dedicated browser worker. The dashboard uses the Python standard-library HTTP server and its original HTML, CSS, and JavaScript frontend.

The discovery worker saves source observations and qualification evidence. A pool runs up to three document tasks concurrently in the default demo. A separate single browser worker owns the retained form sessions and serializes Playwright actions. Each accepted package retains the observed posting, evidence revision, validation report and artifact hashes. Human completion creates at most one attempt. Receipt matching checks the saved role or requisition, sender evidence, timestamps, and duplicate references.

See [system architecture and database relationships](docs/v3-architecture.md), [release verification and scope](docs/v3-release.md), and [third-party notices](THIRD_PARTY_NOTICES.md).

## Test the portfolio

```powershell
# Base replay, with the base package installed
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_portfolio.py -v

# Full portfolio suite, with the V3 extra and Chrome installed
$env:AJE_CHROME_TESTS = "1"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# Reproduce expanded dashboard captures
.\.venv\Scripts\python.exe tests/test_v3_offline.py --screenshots docs/screenshots
```

The tests cover deduplication, versioned evidence, interrupted discovery, SQLite migration and rollback, the retained Chrome session, local file digest readback, rejection and correction of an unsupported claim, preservation of the previous package, receipt holds, and SQLite-to-Excel reconciliation. They check Python and Chrome network denials separately.

## Development status

| Status | Scope |
| --- | --- |
| Implemented and exercised in the portfolio | Synthetic intake, exact and ambiguous matches, incomplete posting handling, qualification, concurrent preparation, grounded and corrected documents, Chrome form review, human completion, email reconciliation and Excel projection |
| Implemented in the private V3 application | Operational account connectors and employer-specific application workflows. Historical checks covered partial live field preparation, resume attachment verification, and Gmail receipt reconciliation. See the [private versus public comparison](docs/v3-release.md). |
| Experimental | Broader provider compatibility and alternative model paths in the private project |
| Planned | Broader operating-system verification and expanded independent fixtures for recovery, model-output quality and changing form layouts |

The scripted writer exercises structured drafting and validation. It makes no model inference. Chrome verifies local file selections. No remote upload acceptance is inferred. Word documents are generated, reopened, and checked against recorded hashes. Native Word pagination is outside the portfolio verification. The loopback guard, route allowlist, synthetic service wiring and disposable workspace are described in the [release audit](docs/v3-release.md).
