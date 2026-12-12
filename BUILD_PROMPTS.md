# How REBOOKING_SPEC.md became the code

This file records every prompt given to Claude Code to build `service/`, in the order they were given. To rebuild or change the service the same way, start a Claude Code session in this repo, with `REBOOKING_SPEC.md` at the root and the two CSVs in `data/`. Then give it the prompts below in order. If you only want to change one behaviour, change it in `REBOOKING_SPEC.md` first, then in the matching prompt.

## How the pieces fit

1. **`REBOOKING_SPEC.md`** decides what the assistant may do. It covers the bulletin's rules, and the decisions that the assistant only suggests and that the agent's Confirm records the rebooking.
2. **Prompt 1, the build prompt**, turns the spec into concrete rules. It names the real column names from the two CSVs, the seating tiers, the ranking, how each agent note is handled, the atomic Confirm, and the acceptance checks taken from the real data.
3. **Prompts 2 to 7** record the decisions and fixes made after Claude Code built a first version. Each one either settles a point where the spec and the build prompt disagreed, or fixes a defect that the review in prompt 4 found.

Where a later prompt changes an earlier one, the later one wins. For example, prompt 2 replaces "up to 3 ranked options" from prompt 1 with "all valid options, the top 3 shown, then Show more".

## Prompt 1: build

~~~~text
Build a rebooking service that suggests replacement flights to contact center agents for bookings cancelled by the Denver storm. REBOOKING_SPEC.md at the repo root is the source of truth for scope and the assistant's role; read it first. Where this prompt and REBOOKING_SPEC.md disagree, stop and ask me.

Build it as a Python FastAPI service in a `service/` folder.

## Data

Two CSVs, which I'll put in `data/`:

- `cancelled_bookings_denver_storm.csv`: 140 bookings, one row per booking. Key: `booking_id` (lead passenger names repeat across bookings, so never match on name).
- `flight_seat_availability.csv`: 154 flights departing 18 to 21 Nov 2026. Key: `flight_no`.

1. Create two Supabase tables, `bookings` and `flights`, with column names and types matching the CSV headers. Write a seed script that loads both files. Add a third table, `rebookings`, for confirmed rebookings.
2. Read credentials from `.env`, using the names in `.env.example`. Never hard-code or commit keys.
3. On load, reject any row missing a field the rules need, and report it. The last flights row (`WN1154`) is truncated and must be rejected; nothing else should be.
4. Datetimes have no timezone. Treat every time as local to its airport.

## Hard rules (a flight that fails any of these is never suggested)

- Same `origin_airport` and `destination_airport` as the booking (bulletin 2.2). Agent notes saying "First flight out any routing" don't override this; flag them for review instead.
- `flight_status` is `scheduled` or `delayed`, never `cancelled` (2.3).
- `departure_datetime` is at or after `earliest_acceptable_departure` (2.4).
- For `waiver_eligible = true`: departs 18 to 23 Nov 2026 (2.1). Every flight in the file already meets this, but implement the check.
- `open_seats_total` is at least the number of seats the option puts on that flight.

## Seating

- **Together:** one flight where `open_seats_adjacent_max >= party_size`.
- **Split seating, same flight:** `open_seats_total >= party_size`, but the adjacent block is smaller. The file gives only the largest adjacent block, not the sizes of the others, so mark every split-seating option "seat map check needed".
- **Split flights:** under bulletin 3.5, only when no single flight seats the party. Each child must stay with a parent or guardian. The data doesn't say who is a child, apart from notes such as "Two children in party of 4" and the `travels_with_infant` flag. When that's unclear, propose no split, and flag the booking so the agent asks the customer.
- Only one flight in the file has an adjacent block of 4 or more (`WN1136`), so most "must sit together" parties of 3 or more will become exceptions. That's expected; don't loosen the rules to avoid it.

## Ranking (within the options that pass the hard rules)

1. Whole party together on one flight.
2. Whole party on one flight with split seating.
3. Split across flights; only if neither of the above exists.

Within each tier: earliest arrival first, then `scheduled` before `delayed`, then `weather_risk_flag = false` before `true`. Show the weather flag on every option.

## Fares (bulletin Sections 3 and 4)

- `waiver_eligible = true`: no fare difference either way, `fare_paid_usd` carries over, no change fees, and `fare_class_open` doesn't need to match `fare_class`.
- `waiver_eligible = false` (6 bookings): the original fare-class rules apply. Show a fare difference only if the new fare is higher. Assume `base_fare_usd` is per seat and the per-person original fare is `fare_paid_usd / party_size`, and state this assumption in the output.
- Loyalty tier never changes fare treatment (4.2).

