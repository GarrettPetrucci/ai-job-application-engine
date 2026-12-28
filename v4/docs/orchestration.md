# Agent orchestration and review workflow

This is the design the private system runs under Claude Code. The role definitions are in [`../agents`](../agents).
They refer to private files (a career record, approved answers, project instructions) that are not published.
The public demo simulates the queue; it starts no agent and fills no employer form.

## Roles

| Role | Does | Cannot |
|---|---|---|
| Lead (one session) | Assigns work, claims jobs, checks duplicates, records receipts, keeps handoffs | |
| job-researcher | Verifies posting details on the employer's own site | Write anything |
| career-specialist | Tailors documents and drafts answers from verified career records | Fill forms |
| application-worker (up to two) | Fills one employer form from validated documents and approved answers | Submit, tick consent, solve a CAPTCHA |
| quality-reviewer | Independently checks documents and the filled form | Change anything |

## One application

1. Verify the official posting and check for duplicates.
2. Retrieve the verified career evidence relevant to it.
3. Prepare the résumé, any useful cover letter, and drafts of new written answers in one pass.
4. The reviewer checks the whole package against the posting and the career record. No saved job description means no pass.
5. Fix material findings and recheck only what changed.
6. Fill the form, then follow the submission rules below.

## Who submits

The Python engine never submits. The Lead session may click Submit on an ordinary application after the reviewer passes
it, using only approved answers and validated documents. It stops for the applicant at any consent, terms or
certification box, CAPTCHA, sign-in or account requirement, legal or demographic answer that is not already approved,
new written answer that is not approved, employer restriction on AI or automated applications, or permission block.
It submits once; without confirmation the result is recorded as unconfirmed and not retried.

## Evidence checks

`local_quality` runs before the paid model is used for writing or review:

- `packet`: pulls the requirements quoted from the posting and locates matching career-record sections (needs a local
  Ollama model). It locates evidence; it does not judge it.
- `lint`: deterministic checks for numbers absent from the record, claims of paid experience that do not exist,
  invented feelings, generic phrases, duplicated text and copied cover-letter runs.
- `semantic`: a local-model opinion on whether a written answer addresses its question.

A packet or a clean lint is not a review. Fit, gaps, factual accuracy and the final review remain judgment calls.
