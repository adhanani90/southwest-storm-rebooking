# Denver storm rebooking

The local agent page lists cancelled bookings awaiting a rebooking or an agent decision, newest cancellation first. Each row displays the top stored suggestion. Review opens the first three options on the page, with **Show more** for the rest. Departure and arrival times use the local clock at their respective airports. [REBOOKING_SPEC.md](REBOOKING_SPEC.md) contains ZERO's original rules. [DECISIONS.md](DECISIONS.md) records the implementation decisions, including seating-tier ranking and the acceptance criteria's 3+1 split rule.

## Setup in PowerShell

Run these commands from the repository root with Python 3.10 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r service/requirements.txt
.\.venv\Scripts\python.exe -m pip install pytest
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set the variables in `.env` or in the service environment. `.env.example` lists names only, and `.env` is ignored by Git.

- `NEXT_PUBLIC_SUPABASE_URL`
- `SUPABASE_SECRET_KEY` or `SUPABASE_SERVICE_ROLE_KEY`
- `OPENROUTER_API_KEY`
- `OPENROUTER_MODEL`
- `REBOOKING_REQUEST_DATE` (optional, defaults to `2026-11-18` for the storm replay)

In the Supabase SQL Editor, apply [001_schema.sql](service/migrations/001_schema.sql) and [002_confirm.sql](service/migrations/002_confirm.sql) for a fresh project. Review and apply [003_waiting_queue.sql](service/migrations/003_waiting_queue.sql) for suggestion storage and booking decisions, then [004_split_consent.sql](service/migrations/004_split_consent.sql) for split consent. The server role handles database access for the page.

## Seed

Place the two CSVs in `data/`. The script looks for the requested filenames first and accepts a single suffixed copy of each file if the canonical name is absent.
The CSVs are not committed. `.gitignore` excludes `data/*.csv` because the bookings file holds passenger names. Each copy of the repository needs its own files in `data/`. Without them, the two dataset tests skip with the reason `data/*.csv missing`.

```powershell
.\.venv\Scripts\python.exe -m service.seed --validate-only
.\.venv\Scripts\python.exe -m service.seed
```

A fresh database should receive 140 bookings and 153 flights. The seed reports one rejected row, `WN1154`. Subsequent runs skip existing IDs, so re-seeding preserves inventory used by confirmations. For a disposable local Postgres database, create the Supabase roles and apply the same migrations, set the usual `PG*` connection settings, and run `python -m service.seed --psql`.

### Reset after a demo

Stop the service and wait for it to exit. Generate the reset transaction from the original seed CSVs, then paste and run it in the Supabase SQL Editor.

```powershell
$resetSql = python -B -m service.reset_rebooking_data
if ($LASTEXITCODE -ne 0) { throw 'Reset SQL generation failed.' }
$resetSql | Set-Clipboard
```

The transaction deletes rebookings, booking decisions, and generated suggestions for the seeded booking IDs. It restores both seat counts for seeded flights from the CSV and reports how many rows it changed. It aborts if baseline rows are missing or a rebooking connects a seeded booking to a non-seeded flight or the reverse.

## Run the service

```powershell
.\.venv\Scripts\python.exe -m uvicorn service.main:app --host 127.0.0.1 --port 8000
```

Open the local page and select **Generate suggestions**. You can also queue generation from a second PowerShell window:

```powershell
Start-Process 'http://127.0.0.1:8000/'
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/suggestions/generate'
```

Generation validates and ranks flights in code, sends the ranked candidates to OpenRouter, and stores the validated response and its reason. The model receives seat allocations, arrival times, schedule, and weather flags. Bookings with no rule-compliant options store a reason and clause. Each rejection log includes the booking ID, flight when applicable, and the failed clause.

After a successful write to `rebooking_suggestions`, the service logs `OpenRouter suggestion stored` with the booking ID and the saved `model_id` and `model_reason`. Both values come from the accepted OpenRouter response. The waiting bookings API returns them under `suggestion`.

If both OpenRouter attempts fail, the booking displays an error. **Retry** queues that booking, and **Retry failed suggestions** queues all failures. A failed attempt saves no suggestion, and retries skip valid stored suggestions. A genuine `no_option_found` decision with no model call stores null model fields.

