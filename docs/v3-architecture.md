# V3 system architecture

## Runtime boundaries

```mermaid
flowchart TB
  TAB["Browser dashboard"] -->|"Loopback HTTP, session token, tab presence"| HTTP["V3 dashboard API"]
  HTTP --> COORD["DashboardWorkflow"]
  COORD --> SEARCH["Single work executor"]
  COORD --> CHROME["Single browser executor"]
  COORD --> MAIL["Receipt executor"]
  SEARCH --> IN["Synthetic mailbox and ATS transport"]
  SEARCH --> DOCS["Bounded document worker pool"]
  DOCS --> SCRIPT["Scripted response adapter"]
  DOCS --> ART["Versioned DOCX and validation artifacts"]
  CHROME --> FIX["Managed Chrome, allowlisted fixture form"]
  FIX --> HUMAN["Human-controlled local completion"]
  HUMAN --> MAIL
  MAIL --> XLS["Excel tracker"]
  SEARCH & DOCS & CHROME & MAIL --> DB[("SQLite ledger")]
  DB --> HTTP
```

The CLI creates two loopback servers on dynamically assigned ports. The dashboard grants a single-use link to obtain a session token. Same-origin checks cover state-changing requests, and the presence stream allows a refreshed or returning dashboard tab to reconnect. The Chrome worker uses separate browser contexts for prepared forms. Each context is pinned to the selected loopback fixture path. A synthetic completion event creates an attempt and independently generates an acknowledgment message. Receipt matching reuses the pinned run and saved posting identity.

## Storage relationships

```mermaid
erDiagram
  APPLICANTS ||--o{ EVIDENCE_REVISIONS : approves
  APPLICANTS ||--o{ DISCOVERY_BATCHES : owns
  DISCOVERY_BATCHES ||--o{ BATCH_JOBS : selects
  JOBS ||--o{ BATCH_JOBS : appears_in
  JOBS ||--o{ JOB_OBSERVATIONS : versions
  JOBS ||--o{ JOB_SOURCES : identifies
  JOB_OBSERVATIONS ||--o{ BATCH_JOBS : pins
  APPLICANTS ||--o{ APPLICATIONS : reviews
  JOBS ||--o{ APPLICATIONS : targets
  APPLICATIONS ||--o{ RUNS : records
  EVIDENCE_REVISIONS ||--o{ RUNS : grounds
  RUNS ||--o{ DOCUMENTS : hashes
  APPLICATIONS ||--o{ EMPLOYER_SESSIONS : retains
  RUNS ||--o{ EMPLOYER_SESSIONS : pins
  APPLICATIONS ||--o| SUPERVISED_SUBMISSION_ATTEMPTS : reserves
  APPLICATIONS ||--o| CONFIRMED_SUBMISSIONS : reconciles
```

This diagram shows core logical relationships. Additional tables cover identity aliases, processing and review notes, receipt attempts, submission history, exports and alert checkpoints. Application display status is projected from the preparation and confirmation records. An application whose underlying package stays `READY` can display `Applied` once a confirmed receipt exists.

## Work and recovery

| Boundary | Ownership and recovery |
| --- | --- |
| Search | An expiring SQLite lease and saved observations support safe checkpoints. An alert is marked processed after its slice is saved. Replaying the same posting goes through the normal alias and deduplication rules. |
| Documents | A bounded pool shares the evidence rules and serializes ledger state changes through transactions. The writer may send one correction for qualifying hard failures. A failed full-posting upgrade restores the pointer to the prior approved run and retains failed-run evidence. |
| Chrome | One executor owns all Playwright operations. Independent retained sessions pin the document run, form identity, checked fields and attachment digests. Form closure preserves the package. Attachment or handoff history can require review before any retry. |
| Handoff | The preparation worker releases control of the same form. The applicant clicks the fixture completion button. The local observer records one attempt and awaits mailbox reconciliation. |
| Confirmation | Exact posting and role matches can reconcile automatically. Ambiguity requires review. SQLite is authoritative. Excel is regenerated from committed records. |
| Exit | Tab presence controls detachment. The fixture launcher owns a workspace lock, drains workers, closes its Chrome browsers and servers, and removes its temporary workspace on normal shutdown. |

The [original replay architecture](architecture.md) documents the smaller quick replay and its independent database.
