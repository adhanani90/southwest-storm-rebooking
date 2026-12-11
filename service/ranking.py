import re
from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP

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


def eligible_flight(booking, flight, requested_departure_date, arrival_limit):
    departure = datetime.fromisoformat(flight["departure_datetime"])
    arrival = datetime.fromisoformat(flight["arrival_datetime"])
    return (
        flight["origin_airport"] == booking["origin_airport"]
        and flight["destination_airport"] == booking["destination_airport"]
        and flight["flight_status"] in {"scheduled", "delayed"}
        and departure >= datetime.fromisoformat(booking["earliest_acceptable_departure"])
        and (not booking["waiver_eligible"] or WAIVER_START <= departure.date() <= WAIVER_END)
        and (requested_departure_date is None or departure.date() == requested_departure_date)
        and (arrival_limit is None or arrival < datetime.combine(departure.date(), arrival_limit))
    )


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
            "summary": "No fare difference. The paid fare and original class benefits carry over (3.1–3.3).",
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


def make_option(booking, tier, allocation, flags):
    segments = []
    seating = []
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
        })
    review = list(flags)
    if any(not segment["use_adjacent"] for segment in segments) and SEAT_MAP not in review:
        review.append(SEAT_MAP)
    if not booking["waiver_eligible"]:
        review.append(STANDARD_FARE_REVIEW)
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


def suggest(booking, flights, request):
    note = (booking["agent_note"] or "").lower()
    flags = booking_flags(booking, note)
    result = {
        "booking_id": booking["booking_id"], "options": [], "exceptions": flags,
        "booking": {field: booking[field] for field in (
            "party_size", "origin_airport", "destination_airport", "fare_class", "fare_paid_usd",
            "earliest_acceptable_departure", "waiver_eligible", "cancelled_flight_no", "agent_note",
        )},
    }

    def no_options(reason, routing="Agent"):
        return {**result, "reason": reason, "routing": routing}

    if any(request.get(field) not in (None, booking[field]) for field in ("origin_airport", "destination_airport")):
        return no_options("The request specifies a different airport (2.2, 2.5).", "Revenue Management")
    if request["request_date"] > WAIVER_END:
        return no_options("Request is after 23 November 2026 (2.5).", "Revenue Management")
    cancelled = datetime.fromisoformat(booking["cancellation_time"]).date()
    if not (
        date(2026, 11, 15) <= cancelled <= WAIVER_START
        and AFFECTED.intersection((booking["origin_airport"], booking["destination_airport"]))
    ):
        return no_options("Cancellation is outside the storm scope (1.1, 1.2).", "Revenue Management")
    requested_date = request.get("requested_departure_date")
    earliest = datetime.fromisoformat(booking["earliest_acceptable_departure"]).date()
    if booking["waiver_eligible"] and (
        earliest > WAIVER_END or (requested_date and not WAIVER_START <= requested_date <= WAIVER_END)
    ):
        return no_options("Requested travel is outside the waiver departure window (2.1).", "Revenue Management")
    if requested_date and requested_date < earliest:
        return no_options("Requested date precedes the earliest acceptable departure (2.4).", "Revenue Management")

    arrival_limit = time(21) if "land before 9pm local" in note else None
    candidates = sorted(
        (flight for flight in flights if eligible_flight(booking, flight, requested_date, arrival_limit)),
        key=lambda flight: flight["flight_no"],
    )
    party = booking["party_size"]
    whole_party = [flight for flight in candidates if flight["open_seats_total"] >= party]
    must_sit_together = "must sit together" in note
    for flight in whole_party:
        together = flight["open_seats_adjacent_max"] >= party
        if together or not must_sit_together:
            result["options"].append(make_option(booking, 1 if together else 2, [(flight, party)], flags))

    if not result["options"]:
        if must_sit_together:
            flags.append("Customer requires adjacent seating. No usable flight has an adjacent block for the party.")
            return no_options("No flight can seat the whole party together.")
        if party == 1 or sum(flight["open_seats_total"] for flight in candidates) < party:
            reason = "No flight meets the route, schedule, and local time requirements." if not candidates else (
                "Usable flights do not have enough seats for the party."
            )
            return no_options(reason)
        groups = request.get("verified_group_sizes")
        if not groups:
            flags.append("Ask the customer which travelers are children and verify parent or guardian groups before splitting.")
            return no_options("No single flight has enough seats. Safe split groups are unverified.")
        if party != sum(groups):
            flags.append("Verified groups must account for all seats in the party.")
            return no_options("Verified split group sizes do not match the booking.")
        if not (request.get("split_consent") or "happy to split if needed" in note):
            flags.append("Ask the customer whether they are willing to travel on separate flights.")
            return no_options("No single flight has enough seats. Customer split consent is pending.")
        allocations = split_options([flight for flight in candidates if flight["open_seats_total"]], sorted(groups, reverse=True))
        if not allocations:
            flags.append("Review split options with the customer. No placement keeps the verified groups intact.")
            return no_options("No safe split fits the available seats.")
        result["options"] = [make_option(booking, 3, allocation, flags) for allocation in allocations]

    result["options"].sort(key=rank_key)
    best = result["options"][0]
    if "wants same fare class" in note and any(
        flight["fare_class_open"] != booking["fare_class"] for flight in best["flights"]
    ):
        warning = "Best option has a different open fare class. Review the customer's preference."
        flags.append(warning)
        best["exceptions"].append(warning)
    return result
