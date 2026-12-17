# Ridgeline Quote Approvals

## Repository

https://github.com/srlps/fullstack-fde-assessment

## How to Run

From the repository root, using Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

In one terminal, start the supplied mock stock API:

```powershell
$env:MOCK_FAILURE_RATE = "0"
.\.venv\Scripts\python.exe .\data-pack_platform\mock_stock_api.py
```

In another terminal, start the service:

```powershell
.\.venv\Scripts\python.exe -m uvicorn quote_service.main:create_app --factory
```

The interactive API documentation is at `http://127.0.0.1:8000/docs`. Submit a
draft matching the shape in `data-pack_platform/draft_quotes.json` to
`POST /quotes` with an `X-User-ID` header. The API also supports `GET /quotes`,
`GET /quotes/{draft_id}`, `GET /quotes/{draft_id}/audit`, and
`POST /quotes/{draft_id}/review`, `/approve`, and `/reject`; state-changing
requests require `X-User-ID`.

Run the tests and enforce coverage above 85%:

```powershell
.\.venv\Scripts\python.exe -m pytest --cov=quote_service --cov-report=term-missing --cov-fail-under=86
```

The separate automatic sample-processing command and
`outputs/routing_results.json` are planned for the next implementation step;
they are not yet available.

## Approach

The service reads the supplied reporting CSV files without modifying them.
Valid contract prices take precedence over list prices, and the proposed
discount applies to either. Effective discount compares the net total to list
price. Monetary calculations use decimal arithmetic; routing uses unrounded
values. Expired contracts fall back to list price with a review flag. Missing
pricing produces a `pricing_unavailable` workflow, not an invented price.

`approval_rules.json` controls ordered routing tiers. The first matching tier
wins; `any` conditions are ORed, with `gt`, `gte`, `lt`, `lte`, or `eq`
comparisons on `net_total` or `effective_discount_pct`. Approvers are selected
by role and region; `$customer` uses the customer's region. If no tier matches,
only specialist approval is required. Edit the file and restart the service to
apply changes. Invalid configuration prevents startup. Out-of-office approvers
are replaced by their configured backups.

Every quote goes through specialist review, any routed approval, and specialist
final approval. The service records state-changing actions and their before and
after snapshots in SQLite. There is no customer delivery endpoint. The key
decision is to automate routing, not human sign-off.

`settings.json` controls the database and reporting paths, stock client,
freshness thresholds, and clock. The default fixed time is
`2026-10-12T09:30:00-05:00`, as required for the assessment sample. Set
`fixed_time` to `null` to use the system clock, or provide another offset-aware
ISO timestamp. Times are interpreted in the configured business timezone.
Restart the service after changing settings. The fixed clock is an assessment
simplification; production should use the system clock and synchronized time.

Quote editing is not implemented. In production, an edit would invalidate prior
approvals, record changed fields, reprice, recheck stock, and reroute before
requiring new human sign-off.

## Reliability

Stock requests use a timeout and bounded exponential-backoff retries. Exhausted
retries create review flags instead of guessing stock or blocking quote
creation. Missing or stale stock, low extraction confidence, expired contracts,
and stale reporting exports are also flagged. The supplied export is considered
stale only when older than 36 hours, not merely because it is a day old.

Duplicates share an RFQ and the same multiset of part numbers, quantities and
units within the previous 24 hours; their result references the original draft
and creates no second approval workflow. SQLite transactions serialize duplicate
checks and approval transitions. Reusing an existing draft ID returns a conflict.

The user-ID header and unauthenticated read endpoints are assessment-only
simplifications, not security controls: callers can impersonate users. The
stock API is a local mock. CSV snapshots and SQLite simplify local setup;
production needs authenticated integrations and managed persistence.

## Production

```mermaid
flowchart LR
    Generator[Quote generation service] --> Service[Quote approval service]
    Service --> DB[(Managed quote and audit database)]
    Service --> Reporting[Read-only reporting replica]
    Service --> Stock[Read-only stock API]
    SAP[SAP] --> Reporting
    Users[Authenticated reviewers] --> Service
```

- Use SSO, verified service identities and role-based authorization; restrict
  read and write access and protect audit records against tampering.
- Use a managed transactional database, reliable ingestion and idempotency,
  monitored backups, and authenticated, encrypted upstream integrations.
- Monitor draft-to-approval time, queue age, stock errors and retries, stale
  data, routing failures, and approval outcomes.
- Manage policy through validated, versioned configuration with approval,
  auditing and controlled rollout rather than manually editing a local file.
- With two more weeks, prioritize production identity, resilient ingestion,
  editable quotes with approval invalidation, and operational observability.
