# SPEC: Storm Rebooking Assistant (Denver, November 2026)

## Purpose

An AI assistant that helps contact center agents rebook customers whose flights were cancelled by the Denver snowstorm. It targets the steps the readout found slowest: finding open flights (5.4 min, 38% of step time), the waiver check (3.0 min; 4.6 when not eligible), reseating and splitting parties (split-party calls average 22.4 min, 8.8 on hold) and documentation (1.8 min).

## Sources of truth

| Source | Governs |
| --- | --- |
| Storm Travel Waiver Fare Rules Bulletin (Denver, November 2026), issued 15 Nov 2026 | Every eligibility, travel window, fare and documentation rule. Clause numbers below refer to it. |
| Readout: Denver storm rebooking time breakdown (call logs CL-001 to CL-060, interview INT-ROSALIND-01) | Which steps the assistant must speed up, and how agents work today. |

Where the readout and the bulletin disagree, the bulletin wins.

## Decisions

1. **The assistant only suggests.** It never books, holds seats, moves other passengers or confirms anything. A rebooking exists only when the agent presses Confirm; that action is the record.
2. **Family split rule.** When no usable flight seats the whole party, the assistant may propose splits under clause 3.5, keeping each child with a parent or guardian. It returns all valid options in rank order, and the customer chooses.

## Necessary Conditions

The assistant may suggest a flight only when every condition below holds. If any fails, it suggests nothing for that flight.

### Booking is in scope

- The original flight was cancelled between 15 and 18 Nov 2026 inclusive, from or to an affected station: DEN, MDW, LAS, PHX, BWI, HOU, DAL, LAX, OAK, SAN, STL, MCO, BNA, SMF (1.1, 1.2).
- The request is made on or before 23 Nov 2026 (2.5).

### Eligibility comes from the flag

- Eligibility is read from `waiver_eligible` in `cancelled_bookings_denver_storm.csv` and nothing else (1.3). The assistant never re-assesses it (1.4).
- `waiver_eligible = true`: Section 3 fare treatment applies.
- `waiver_eligible = false`: Section 4 applies, whatever the route or date (1.3).

### Candidate flight is usable

Checked against `flight_seat_availability.csv` for every flight suggested, including each flight in a split:

- Same origin and destination airport pair as the original booking (2.2).
- `flight_status` is `scheduled` or `delayed`, never `cancelled` (2.3).
- `departure_datetime` is at or after the booking's `earliest_acceptable_departure` (2.4).
- Eligible bookings only: departs between 18 and 23 Nov 2026 inclusive (2.1). Non-covered bookings must meet 2.2 to 2.4 (4.3); the bulletin does not apply the 2.1 window to them.
- Enough open seats for the party, or for each group of a split.
- When the data does not show who is a child, or no safe split fits the open seats, the assistant flags it and the agent asks the customer.

### Fare treatment is applied correctly

| `waiver_eligible` | Fare difference | Fees | Documentation line |
| --- | --- | --- | --- |
| true | None, in either direction (3.1); `fare_paid_usd` carries over in USD (3.2); `fare_class_open` need not match `fare_class` and the original class's benefits are kept (3.3) | No change or same-day change fees (3.4) | `STORM WAIVER DEN NOV26` + original confirmation number; on each flight for a split (3.6) |
| false | Collected if the open fare on the new flight is higher, per the 4.1 table for the original `fare_class` | Per the original fare class | Not recorded (4.4) |

#### Section 4.1 fare table for non-waiver bookings

| Original fare class | Changes | Fare difference | Refund treatment |
| --- | --- | --- | --- |
| Wanna Get Away | Permitted | Collected if the open fare on the new flight is higher | Refund of unused value per standard fare rules |
| Wanna Get Away Plus | Permitted | Collected if the open fare on the new flight is higher | Refund of unused value per standard fare rules |
| Anytime | Permitted | Collected if the open fare on the new flight is higher | Refundable per standard rules |
| Business Select | Permitted | Collected if the open fare on the new flight is higher | Refundable per standard rules |

Section 3's no-fare-difference and no-change-fee provisions apply only to waiver-eligible bookings. Flag standard refund and fee details for agent review because the bulletin does not specify them.

Loyalty tier does not change fare treatment for either group (4.2).

### Out-of-scope requests go to Revenue Management

Alternate-airport requests (2.2), travel outside the 2.1 window, requests after 23 Nov 2026 (2.5), and non-covered requests outside 2.2 to 2.4 (4.3) are not processed by agents. The assistant makes no suggestion; it tells the agent to route the request to Revenue Management for manual review.

“First flight out any routing” is a preference. Show options for the original airport pair and flag the note with “If the customer asks for a different airport, route to Revenue Management (bulletin 2.2, 2.5).” Suppress suggestions and route to Revenue Management for an airport change only when the request explicitly asks for one.

## Role of the AI assistant to give to the Agent

The assistant works beside the agent on one cancelled booking at a time. Its output is suggestions and drafts; the agent decides and confirms.

### What it does

1. **Reads the booking once.** Shows party size, origin, destination, `fare_class`, `fare_paid_usd`, `earliest_acceptable_departure` and the `waiver_eligible` flag on one screen, so the agent does not switch to the fare screen to find them.
2. **Searches across flights at once.** Ranks usable options by seating tier: the whole party together on one flight, split seating on one flight, then split flights only when no single flight can seat the party. Within each tier, rank by earliest arrival, scheduled before delayed, then no weather risk before weather risk. For split flights, use the last group's arrival and treat the option as delayed or at weather risk if any flight is. Return every valid option with its open and adjacent seats. The agent view shows the first three with a “Show more” control.
3. **States the fare ruling with its clause.** For eligible bookings: "No fare difference; fare carries over (3.1, 3.2)." For non-covered bookings: the 4.1 rule for the original fare class. The agent no longer re-reads the bulletin to quote it.
4. **Proposes splits.** Shows the valid split options side by side under the family split rule, so the agent can offer the customer the choice.
5. **Drafts the booking note.** Old flight, new flight, time of rebooking, waiver used or not, the 3.6 line where it applies, and for a split, each booking's number in the other's note. The agent edits and saves it.
6. **Flags routing.** Tells the agent when a request must go to Revenue Management, and why, with the clause.

### What it never does

- Books, holds, confirms or cancels anything. Only the agent's Confirm records a rebooking.
- Moves other passengers' seats or promises seat changes.
- Picks a split option for the customer.
- Re-assesses or overrides `waiver_eligible`.
- Suggests a flight that fails any Necessary Condition, even if seats are open (2.4).
- Promises refunds, vouchers or exceptions. Disputes and exceptions stay with the agent, the floor lead or the supervisor.
- Speaks to the customer. The agent tells the customer the outcome.

## Open questions

- **Split when a together option exists later.** Clause 3.5 allows a split "when inventory does not allow the party to travel together". In the interview, a later flight seated the family together but they declined it. Does that count as inventory not allowing it? Revenue Management should confirm.
- **Lead approval for splits.** Today a floor lead approves splits. Should splits that meet 3.5 still need a lead?
- **Seat-count field.** The bulletin names `fare_class_open` but no field for open or adjacent seat counts. The assistant needs one.
- **Onward connections.** Agents check connection times today, but the bulletin is silent and the call logs carry no connection flag.
