# V3 portfolio release and publication audit

## Scope

The published V3 expansion extends the 29-file quick replay. This handoff candidate preserves its executable files and expands the README and synthetic media. The original replay, fixtures, tests, and two screenshots remain available. The expansion reuses the original V3 ledger, discovery and preparation orchestration, grounding and correction rules, form mapping, handoff state machine, receipt matching, export logic, and dashboard. The V3 launcher constructs a dedicated temporary workspace and explicit synthetic services.

| Capability | Working V3 project | Expanded portfolio |
| --- | --- | --- |
| Job intake and posting resolution | Gmail job alerts, selected employer/ATS sources, and posting review | Original parser, normalization, identity, checkpoint, resolution and qualification logic driven by authored messages and mock transport |
| Document preparation | Configured AI providers, applicant evidence and approved templates, native Word layout checks when available | Original evidence and document orchestration, synthetic evidence, scripted responses, bounded correction and hashed DOCX artifacts. Reopened file contents and hashes are checked. |
| Browser preparation | Supervised professional workflow, selected ATS integrations, employer-specific attachment and verification paths | Original generic adaptive preparation, retained Chrome sessions, loopback-only forms, SHA-256 input verification, and human-controlled fixture completion |
| Receipt and tracker | Selected live Gmail receipt reconciliation and Excel tracking | Original matcher, SQLite receipts and workbook writer driven by synthetic messages. Workbook posting URLs are reference text. |
| Delivery | Long-lived private workspace and operational startup | Original V3 UI with fixture controls, an isolated temporary ledger and on-demand local servers |

The working-project publication manifest determined reuse. Class A first-party code was eligible after source review. Classes B and C were cleaned or connected to synthetic boundaries. Class D operational account connectors, provider submission and compatibility contracts, verification-code handling, and provider attachment implementations stayed private. Class E records, applicant materials, private Git history, captures, vendor bundles, and build artifacts were excluded. Legacy desktop entry points and OCR also stayed outside this candidate.

## Privacy, security, and redistribution

- Both Python servers bind to loopback. The V3 CLI denies external DNS lookups and TCP connections, including connections to other local ports. The narrow Windows Playwright bootstrap exception permits its loopback wakeup socketpair. The Chrome form context pins one fixture path, allows GET only, closes WebSocket connections, and blocks service workers and downloads.
- The synthetic mailbox and mock provider return authored messages in memory. Their URLs and sender identities model recognized formats. The default HTTP transport fails closed. Posting references in the dashboard and workbook are rendered as text.
- The fixture browser has its own short-lived context and profile. The synthetic completion handler updates the local DOM, while the fixture server rejects all POST requests. Final preparation and completion remain separate stages. The demo observes the simulated outcome, saves a single attempt and awaits an independently classified receipt.
- The launcher creates fresh evidence and a fictional profile inside its temporary workspace. It loads no existing profiles, credentials, account clients, or employer data. The files in the repository contain source and fictional examples. Runtime DOCX, SQLite, Excel and browser files are generated locally.
- The portfolio source and synthetic fixtures are first-party project material. Dashboard screenshots were captured from the actual running fixture application and use system fonts. Provider names identify reference formats. No third-party code, vendor page assets, copied job postings, runtime data, or dependency binaries are bundled. Dependencies retain their upstream terms and are installed independently. See [third-party notices](../THIRD_PARTY_NOTICES.md).
- The project remains source-visible without an open-source license declaration. The candidate descends only from the already-public snapshot. See the [exact file manifest](PUBLIC_FILE_MANIFEST.md).

## Candidate inventory and verification

| Measurement | Expanded public candidate |
| --- | --- |
| Published V3 baseline | 105 tracked files and nine screenshots |
| Proposed portfolio tree | See the [exact manifest](PUBLIC_FILE_MANIFEST.md) for the staged documentation and media additions. |
| Original V3 reuse | 53 of 68 original Python module names represented in full or in part, plus all five dashboard frontend files |
| Expanded V3 package | 59 Python modules and five dashboard assets, totaling 20,701 physical source lines |
| Both packaged demos | 81 Python, HTML, CSS and JavaScript source files, totaling 24,230 physical lines |
| SQLite | Schema version 9. A new V3 ledger creates 28 application tables and adds the processed-alert table on first use, for 29 after fixture intake. |
| Full candidate suite | 24 test cases passed on Windows with Python 3.11 and installed Chrome, including the end-to-end Chrome test |
| Focused checks | 16 retained quick-replay tests passed. Seven V3 lifecycle, checkpoint, queue recovery and migration tests passed. The two migration tests retain the backup and rollback requirements. |

The imported schema-1 migration test now expects version 9 because initialization actually applies the version-9 migration. The test also checks profile preservation, rollback backup version and contents, database integrity, foreign keys, and idempotent reinitialization. The deliberate SQL failure still requires a version-1 database and preserved applicant record after rollback.

The Chrome test exercises overlapping document run intervals, serialized retained browser work, same-session handoff, digest readback, rejected and corrected claims, a failed document upgrade and a subsequent successful upgrade, a blocked external navigation, an ambiguous receipt and its dismissal, exact and parent-company receipt matches, duplicate protection, workbook reconciliation, browser closure, and temporary-workspace cleanup.

## Historical working-project evidence

The December 7 private inventory counted 68 Python modules, 75 first-party application source files, 28,370 physical application lines, 28 application tables, and 79 test modules with 1,013 unique tests collected. The private audit ran a separate focused set of 96 passing tests. The collection figure describes the private suite's size.

A November 23 private run recorded 37 validated packages from 38 saved opportunities and 74 one-page DOCX files verified in Word. Separate historical checks recorded partial live employer form preparation, resume attachment verification, and Gmail receipt reconciliation. These are private project outcomes. Portfolio evidence comes from the synthetic replay.

| Historical Chrome interaction | Before | After |
| --- | ---: | ---: |
| First navigation to Search Results | 10,151 ms | 371 ms |
| Application selection | 6,999 ms | 13.7 ms |
| Saved job selection | 10,584 ms | 21 ms |

The benchmark used headless Chrome on copied Windows DEV snapshots with the coordinator disabled. Figures are medians from five runs per interaction. Source and schema revisions and the saved qualification projection differed between the before and after snapshots. These measurements apply to that local workload.

## Platform limits and follow-up

Windows and installed Google Chrome are the verified expanded demo environment. The quick replay only requires the base install and can use the corresponding virtual-environment Python on POSIX. The synthetic DOCX checks cover content structure and recorded bytes. Native Word pagination and live employer acceptance require separate verification. The mock writer exercises response contracts, validation, and repair with deterministic outputs. The application does not estimate general model quality from these cases.

The runtime is disposable. A forced termination can leave generated synthetic files in the OS temporary directory. Recovery behavior is checked within a saved demo session and in disposable migration and checkpoint fixtures. The release does not ship a persistent operational workspace.

## Proposed release notes

- Ship the original V3 dashboard, schema, and coordinator with a second, end-to-end offline demonstration.
- Include document correction and versioning, local Chrome form preparation, human-controlled completion, synthetic receipt reconciliation, and the Excel projection.
- Add synthetic browser captures, the system diagrams, lifecycle and migration tests, and this publication audit.
- Preserve the earlier quick replay and the source-visible project license posture.
