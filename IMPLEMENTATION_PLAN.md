# Ridgeline Quote Approvals: Implementation Plan

## Scope and constraints

- [x] Review the assessment and supplied data.
- [ ] Implement the service at the repository root without editing
  `assessment_instructions.md` or anything in `data-pack_platform/`.
- [ ] Never write to SAP or the reporting data; require human approval before
  a quote can reach a customer.
- [ ] Document every assessment simplification or stub, why it was chosen,
  and what the production implementation would do.

## Tech stack

- Python 3.12, with a project-local `.venv`.
- FastAPI and Uvicorn for the HTTP service.
- SQLite for local quote, approval, and audit persistence.
- The supplied CSV exports as read-only reporting data and the supplied mock
  stock API as the HTTP integration.
- pytest for automated tests; an HTTP client for stock calls and API tests.

The virtual environment has been created and verified. Dependencies are declared
in `requirements.txt`.
On Windows PowerShell, activate it with `.\.venv\Scripts\Activate.ps1`, or run
Python directly with `.\.venv\Scripts\python.exe`.

## 1. Service and persistence

- [x] Create and verify the local Python virtual environment.
- [x] Define dependencies, application structure, configuration, and startup.
- [x] Add a quote-creation endpoint as the primary integration entry point for
  the quote-generation service and for submitting arbitrary valid test drafts.
  Validate the draft payload and return the resulting quote and routing details
  or a clear validation or processing error.
- [x] Create SQLite storage for drafts, quotes, approval steps, duplicates, and
  audit events; keep operational data separate from the reporting exports.
- [x] Read products, customers, contract prices, approvers, and export metadata
  from the supplied data without modifying it.
- [x] Provide an injectable, configurable clock with a fixed timestamp or the
  actual system clock. Default to the assessment time, October 12, 2026, 09:30
  Central, and use timezone-aware values.

## 2. Pricing and stock

- [x] Apply valid contract prices or list prices, then the proposed discount.
  Flag expired contract prices and use the list price.
- [x] Use decimal arithmetic for amounts and calculate effective discount
  against the total at list price.
- [x] Flag unavailable pricing explicitly; never invent prices or route using
  fabricated totals.
- [x] Call the stock API with a timeout and bounded retries with backoff.
  After retries are exhausted, flag stock as unavailable rather than guessing
  or blocking quote processing.
- [x] Flag low-confidence lines, parts not found or out of stock in all
  warehouses, stock older than 24 hours, and reporting exports older than
  36 hours.

## 3. Routing, review, and audit

- [x] Put approval thresholds and routing settings in `approval_rules.json`.
  The first matching tier wins; edit the file and restart to apply changes. Give VP
  approval precedence above 25%; otherwise use a regional manager above 15%
  or for a net total of at least $25,000; otherwise use specialist-only
  approval.
- [x] Resolve out-of-office approvers through their configured backups.
- [x] Require specialist review first, any routed approval next, and specialist
  final sign-off before the quote is approved. Do not implement customer delivery.
- [x] Expose endpoints for listing, reviewing, approving, and rejecting quotes.
  Enforce the applicable specialist or routed-approver role with a user-ID
  header as an assessment simplification.
- [x] Run creation through the same pricing, stock, routing, duplicate, and audit
  pipeline used by all other draft submissions.
- [x] Detect drafts with the same RFQ and lines within 24 hours; populate
  `duplicate_of` and avoid a second approval request.
- [x] Record actions with actor, timestamp, action, and before/after status or
  field values.
- [x] Expose `PATCH /quotes/{draft_id}` as an HTTP 501 editing stub and explain
  how edits would trigger repricing and rerouting.

## 4. Tests and assessment deliverables

- [x] Test each approval tier and threshold boundary, backup routing, and
  duplicate detection.
- [x] Test pricing, stale data, stock retries and failures, authorization,
  workflow transitions, and audit records.
- [x] Test quote creation with custom drafts, invalid payloads, and duplicate
  submissions, including its response and audit record.
- [x] Test both clock modes and time-dependent pricing, freshness, backup
  availability, and duplicate detection.
- [x] Provide a separate sample-processing command that starts the service and
  mock stock API, waits until both are ready, and submits drafts one by one
  through the creation endpoint. Components are tested with synthetic data.
- [ ] Run the implemented command when requested to generate and verify
  `outputs/routing_results.json` for all ten supplied drafts. The command writes
  ordered, validated results, reports failures, and cleans up its own processes;
  it has not yet been run on the supplied drafts.
- [x] Create `README.md` using exactly these headings and order:
  `# Ridgeline Quote Approvals`, `## Repository`, `## How to Run`,
  `## Approach`, `## Reliability`, and `## Production`.
- [x] Include setup, service, sample-processing, and test commands; describe
  pricing, routing, reliability, roles, clock configuration, stubs, and the
  key decision.
- [x] Document the quote-creation request and response, and explain the sample
  command's prerequisites, process lifecycle, and repeat-run behavior.
- [x] Include a Mermaid production deployment diagram, monitoring including
  draft-to-approval time, production rule changes without a code release, and
  a two-week roadmap. Explain each simplification and its production equivalent.
- [x] Confirm `.env.example` is not required: the service reads JSON settings,
  not environment variables. Keep real `.env` files out of the submission.
- [x] Keep `.chat-history/` in the deliverables.

## 5. Recording and submission

- [ ] Open the recording with the plan, stubs, and reasons for them.
- [ ] Demonstrate the sample drafts, including specialist-only, manager, VP,
  backup, duplicate, and failure cases. Explain that automated routing retains
  human approval as the key decision.
- [ ] Show the production diagram and explain deployment, monitoring, rule
  changes, and the two-week roadmap.
- [ ] Verify all deliverables, complete the recording, and prepare
  `ridgeline-quote-approvals.zip` without `.env`.
- [ ] Submit the public recording link and ZIP; perform the requested Git
  submission steps separately.
