# Implementation decisions (not part of ZERO's SPEC.md)

The four passages below are copied verbatim from the additions to `REBOOKING_SPEC.md` in commit `a9deb57`. The rationale and implementation references record the application decisions alongside those passages.

## Family split rule

2. **Family split rule.** When no usable flight seats the whole party, the assistant may propose splits under clause 3.5, keeping each child with a parent or guardian. It returns all valid options in rank order, and the customer chooses.

The acceptance criteria require explicit passenger allocations for splits and leave confirmation to the agent after customer consent and guardian verification.

Implemented in [service/ranking.py:270](service/ranking.py#L270), [service/ranking.py:298](service/ranking.py#L298), [service/ranking.py:342](service/ranking.py#L342) and [service/main.py:163](service/main.py#L163).

## Non-waiver fare treatment

#### Section 4.1 fare table for non-waiver bookings

| Original fare class | Changes | Fare difference | Refund treatment |
| --- | --- | --- | --- |
| Wanna Get Away | Permitted | Collected if the open fare on the new flight is higher | Refund of unused value per standard fare rules |
| Wanna Get Away Plus | Permitted | Collected if the open fare on the new flight is higher | Refund of unused value per standard fare rules |
| Anytime | Permitted | Collected if the open fare on the new flight is higher | Refundable per standard rules |
| Business Select | Permitted | Collected if the open fare on the new flight is higher | Refundable per standard rules |

Section 3's no-fare-difference and no-change-fee provisions apply only to waiver-eligible bookings. Flag standard refund and fee details for agent review because the bulletin does not specify them.

Bulletin 4.1 supplies the fare-class table for non-covered bookings. The implementation collects a positive fare difference and flags standard refund and fee details for agent review.

Implemented in [service/ranking.py:13](service/ranking.py#L13) and [service/ranking.py:108](service/ranking.py#L108).

## First flight out any routing

“First flight out any routing” is a preference. Show options for the original airport pair and flag the note with “If the customer asks for a different airport, route to Revenue Management (bulletin 2.2, 2.5).” Suppress suggestions and route to Revenue Management for an airport change only when the request explicitly asks for one.

This interpretation keeps the note as a preference while enforcing bulletin 2.2 and 2.5 when the request explicitly changes an airport.

Implemented in [service/ranking.py:24](service/ranking.py#L24), [service/ranking.py:45](service/ranking.py#L45) and [service/ranking.py:226](service/ranking.py#L226).

## Seating-tier ranking

2. **Searches across flights at once.** Ranks usable options by seating tier: the whole party together on one flight, split seating on one flight, then split flights only when no single flight can seat the party. Within each tier, rank by earliest arrival, scheduled before delayed, then no weather risk before weather risk. For split flights, use the last group's arrival and treat the option as delayed or at weather risk if any flight is. Return every valid option with its open and adjacent seats. The agent view shows the first three with a “Show more” control.

The acceptance criteria's split rule requires the party-of-four case to show three seated together including the lead and the fourth passenger on a second acceptable flight. When the customer requires sitting together and no flight seats all four adjacent, the implemented ranking puts a 3+1 split above all four on one flight with scattered seats because the acceptance criteria require the 3+1 case. This exception supplements the historical ranking passage copied above. Customer consent and guardian verification are required before confirming either split option.

Implemented in [service/ranking.py:173](service/ranking.py#L173), [service/ranking.py:298](service/ranking.py#L298) and [service/ranking.py:342](service/ranking.py#L342). The first three options and Show more are rendered in [service/web/agent.js:234](service/web/agent.js#L234).