## Agent notes and flags: apply or flag, never ignore

| Input | Handling |
| --- | --- |
| "Land before 9pm local" | Hard filter on `arrival_datetime` |
| "Will not fly / Cannot travel / Cannot leave before Friday", "Not before Friday midday" | Check `earliest_acceptable_departure` already enforces it; flag if not |
| `onward_connection_flight_no`, "No overnight connection", "Bags tagged to …" | Those flights aren't in the availability file, so connections can't be checked. Flag for review |
| `needs_wheelchair_assist`, "Wheelchair …" | Doesn't block a suggestion; flag so assistance is arranged |
| `travels_with_infant`, "Lap infant on booking" | Flag; whether `party_size` counts the infant is unknown |
| "Needs aisle seat", "Party of 5 needs two rows" | No seat-map data; flag "seat map check needed" |
| "Happy to split if needed" | Split-flight options allowed without asking first |
| "Funeral, time critical", "At the gate now", "Call back on mobile" | Show to the agent; they don't change the rules |
| "Wants same fare class" | Flag if the best option's `fare_class_open` differs |

## Agent workflow

- The service only suggests. A rebooking is recorded only when the agent presses Confirm on one option.
- Confirm must be atomic. In one transaction, check that `open_seats_total` still covers the seats needed and decrement it, then write the `rebookings` row. If seats ran out, reject the confirm and re-rank. This is what prevents double-booking. The Supabase Python client can't run a multi-statement transaction, so implement Confirm as a Postgres function and call it via RPC.
- After a confirm, reduce `open_seats_adjacent_max` conservatively: `min(old_adjacent, new_total)`. If the party used the adjacent block, set it to `max(0, old_adjacent - seats_taken)`. It's better to understate adjacency than to overstate it.
- For waiver bookings, Confirm writes the documentation line `STORM WAIVER DEN NOV26` plus the original booking reference on each rebooked flight (3.6). Don't write it for non-covered bookings (4.4). The file has no separate confirmation number, so use `booking_id`.

## Use of the OpenRouter model

Every eligibility, filtering, ranking and seat-count decision is deterministic code. Use an OpenRouter model whose ID ends in `:free`, read from `OPENROUTER_MODEL` in `.env` (add that name to `.env.example`). Use it only to turn agent notes into flags, and to write the one-line explanation shown with each option. If the model call fails, the service still returns options, without explanations.

## Output, per booking

`booking_id`, then up to 3 ranked options. Each option has: flight number(s), departure and arrival times, `open_seats_total`, `open_seats_adjacent_max`, the proposed seating (for example "2 + 2 on WN1092; seat map check needed"), the fare treatment, the weather flag, and the exceptions needing human review. Bookings with no valid option get a reason and a routing: Revenue Management for anything outside bulletin Section 2; otherwise the agent.

## Done when

- The seed loads 140 bookings and 153 flights, and reports `WN1154` as rejected.
- No suggested flight breaks a hard rule. Add tests for each rule.
- Spot checks:
  - BKG-10003 (party of 4, DEN-MCO, "must sit together") gets no "together" option and is flagged.
  - BKG-10072 ("Land before 9pm local", DEN-MCO) never gets the 17:45 departures, which arrive at 23:40.
  - Confirming the same last seats twice from two sessions fails the second time.
- A README explains how to run the seed, the service and the tests in PowerShell.

Work in small steps. Show me the table schema and the seed results before you build the ranking.
~~~~

## Prompt 2: answers to Claude Code's two questions

Claude Code paused before building. It pointed out that the spec says to show all valid options in earliest-first order, while the build prompt caps results at 3 and ranks by seating tier first. It also asked how to treat "First flight out any routing".

~~~~text
1. Use the prompt's ranking (together, then same-flight split seating, then split flights; within each, earliest arrival, then scheduled before delayed, then no weather risk). Do not cap results: return every valid option, ranked, and have the agent view show the top 3 with a "show more". Update REBOOKING_SPEC.md so "earliest first" reads as this ranking.
2. Treat "First flight out any routing" as a preference, not an alternate-airport request. Show same-airport options as normal and flag the note: "If the customer asks for a different airport, route to Revenue Management (bulletin 2.2, 2.5)." Only route to Revenue Management, with no suggestions, when the request itself is for a different airport.
~~~~

## Prompt 3: the fare table, secrets and hosted checks

