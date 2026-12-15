import logging
import re
from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
from itertools import combinations

WAIVER_START = date(2026, 11, 18)
WAIVER_END = date(2026, 11, 23)
AFFECTED = set("DEN MDW LAS PHX BWI HOU DAL LAX OAK SAN STL MCO BNA SMF".split())
FRIDAY = datetime(2026, 11, 20)
SEAT_MAP = "Seat map check needed"
ROUTING_PREFERENCE = "If the customer asks for a different airport, route to Revenue Management (bulletin 2.2, 2.5)."
SECTION_41_REFUNDS = {
    "Wanna Get Away": "Refund of unused value per standard fare rules.",
    "Wanna Get Away Plus": "Refund of unused value per standard fare rules.",
    "Anytime": "Refundable per standard rules.",
    "Business Select": "Refundable per standard rules.",
}
STANDARD_FARE_REVIEW = "Review refund and fee details under the standard fare rules (4.1)."
GUARDIAN_CHECK = "Customer agreed to split; each child travels with a parent or guardian, 3.5."
log = logging.getLogger(__name__)


def booking_flags(booking, note):
    flags = []
    if "first flight out any routing" in note:
        flags.append(ROUTING_PREFERENCE)
    if booking["onward_connection_flight_no"] or "no overnight connection" in note or "bags tagged to" in note:
        flags.append("Review onward connections or bag routing. Onward flight inventory is unavailable.")
    if booking["needs_wheelchair_assist"] or "wheelchair" in note:
        flags.append("Arrange wheelchair assistance.")
    if booking["travels_with_infant"] or "lap infant" in note:
        flags.append("Verify whether the lap infant is counted in party_size.")
    if "aisle seat" in note or "needs two rows" in note:
        flags.append(SEAT_MAP)
    if re.search(r"(?:before|until) friday", note):
        friday_limit = FRIDAY.replace(hour=12) if "midday" in note else FRIDAY
        if datetime.fromisoformat(booking["earliest_acceptable_departure"]) < friday_limit:
            flags.append("Verify the Friday departure restriction. The recorded earliest departure does not enforce it.")
    if "rebooked under own fare" in note:
        flags.append("Verify the previous self-rebooking noted by the agent.")
    return flags


def flight_rejections(booking, flight, requested_departure_date=None, arrival_limit=None, seats=1):
    departure = datetime.fromisoformat(flight["departure_datetime"])
    arrival = datetime.fromisoformat(flight["arrival_datetime"])
    checks = (
        (flight["origin_airport"] == booking["origin_airport"]
         and flight["destination_airport"] == booking["destination_airport"], "2.2", "airport pair differs"),
        (flight["flight_status"] in {"scheduled", "delayed"}, "2.3", "flight is not scheduled or delayed"),
        (departure >= datetime.fromisoformat(booking["earliest_acceptable_departure"]),
         "2.4", "flight departs before the earliest acceptable departure"),
        (not booking["waiver_eligible"] or WAIVER_START <= departure.date() <= WAIVER_END,
         "2.1", "flight departs outside the waiver travel window"),
        (requested_departure_date is None or departure.date() == requested_departure_date,
         "2.4", "flight departs on a different date than requested"),
        (arrival_limit is None or arrival < datetime.combine(departure.date(), arrival_limit),
         "customer request", "flight misses the local arrival cutoff"),
        (0 < seats <= flight["open_seats_total"], "3.5", "flight has fewer open seats than assigned passengers"),
    )
    return [(clause, reason) for passed, clause, reason in checks if not passed]


def log_rejections(booking_id, rejections, flight_no=None):
    for clause, reason in rejections:
        log.warning("Rejected booking=%s flight=%s clause=%s reason=%s", booking_id, flight_no or "-", clause, reason)


def provisional_splits(flights, party):
    """Propose two-flight seat counts for the agent to verify with the customer."""
    for first, second in combinations(flights, 2):
        minimum = max(1, party - second["open_seats_total"])
        maximum = min(party - 1, first["open_seats_total"])
        for first_count in range(minimum, maximum + 1):
            yield [(first, first_count), (second, party - first_count)]


