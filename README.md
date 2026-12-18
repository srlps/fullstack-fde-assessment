# Ridgeline Quote Approvals

## Repository

https://github.com/srlps/fullstack-fde-assessment

A local FastAPI service that prices extracted drafts, checks stock, routes
approvals, and records quote actions without writing to SAP.

Project layout:

```text
quote_service/          API, configuration, reporting, stock, and SQLite workflow
                        plus the isolated sample runner and server
tests/                  Automated service and integration tests
outputs/                Generated routing results and per-run sample databases
settings.json           Service settings and assessment clock
approval_rules.json     Configurable approval tiers
requirements.txt        Python dependencies
data-pack_platform/     Read-only assessment data and mock stock API
assessment_instructions.md
IMPLEMENTATION_PLAN.md  Progress and remaining deliverables
.chat-history/          Assistant conversation history
```

Keep the assessment instructions and data pack unchanged when contributing.
Run the test command below for changes. No license or separate contribution
guide is currently included; consult the repository owner before reuse or
contribution.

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

The interactive API documentation is at `http://127.0.0.1:8000/docs`; the
generated schema is at `http://127.0.0.1:8000/openapi.json`. The service listens
on port 8000 and the supplied mock defaults to port 8080.

**API**

| Method and path | Behavior |
| --- | --- |
| `POST /quotes` | Submit one draft for pricing, stock checks, duplicate detection, and routing; returns the result with HTTP 201. |
| `GET /quotes` | List stored quote results in insertion order. |
| `GET /quotes/{draft_id}` | Get one stored quote result. |
| `GET /quotes/{draft_id}/audit` | List the quote's recorded state changes in order. |
| `POST /quotes/{draft_id}/review` | Record the initial specialist review. |
| `POST /quotes/{draft_id}/approve` | Approve the pending routed or final specialist step. |
| `POST /quotes/{draft_id}/reject` | Reject the current approval step. |
| `PATCH /quotes/{draft_id}` | Editing stub: always returns HTTP 501 with `{"detail": "Quote editing is not implemented"}`; it does not inspect or change the quote. |

Creation, review, approval, and rejection require an `X-User-ID` header.
Creation records the supplied ID as the submitting actor; review and final
approval require a `quote_specialist`, while a pending routed step requires the
selected approver ID. Read endpoints and the non-mutating editing stub do not
require the header. These checks are a local assessment stub, **not
authentication**.

For example, submit one draft from PowerShell:

```powershell
$draft = @'
{
  "draft_id": "DQ-DEMO-1",
  "rfq_id": "RFQ-DEMO-1",
  "customer_id": "C1002",
  "created_at": "2026-10-12T08:05:00-05:00",
  "prepared_by": "S01",
  "proposed_discount_pct": 8,
  "lines": [
    {"line": 1, "part_number": "RL104165", "quantity": 30,
     "unit": "EA", "extraction_confidence": 0.97}
  ]
}
'@
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/quotes `
  -ContentType 'application/json' -Headers @{'X-User-ID' = 'extractor'} -Body $draft
