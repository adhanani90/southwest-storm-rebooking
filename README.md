# Denver storm rebooking

The FastAPI service suggests replacement flights and records a rebooking after an agent presses **Confirm**. The API returns every valid option in rank order. The agent view shows the first three and offers **Show more**. Departure and arrival times use the local clock at their respective airports.

## Setup in PowerShell

Run these commands from the repository root with Python 3.10 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r service/requirements.txt
.\.venv\Scripts\python.exe -m pip install pytest
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set `NEXT_PUBLIC_SUPABASE_URL` and `SUPABASE_SECRET_KEY` in `.env`. For a legacy service-role key, set `SUPABASE_SERVICE_ROLE_KEY` instead. The publishable key has no access to these tables or RPCs. Keep the server key in `.env` and out of the browser. [Supabase API keys](https://supabase.com/docs/guides/getting-started/api-keys)

Set `OPENROUTER_API_KEY` and choose an `OPENROUTER_MODEL` whose ID ends in `:free` to enable note flagging and one-line explanations. If configuration or the call fails, deterministic options and flags are still available. Model calls receive the agent note and option summaries. Keep separate passenger identifiers and contact details out of free-text notes.

In the Supabase SQL Editor, run [001_schema.sql](service/migrations/001_schema.sql) and then [002_confirm.sql](service/migrations/002_confirm.sql), once for a fresh project. The first migration creates the three tables and the seed RPC. The second creates the atomic Confirm RPC. Both functions are restricted to the server role. [Supabase database functions](https://supabase.com/docs/guides/database/functions)

## Seed

Place the two CSVs in `data/`. The script looks for the requested filenames first and accepts a single suffixed copy of each file if the canonical name is absent.
The CSVs are not committed. `.gitignore` excludes `data/*.csv` because the bookings file holds passenger names. Each copy of the repository needs its own files in `data/`. Without them, the two dataset tests skip with the reason `data/*.csv missing`.

```powershell
.\.venv\Scripts\python.exe -m service.seed --validate-only
.\.venv\Scripts\python.exe -m service.seed
```

A fresh database should receive 140 bookings and 153 flights. The seed reports one rejected row, `WN1154`. Subsequent runs skip existing IDs, so re-seeding preserves inventory used by confirmations. For a disposable local Postgres database, create the Supabase roles and apply the same migrations, set the usual `PG*` connection settings, and run `python -m service.seed --psql`.

## Run the service

```powershell
.\.venv\Scripts\python.exe -m uvicorn service.main:app --host 127.0.0.1 --port 8000
```

Open the [agent view](http://127.0.0.1:8000) or [API documentation](http://127.0.0.1:8000/docs). This build serves the agent view on loopback. Use `2026-11-18` as the request date to replay the supplied storm scenario. Supply the actual request date in agent use. Requests made after November 23, 2026 route to Revenue Management under clause 2.5.

```powershell
$api = 'http://127.0.0.1:8000/api/bookings/BKG-10072'
$request = @{ request_date = '2026-11-18' }
Invoke-RestMethod -Method Post -Uri "$api/options" -ContentType 'application/json' -Body ($request | ConvertTo-Json)
```

The Confirm endpoint takes the same search parameters and the selected `option_id`. An optional `agent_note` is appended to the required documentation. An HTTP 409 response includes refreshed results when inventory changes, the database rejects the selected allocation, or the booking was already confirmed. A booking that no longer exists returns HTTP 404. The request date represents the date of the customer's request. The confirmation record stores the database confirmation timestamp separately.

When a party needs multiple flights, enter the verified sizes of groups that must travel together. For example, `2, 2` can represent two verified child-and-guardian pairs. The group sizes must account for the full booking. The service uses the note “Happy to split if needed” as consent and can also accept consent recorded by the agent.

For non-waiver bookings, the response applies the [Section 4.1 fare table](REBOOKING_SPEC.md#section-41-fare-table-for-non-waiver-bookings) and shows a positive fare difference based on the open per-seat fare and the original fare per person. Agents review the details of standard refunds and fees.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q -rs service/tests
```

The `-rs` option prints the reason for each skipped test. The two dataset tests skip with `data/*.csv missing` until the CSVs are in `data/`. The PostgreSQL tests skip unless `STORM_TEST_POSTGRES=1` is set.

To include the two-session concurrency and rollback tests, point `PG*` at a disposable PostgreSQL database with both migrations installed and `psql` on PATH. For plain PostgreSQL, run `CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role BYPASSRLS;` before the migrations.

```powershell
$env:STORM_TEST_POSTGRES = '1'
.\.venv\Scripts\python.exe -m pytest -q service/tests
Remove-Item Env:STORM_TEST_POSTGRES
```

## How this was built

See [BUILD_PROMPTS.md](BUILD_PROMPTS.md) for the prompts that turned REBOOKING_SPEC.md into this service, in order.

## How this was built

See [BUILD_PROMPTS.md](BUILD_PROMPTS.md) for the prompts that turned REBOOKING_SPEC.md into this service, in order.