def split_options(flights, groups):
    """Enumerate unique seat allocations while keeping each verified group intact."""
    capacities = [flight["open_seats_total"] for flight in flights]
    seats = [0] * len(flights)
    allocations = set()

    def assign(group_index, first_index):
        if group_index == len(groups):
            allocations.add(tuple((index, count) for index, count in enumerate(seats) if count))
            return
        size = groups[group_index]
        next_is_same = group_index + 1 < len(groups) and groups[group_index + 1] == size
        for index in range(first_index, len(flights)):
            if seats[index] + size <= capacities[index]:
                seats[index] += size
                assign(group_index + 1, index if next_is_same else 0)
                seats[index] -= size

    assign(0, 0)
    return [
        [(flights[index], count) for index, count in allocation]
        for allocation in sorted(allocations) if len(allocation) > 1
    ]


def usd(amount):
    return str(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def fare_treatment(booking, allocation):
    paid = Decimal(str(booking["fare_paid_usd"]))
    if booking["waiver_eligible"]:
        return {
            "summary": "No fare difference; fare carries over (3.1, 3.2).",
            "carried_over_usd": usd(paid), "change_fee_usd": "0.00",
            "fee_rule": "No change or same-day change fees (3.4).",
        }
    original_per_person = paid / booking["party_size"]
    difference = sum(
        max(Decimal("0"), Decimal(str(flight["base_fare_usd"])) - original_per_person) * count
        for flight, count in allocation
    )
    fare_class = booking["fare_class"]
    refund_rule = SECTION_41_REFUNDS.get(fare_class)
    fare = {
        "summary": (
            f"Change permitted for {fare_class}. Collect the difference only when the open fare is higher (4.1)."
            if refund_rule else f"Verify change eligibility for {fare_class} under Section 4.1."
        ),
        "fee_rule": "Verify applicable change fees under the standard fare rules.",
        "refund_rule": refund_rule or "Verify refund treatment for the original fare class.",
        "assumption": "Base fare is per seat. Original fare per person is fare_paid_usd / party_size.",
    }
    if usd(difference) != "0.00":
        fare["fare_difference_usd"] = usd(difference)
    return fare


def make_option(booking, tier, allocation, flags, lead_flight=None):
    segments = []
    seating = []
    lead_flight = lead_flight or max(allocation, key=lambda leg: leg[1])[0]["flight_no"]
    for flight, count in allocation:
        together = flight["open_seats_adjacent_max"] >= count
        check = "" if together else f"; {SEAT_MAP.lower()}"
        seating.append(f"{count} {'together ' if together else 'with split seating '}on {flight['flight_no']}{check}")
        segments.append({
            **{field: flight[field] for field in (
                "flight_no", "departure_datetime", "arrival_datetime", "open_seats_total",
                "open_seats_adjacent_max", "flight_status", "weather_risk_flag", "fare_class_open",
            )},
            "seats": count,
            "use_adjacent": together,
            "adjacent_seats": min(count, flight["open_seats_adjacent_max"]),
            "includes_lead": flight["flight_no"] == lead_flight,
        })
    review = list(flags)
    if any(not segment["use_adjacent"] for segment in segments) and SEAT_MAP not in review:
        review.append(SEAT_MAP)
    if not booking["waiver_eligible"]:
        review.append(STANDARD_FARE_REVIEW)
    if tier > 1:
        review.append(GUARDIAN_CHECK)
    return {
        "option_id": "|".join(
            f"{segment['flight_no']}:{segment['seats']}:{int(segment['use_adjacent'])}" for segment in segments
        ),
        "seating_tier": tier, "flights": segments, "proposed_seating": " / ".join(seating),
        "fare": fare_treatment(booking, allocation),
        "weather_risk_flag": any(segment["weather_risk_flag"] for segment in segments),
        "exceptions": review,
    }


def rank_key(option):
    return (
        option["seating_tier"],
        max(datetime.fromisoformat(flight["arrival_datetime"]) for flight in option["flights"]),
        any(flight["flight_status"] == "delayed" for flight in option["flights"]),
        option["weather_risk_flag"],
        option["option_id"],
    )


def allocation_rejections(booking, tier, allocation, requested_date=None, arrival_limit=None):
    flight_ids = {flight["flight_no"] for flight, _ in allocation}
    rejections = [
        (clause, reason, flight["flight_no"])
        for flight, count in allocation
        for clause, reason in flight_rejections(booking, flight, requested_date, arrival_limit, count)
    ]
    if len(flight_ids) != len(allocation) or sum(count for _, count in allocation) != booking["party_size"]:
        rejections.append(("3.5", "allocation must seat the full party without repeated flights", None))
    if len(allocation) == 1:
        flight, count = allocation[0]
        expected_tier = 1 if flight["open_seats_adjacent_max"] >= count else 2
        if tier != expected_tier:
            rejections.append(("3.5", "seating tier disagrees with adjacent capacity", flight["flight_no"]))
    elif len(allocation) < 2 or tier != 3:
        rejections.append(("3.5", "separate flights require a tier 3 allocation", None))
    return rejections


def suggest(booking, flights, request, *, audit=True):
    note = (booking["agent_note"] or "").lower()
    flags = booking_flags(booking, note)
    result = {
        "booking_id": booking["booking_id"], "options": [], "exceptions": flags,
        "booking": {field: booking[field] for field in (
            "party_size", "origin_airport", "destination_airport", "fare_class", "fare_paid_usd",
            "earliest_acceptable_departure", "waiver_eligible", "cancelled_flight_no", "agent_note",
        )},
    }

    def reject(clause, reason, flight_no=None):
        if audit:
            log_rejections(booking["booking_id"], [(clause, reason)], flight_no)

    def no_options(reason, clause, routing="Agent"):
        reject(clause, reason)
        return {**result, "reason": reason, "clause": clause, "routing": routing}

    def outside_request(reason, clause):
        if not booking["waiver_eligible"]:
            clause += ", 4.3"
        return no_options(reason, clause, "Revenue Management")

    if any(request.get(field) not in (None, booking[field]) for field in ("origin_airport", "destination_airport")):
        return outside_request("The request specifies a different airport (2.2, 2.5).", "2.2, 2.5")
    if request["request_date"] > WAIVER_END:
        return no_options("Request is after 23 November 2026 (2.5).", "2.5", "Revenue Management")
    cancelled = datetime.fromisoformat(booking["cancellation_time"]).date()
    if not (
        date(2026, 11, 15) <= cancelled <= WAIVER_START
        and AFFECTED.intersection((booking["origin_airport"], booking["destination_airport"]))
    ):
        return no_options("Cancellation is outside the storm scope (1.1, 1.2).", "1.1, 1.2", "Revenue Management")
    requested_date = request.get("requested_departure_date")
    earliest = datetime.fromisoformat(booking["earliest_acceptable_departure"]).date()
    if booking["waiver_eligible"] and (
        earliest > WAIVER_END or (requested_date and not WAIVER_START <= requested_date <= WAIVER_END)
    ):
        return no_options("Requested travel is outside the waiver departure window (2.1).", "2.1", "Revenue Management")
    if requested_date and requested_date < earliest:
        return outside_request("Requested date precedes the earliest acceptable departure (2.4).", "2.4")

    arrival_limit = time(21) if "land before 9pm local" in note else None
    candidates = []
    rejected_clauses = set()
    meets_route_and_schedule = False
    sold_out = False
    for flight in sorted(flights, key=lambda flight: flight["flight_no"]):
        rejections = flight_rejections(booking, flight, requested_date, arrival_limit)
        clauses = {clause for clause, _ in rejections}
        if not clauses.intersection({"2.2", "2.3", "2.4"}):
            meets_route_and_schedule = True
        if clauses == {"3.5"}:
            sold_out = True
        if rejections:
            for clause, reason in rejections:
                reject(clause, reason, flight["flight_no"])
            rejected_clauses.update(clauses)
        else:
            candidates.append(flight)
    if not booking["waiver_eligible"] and not meets_route_and_schedule:
        clauses = sorted(rejected_clauses.intersection({"2.2", "2.3", "2.4"}))
        return outside_request("No flight meets the original route and schedule requirements.", ", ".join(clauses) or "2.2")

    if not candidates and sold_out:
        return no_options("All eligible flights are sold out. Ask the customer about other travel arrangements.", "3.5")

    party = booking["party_size"]
    whole_party = [flight for flight in candidates if flight["open_seats_total"] >= party]
    for flight in candidates:
        if flight["open_seats_total"] < party:
            reject("3.5", "flight cannot seat the full party", flight["flight_no"])
    must_sit_together = "must sit together" in note

    def add_option(tier, allocation):
        rejections = allocation_rejections(booking, tier, allocation, requested_date, arrival_limit)
        lead_flight = None
        if tier == 3 and request.get("provisional_splits"):
            largest = max(count for _, count in allocation)
            lead_flight = next((flight["flight_no"] for flight, count in allocation
                                if count == largest and flight["open_seats_adjacent_max"] >= count), None)
            if lead_flight is None:
                rejections.append(("3.5", "the largest split group has no adjacent block for the lead passenger", None))
        for clause, reason, flight_no in rejections:
            reject(clause, reason, flight_no)
        if not rejections:
            result["options"].append(make_option(booking, tier, allocation, flags, lead_flight))

    for flight in whole_party:
        together = flight["open_seats_adjacent_max"] >= party
        if together or not must_sit_together:
            add_option(1 if together else 2, [(flight, party)])
        else:
            reject("3.5", "customer requires adjacent seats for the full party", flight["flight_no"])

    if not result["options"]:
        if must_sit_together:
            if request.get("provisional_splits"):
                for allocation in provisional_splits(candidates, party):
                    if party != 4 or any(count == 3 for _, count in allocation):
                        add_option(3, allocation)
                for flight in whole_party:
                    add_option(2, [(flight, party)])
            if not result["options"]:
                if not request.get("provisional_splits"):
                    flags.append("Customer requires adjacent seating. No usable flight has an adjacent block for the party.")
                return no_options(
                    f"The customer asked to sit together. No eligible flight has {party} adjacent seats. "
                    "Ask the customer about other travel arrangements.", "3.5",
                )
        elif party == 1 or sum(flight["open_seats_total"] for flight in candidates) < party:
            reason = "No flight meets the route, schedule, and local time requirements." if not candidates else (
                "Usable flights do not have enough seats for the party."
            )
            clauses = (", ".join(sorted(rejected_clauses)) or "2.2") if not candidates else "3.5"
            return no_options(reason, clauses)
        else:
            if request.get("provisional_splits"):
                allocations = list(provisional_splits(candidates, party))
            else:
                groups = request.get("verified_group_sizes")
                if not groups:
                    flags.append("Ask the customer which travelers are children and verify parent or guardian groups before splitting.")
                    return no_options("No single flight has enough seats. Safe split groups are unverified.", "3.5")
                if party != sum(groups):
                    flags.append("Verified groups must account for all seats in the party.")
                    return no_options("Verified split group sizes do not match the booking.", "3.5")
                if not (request.get("split_consent") or "happy to split if needed" in note):
                    flags.append("Ask the customer whether they are willing to travel on separate flights.")
                    return no_options("No single flight has enough seats. Customer split consent is pending.", "3.5")
                allocations = split_options(candidates, sorted(groups, reverse=True))
            if not allocations:
                flags.append("Review split options with the customer. No placement keeps the verified groups intact.")
                return no_options("No safe split fits the available seats.", "3.5")
            for allocation in allocations:
                add_option(3, allocation)
            if not result["options"]:
                return no_options("No safe split fits the available seats.", "3.5")

    if must_sit_together and not any(option["seating_tier"] == 1 for option in result["options"]):
        # DECISIONS.md#seating-tier-ranking explains why the adjacent lead group ranks before tier 2.
        def preferred_split(option):
            lead = next(flight for flight in option["flights"] if flight["includes_lead"])
            return (option["seating_tier"] != 3, -lead["adjacent_seats"], rank_key(option))

        result["options"].sort(key=preferred_split)
    else:
        result["options"].sort(key=rank_key)
    best = result["options"][0]
    if "wants same fare class" in note and any(
        flight["fare_class_open"] != booking["fare_class"] for flight in best["flights"]
    ):
        warning = "Best option has a different open fare class. Review the customer's preference."
        flags.append(warning)
        best["exceptions"].append(warning)
    return result