The service logs `Suggestion generation finished` with queued and saved counts and elapsed seconds. The initial generation processes bookings sequentially, so model latency and provider limits affect how far ahead to run it.

```text
Rejected booking=BKG-TEST flight=WN1000 clause=2.4 reason=flight departs before the earliest acceptable departure
```

The header shows the configured request date. Use the actual customer request date when processing requests. Clause 2.5 routes requests made after November 23, 2026 to Revenue Management.

Review a booking to choose an option and confirm. Split options require the child and guardian check. Confirm records the selection through the existing RPC, which rechecks and reduces available local inventory in one transaction. The service revalidates stored options against those current seat counts and queues replacements for stale suggestions. Flight booking takes place in Southwest’s systems.

For `no_option_found`, Confirm saves one outcome in `booking_decisions` and removes the booking from the queue. Out-of-scope requests record `revenue_management` with the applicable clause. In-scope seating problems with no eligible split record `customer_decision_needed`.

When a customer requires adjacent seats and no flight can seat the whole party together, qualifying two-flight splits rank first, with the largest adjacent group including the lead. For four-person parties this is a 3+1 split. Split seating on one flight follows as an alternative. The agent must check the customer consent and guardian box before confirming either option. Confirmation records the consent in the booking note. The acceptance criteria's split rule is recorded in [DECISIONS.md](DECISIONS.md#seating-tier-ranking).

### Live party-of-four diagnostic

Run this read-only check from the repository root to inspect live Supabase inventory for all four-person bookings.

```powershell
python -B -m service.audit_families
python -B -m service.audit_families --all
```

`exactly_3` lists flights with a maximum adjacent block of three after route, date, status and arrival checks. `inventory_3+1` lists two-flight pairs with three adjacent seats for the lead group and at least one seat on another flight. `permitted_3+1` lists the pairs the service ranked for review, subject to customer consent at confirmation.
The `--all` report counts statuses across the full inventory and checks candidate demo bookings for flight overlap with [tier 3 options](DECISIONS.md#seating-tier-ranking).

### Existing single-booking API

```powershell
$api = 'http://127.0.0.1:8000/api/bookings/BKG-10072'
$request = @{ request_date = '2026-11-18' }
Invoke-RestMethod -Method Post -Uri "$api/options" -ContentType 'application/json' -Body ($request | ConvertTo-Json)
```

The Confirm endpoint takes the same search parameters and the selected `option_id`. An optional `agent_note` is appended to the required documentation. An HTTP 409 response includes refreshed results when inventory changes, the database rejects the selected allocation, or the booking was already confirmed. A booking that no longer exists returns HTTP 404. The request date represents the date of the customer's request. The confirmation record stores the database confirmation timestamp separately.

When a party needs multiple flights, enter the verified sizes of groups that must travel together. For example, `2, 2` can represent two verified child-and-guardian pairs. The group sizes must account for the full booking. The service uses the note “Happy to split if needed” as consent and can also accept consent recorded by the agent.

For non-waiver bookings, the response applies the [Section 4.1 fare table](DECISIONS.md#section-41-fare-table-for-non-waiver-bookings) and shows a positive fare difference based on the open per-seat fare and the original fare per person. Agents review the details of standard refunds and fees.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q -rs service/tests
```

The `-rs` option prints the reason for each skipped test. The two dataset tests skip with `data/*.csv missing` until the CSVs are in `data/`. The PostgreSQL tests skip unless `STORM_TEST_POSTGRES=1` is set.

To include the concurrency, rollback, and split-consent tests, point `PG*` at a disposable PostgreSQL database with migrations 001 through 004 installed and `psql` on PATH. For plain PostgreSQL, run `CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role BYPASSRLS;` before the migrations.

```powershell
$env:STORM_TEST_POSTGRES = '1'
.\.venv\Scripts\python.exe -m pytest -q service/tests
Remove-Item Env:STORM_TEST_POSTGRES
```

## How this was built

See [BUILD_PROMPTS.md](BUILD_PROMPTS.md) for the prompts that turned REBOOKING_SPEC.md into this service, in order.

- Minutes readout Google Doc link · [Add link]
- Family-of-four confirmation screenshot labelled `split_party_confirm` · [Add screenshot]
- Key instruction given to Claude Code · “[Add exact quote]”
- Change made to or rejected from the output · [Add one or two lines]
