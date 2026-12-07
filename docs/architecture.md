# Architecture notes

## Source and data contracts

The offline runner passes bundled JSON payloads into the V3 normalization functions. The three source shapes demonstrate different ID, timestamp, and description rules. HTML becomes plain text, tracking parameters are dropped from canonical URLs, and a publisher's update or creation time stays distinct from original publication time. A missing original date stays unknown.

The SQLite schema preserves three identities.

| Identity | Purpose |
| --- | --- |
| Job | Stable posting identity from a source or canonical URL, with explicit alias matching. |
| Observation | Job and content hash of the normalized record, including its observed time. An exact replay reuses the observation ID. A changed record is retained separately. |
| Application run | Applicant-scoped draft bound to a batch job and an approved evidence revision. Artifact rows refer to this run. |

The fixture displays the earliest admitted observation for each job. The later variant is retained to demonstrate version history. The runner rejects ambiguous matching aliases and runs with a newly created fixture directory. The export initializes a reduced SQLite schema. Production migration and retry coordination are outside that schema.

## Evidence and writing

The evidence parser verifies the applicant header, extracts source lines, and assigns fact IDs from owner and fact content. Evidence revisions use a SHA-256 snapshot hash. Reloading checks the snapshot against the saved hash and parsed facts. Planned work remains visible as a distinct state and is excluded from writing support.

Qualification uses recognized requirement phrases, skill matches, and the available evidence. Its percentages describe coverage on those rules. The source modules retain separate fit and location or eligibility outcomes.

The writer boundary takes a posting, profile context, analysis, and fact records and returns a typed draft with evidence citations. The public writer is a deterministic fixture implementation. The model request and schema are inspectable code paths in the demo, and the runner makes no inference call.

Validation combines structured contracts with deterministic checks. Exact excerpts can pass. Wording that needs judgment can be flagged for review. Unsupported tools, ownership changes, or metrics can fail. This is a bounded factual screen. A production quality evaluation would need a separately labeled dataset and human adjudication.

## Publication and review

Word files are generated into temporary run folders. Per-file atomic replacement precedes a database transaction that records hashes and marks the package for review. The transaction rolls back if database registration fails. The public application ends at that state. Process-exit cleanup removes temporary data during normal termination.

The browser view is a small presentation surface for the synthetic run. It is separate from the working application's operational dashboard. It binds to the loopback interface, serves static review pages and CSS, and has no submission or provider connection.

## Code provenance

The snapshot reuses original V3 models, provider-shaped normalizers, qualification and attribution rules, evidence retrieval and request assembly, SQLite schema and transactional methods, and Word builders. Selected modules were trimmed to remove runtime-specific branches and private defaults. The fixture runner, portfolio review, and focused tests were added for this release. No operational checkout or history is embedded.