~~~~text
1. Section 4.1 fare table (bulletin), for waiver_eligible = false:
   - Wanna Get Away: change permitted; fare difference collected if the open fare on the new flight is higher; refund of unused value per standard fare rules.
   - Wanna Get Away Plus: same as Wanna Get Away.
   - Anytime: change permitted; fare difference collected if higher; refundable per standard rules.
   - Business Select: same as Anytime.
   Section 3 (no fare difference, no change fees) does not apply to these bookings. Loyalty tier never changes treatment (4.2). Keep flagging "standard rules" refund and fee details for agent review, since the bulletin doesn't spell them out. Add this table to REBOOKING_SPEC.md.
2. I've added the Supabase secret key and OPENROUTER_MODEL to .env. Add the key's variable name to .env.example with no value. Use the secret key only server-side.
3. Run the seed against hosted Supabase and confirm 140 bookings, 153 flights, WN1154 rejected. Deploy the confirm function there, then run the two-session double-booking test against Supabase.
4. Run one live request that calls OpenRouter, and show me the returned explanation. Confirm the service still returns options when the model call fails.
5. Check that .env is gitignored and no key value appears in any tracked file, then commit and push. Show me git ls-files and the commit hash.
~~~~

The model used is `OPENROUTER_MODEL=google/gemma-4-26b-a4b-it:free`; the fallback is `nvidia/nemotron-3.5-lightning:free`.

## Prompt 4: review before changing anything

~~~~text
Review the rebooking service before I submit it. Do not change any files yet; report first and I'll decide what to fix.

Check against REBOOKING_SPEC.md and the bulletin rules it cites. For each finding give: file and line, what's wrong, a concrete failing case (input, then wrong result), and severity (blocker / should-fix / nit). If something is correct, say so in one line with the line that proves it. Don't pad.

1. service/migrations/002_confirm.sql
   - Is the seat check and decrement atomic under concurrency (conditional UPDATE ... WHERE open_seats_total >= n, or SELECT ... FOR UPDATE)? Could two sessions both succeed?
   - If no row is updated, does it abort without writing a rebookings row?
   - For split-flight confirms, are all flights decremented in the same transaction, or could one leg succeed and the other fail?
   - Is open_seats_adjacent_max reduced conservatively as the prompt specified?
2. service/ranking.py
   - Point to the line enforcing each hard rule: same origin/destination pair, flight_status not cancelled, departure >= earliest_acceptable_departure, 18-23 Nov window for waiver_eligible = true only, open_seats_total >= seats used, "Land before 9pm local" on arrival_datetime.
   - Is the tier order together > same-flight split seating > split flights, then earliest arrival, scheduled before delayed, weather_risk_flag false before true?
   - Can a split ever be proposed when a single flight seats the whole party?
   - Are datetimes compared as datetimes, not strings?
3. service/explanations.py
   - Confirm model output can never add, remove or reorder options or change eligibility.
   - Confirm a timeout, error or malformed response returns options without explanations. Is there a timeout set?