```

Use unique draft and RFQ IDs on subsequent independent submissions. The full
sample draft shape is in `data-pack_platform/draft_quotes.json`: `created_at`
must have an offset, discount must be between 0 and 100, and each line needs a
unique positive line number, part number, positive quantity, unit, and
confidence between 0 and 1. Line `description` and draft `note` are optional.

The response contains `draft_id`, routing `status` (`specialist_only`,
`approver_required`, `duplicate`, or `pricing_unavailable`), `workflow_status`,
`net_total`, `effective_discount_pct`, `approver_id`,
`specialist_review_flags` (`line` and `reason`), and `duplicate_of`.
Unavailable or inapplicable values are `null`; flags are an empty array when
none apply. `status` describes routing and does not change as approvals progress.

For a specialist-only quote, call `/review` and then `/approve` as a specialist.
For a routed quote, the selected approver must call `/approve` after review,
then a specialist calls `/approve` for final sign-off. The state progresses
through `pending_specialist_review`, optionally `pending_manager`,
`pending_specialist_final`, and `approved`; an authorized rejection produces
`rejected`. Duplicate and `pricing_unavailable` quotes cannot progress through
these actions.

Errors include HTTP 422 for invalid input or a missing required header, 403 for
an unauthorized action, 404 for an unknown quote, 409 for a duplicate draft ID
or invalid transition, 502 for a non-retryable stock API HTTP error, and 503
when an approver cannot be resolved. Stock retries exhausted and missing pricing
are instead visible in the created result. The edit stub returns 501 even for an
unknown draft ID and does not validate an edit payload.

Run the tests and enforce coverage above 85%:

```powershell
.\.venv\Scripts\python.exe -m pytest --cov=quote_service --cov-report=term-missing --cov-fail-under=86
```

To process the supplied ten drafts and create `outputs/routing_results.json`:

```powershell
.\.venv\Scripts\python.exe -m quote_service.sample_runner
```

Run this separately from the service commands above. It starts its own stock
mock and API on available ports, waits for readiness, submits the drafts one at
a time, and stops only the processes it started. It uses the assessment clock,
keeps the mock defaults (10% request failures and 150 ms latency), and creates a new SQLite database named
`outputs/sample-run-*.sqlite3` for each run. These databases retain each run's
quote and audit records, including after a failure; the normal service database
is untouched. The supplied mock binds all network interfaces, so run it only
in a trusted environment.

On success the command atomically replaces `outputs/routing_results.json` with
the ten results in input order. Each run avoids draft-ID conflicts, but random
mock failures can produce different stock review flags after retries. The runner
removes inherited `MOCK_FAILURE_RATE` and `MOCK_LATENCY_MS` overrides only from
the mock's child environment so its defaults apply; it sets `PORT` to an
available port and leaves the parent environment unchanged. Startup, submission,
or invalid-output errors stop the run and leave any previous results file
unchanged. The results file is generated by this command and is not included
until the command has been run.

## Approach

The service reads the supplied reporting CSV files without modifying them.
Valid contract prices take precedence over list prices, and the proposed
discount applies to either. Effective discount compares the net total to list
price. Monetary calculations use decimal arithmetic; routing uses unrounded
values. Expired contracts fall back to list price with a review flag. Missing
pricing produces a `pricing_unavailable` workflow, not an invented price.

**Approval routing configuration**

`approval_rules.json` contains a `tiers` array evaluated from top to bottom.
The first matching tier determines the additional approver; later tiers are
ignored. If none matches, the quote needs specialist approval only. Specialist
review and final sign-off are always required regardless of these tiers.

Each tier has:

| Key | Meaning |
| --- | --- |
| `name` | Non-empty descriptive name; it does not determine routing. |
| `any` | Non-empty array of conditions. The tier matches if **at least one** condition matches. |
| `approver.role` | Role of the additional approver, such as `regional_manager` or `vp_sales`. |
| `approver.region` | `$customer` for the customer's region, or an exact region value such as `ALL`. `ALL` is not a wildcard. |

Each condition contains `field`, `operator`, and a numeric `value`:

- `field` is `net_total` in USD after discounts, or `effective_discount_pct`
  relative to list price; for example, `15` means 15%, not 0.15%.
- `operator` is `gt` (`>`), `gte` (`>=`), `lt` (`<`), `lte` (`<=`), or
  `eq` (`=`). Comparisons use unrounded calculated values.
- Conditions in `any` are ORed. Combining conditions with AND, nested
  conditions, and fields other than the two above are not supported.

To write a rule, choose its conditions, approver, and priority, then add a tier
at the appropriate position. For example, the following **complete replacement**
also routes quotes of $100,000 or more to the VP, even if their discount is
small. It is an example of a changed policy, not the current assessment policy:

```json
{
  "tiers": [
    {
      "name": "vp_high_discount_or_large_quote",
      "any": [
        {"field": "effective_discount_pct", "operator": "gt", "value": 25},
        {"field": "net_total", "operator": "gte", "value": 100000}
      ],
      "approver": {"role": "vp_sales", "region": "ALL"}
    },
    {
      "name": "regional_manager",
      "any": [
        {"field": "effective_discount_pct", "operator": "gt", "value": 15},
        {"field": "net_total", "operator": "gte", "value": 25000}
      ],
      "approver": {"role": "regional_manager", "region": "$customer"}
    }
  ]
}
```

In this example, a $100,000 quote matches both tiers but goes to the VP because
that tier comes first. The current file instead routes to the VP only when the
effective discount exceeds 25%; its manager tier matches a discount over 15%
or a net total of at least $25,000.

The selected role and region must match exactly one entry in the read-only
`data-pack_platform/reporting_db/approvers.csv` export. The configured
out-of-office backup chain is then applied; a missing or ambiguous approver or
unavailable backup causes a routing error, not a specialist-only fallback.
Changing available approvers requires an updated reporting export, not an edit
to the supplied data pack.

Use valid JSON with at least one tier and one condition per tier; unknown keys,
fields, and operators are rejected. The service loads the path configured by
`approval_policy_path` in `settings.json` at startup. After editing the policy,
restart the service, run the tests, and check examples around each threshold.
Existing quotes retain their previously selected approver; the new rules apply
to newly processed quotes. If a policy change is intentional, update any tests
that assert the old policy.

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

**Service configuration and storage**

`settings.json` is loaded at startup, relative paths are resolved from the
working directory, and settings changes require a restart:

| Key | Purpose |
| --- | --- |
| `database_path` | Local SQLite quote and audit database; must be outside the data pack and reporting export. |
| `reporting_path` | Directory containing the read-only reporting CSVs and export metadata. |
| `stock_url` | Base URL of the stock API. |
| `stock_timeout_seconds` | Timeout for each stock request. |
| `stock_attempts` | Total attempts per part, including the first request. |
| `stock_backoff_seconds` | Initial retry delay; subsequent delays double. |
| `fixed_time`, `business_timezone` | Assessment timestamp or system clock and business timezone. |
| `approval_policy_path` | Approval rules JSON file loaded at startup. |
| `rules.low_confidence` | Confidence below which a line is flagged. |
| `rules.stock_max_age_hours`, `rules.reporting_max_age_hours` | Ages above which stock and reporting snapshots are flagged as stale. |

The service itself does not read environment variables. The supplied mock
accepts `PORT`, `MOCK_FAILURE_RATE`, and `MOCK_LATENCY_MS`; its defaults are
8080, 0.1, and 150 ms respectively. It is an assessment mock, not a
production integration. No `.env.example` is needed for the service because it
uses JSON configuration; never include a real `.env` in the submission.

SQLite stores original draft JSON and quote results in `quotes`, and actor,
action, timestamp, and before/after result snapshots in `audit`. Successful
creation, review, approval, and rejection actions are recorded transactionally;
reads, the editing stub, and failed requests are not audit events.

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

- **Deployment:** run authenticated service instances on Ridgeline's private
  network; use encrypted, read-only connections to the reporting replica and
  stock API. SAP remains the system of record and receives no service writes.
  Replace local SQLite and per-run mock processes with a managed transactional
  database, durable ingestion, backups, and real upstream integrations.
- **Monitoring:** measure draft-to-approval latency and queue age by tier and
  region; alert on stock timeouts/retries, stale data, routing failures,
  duplicate rates, service errors, and audit/database failures.
- **Rule changes:** replace local JSON and restart with a validated, versioned
  policy store and authorized approval workflow, with audit, testing, rollback,
  and controlled rollout without a code release.
- **Two more weeks:** prioritize SSO and verified service identities, restricted
  reads and tamper-resistant audit, durable idempotent ingestion, quote edits
  with repricing and approval invalidation, and operational dashboards.