4. Secrets: service/main.py, service/database.py, service/web/*
   - Is SUPABASE_SECRET_KEY or OPENROUTER_API_KEY ever sent to the browser, logged, or included in an API response or error message?
5. Fares (Section 3 and 4.1)
   - waiver_eligible = true: no fare difference either way, no fees, STORM WAIVER DEN NOV26 line written on each rebooked flight.
   - waiver_eligible = false: difference only when higher, no documentation line.
6. service/tests/
   - For each test, does it assert the specific outcome (e.g. BKG-10003 has no "together" option; BKG-10072 never gets the 23:40 arrivals; the second concurrent confirm fails and seats are unchanged), or only a status code?
   - List any hard rule with no test.
7. Run the full test suite and show the output.

End with:
- The blockers, if any, in one list.
- A plain-language summary of each file in service/, two sentences each: what it does and why. I need to be able to explain this code myself.
~~~~

The review found one blocker, in the adjacency update after a split-seating confirm, plus several should-fix items. All of them are addressed in prompt 5.

## Prompt 5: fixes from the review

~~~~text
Apply these fixes, then rerun the full suite (including STORM_TEST_POSTGRES=1) and show output.

1. 002_confirm.sql: in the split-seating branch, set open_seats_adjacent_max = least(open_seats_total_after, greatest(0, open_seats_adjacent_max - seats)). Apply the same least(..., new total) cap in the adjacent branch. Add a test: 10 open / adjacent 3, party of 4 split-seated, then a party of 3 must not get a tier-1 "together" option.
2. main.py: map PT404 to 404 and PT422 to 409 with the refreshed options, not the 503 "Supabase is unavailable" handler. Add a test.
3. ranking.py: replace arrival.hour < 21 with a datetime comparison against 21:00 on the departure date, so a next-day arrival fails. Add a test with a 00:30 next-day arrival.
4. explanations.py: include the deterministic fare ruling in the prompt and instruct the model not to state fare amounts or fare-difference claims. Request JSON output (response_format if the model supports it) and strip ```json fences before json.loads. Add a test for a fenced reply.
5. Add tests for inclusive boundaries: departure exactly 2026-11-18T00:00 and 2026-11-23T23:59 accepted for waiver bookings, and a waiver booking whose earliest_acceptable_departure is after 23 Nov routed to Revenue Management.
6. CSVs: keep them out and make the dataset tests skip with an explicit "data/*.csv missing" message. Update the README.

Then commit. Do not push; I'll push from my machine.
~~~~

Claude Code also applied the 9pm fix to the database's own re-check, so the Python code and the database agree. That change was accepted.

## Prompt 6: keep model text from making fare claims

~~~~text
In explanations.py, drop any explanation containing "$", "fare", "refund", "fee" or "charge" (case-insensitive); keep the option. Add a test, commit to review-fixes.
~~~~

The final pattern after two refinements:

~~~~text
Change MONEY_TERMS to:
re.compile(r"\$|\b(air)?fares?\b|\brefund(s|ed|able)?\b|\bfees?\b|\bcharg(e|es|ed|ing)\b|\bcosts?\b|\bpric(e|es|ed|ing)\b", re.IGNORECASE)
Add "charged", "refundable", "airfare", "no extra cost" to the blocked cases in the test; keep "feel" and "discharge" allowed. Commit to review-fixes.
~~~~

## Prompt 7: verify against hosted Supabase and live OpenRouter

Before this prompt, run `service/migrations/001_schema.sql` and then `002_confirm.sql` in the Supabase SQL Editor, followed by `notify pgrst, 'reload schema';`.

~~~~text
Verify the service against hosted Supabase and live OpenRouter. I've run 001_schema.sql and 002_confirm.sql in the Supabase SQL Editor. .env has the Supabase URL, publishable key, SUPABASE_SECRET_KEY, OPENROUTER_API_KEY and OPENROUTER_MODEL. Never print key values; show only variable names.

1. Confirm hosted Supabase is reachable with a read of the bookings and flights tables (expect empty or seeded).
2. Run the seed against hosted Supabase. Report counts loaded and rows rejected; expect 140 bookings, 153 flights, WN1154 rejected. Run it a second time and confirm nothing is duplicated and no seat counts change.
3. Start the service and call /options for BKG-10003 and BKG-10072. Check the results match the local run (BKG-10003: no options plus the adjacent-seating flag; BKG-10072: no 23:40 arrivals). Show the returned explanations and say whether they came from the live model or were dropped or failed.
4. Concurrency on hosted: pick a flight with few open seats, then send two /confirm requests at the same time through the API for two different bookings that both need the last seats. Expect exactly one success, one 409 with refreshed options, no negative seats and one rebookings row. Show the before and after seat counts.
5. Undo the test confirm from step 4 so the data is back to its seeded state, or tell me exactly which rows changed if you can't.

Don't change code. If something fails, report the error and the likely cause, and stop.
~~~~

Follow-up, sent after OpenRouter returned 429:

~~~~text
The 429 is a free-model rate limit, not a code issue. Treat it as a pass of the fallback path (options returned without explanations).
1. Run the hosted concurrency test now (step 4), then the rollback (step 5). These don't depend on OpenRouter.
2. Then retry one /options call for BKG-10072. If it 429s again, wait 2 minutes and retry once. If it still fails, set OPENROUTER_MODEL=nvidia/nemotron-3.5-lightning:free for that run only, retry once, and report which model returned text and whether the money-term filter dropped anything. Restore my .env value afterwards.
Report the before and after seat counts for step 4.
~~~~

**Result:**
- **Seed:** loaded 140 bookings and 153 flights, rejected WN1154, and a second run changed nothing.
- **Options:** the hosted results matched the local run.
- **Concurrency:** one confirm got 201 and the other got 409; no seat count went negative.
- **Rollback:** the test confirm on WN1014 was undone with a guarded SQL block in the SQL Editor, so the data is back to its seeded state.
- **OpenRouter:** the live calls returned 429 (a free-tier limit) or timed out. The service still returned every option, without explanations, as designed.
