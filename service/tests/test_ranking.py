from datetime import date, datetime, timedelta

import pytest

from service.ranking import ROUTING_PREFERENCE, SEAT_MAP, suggest

REQUEST = {"request_date": date(2026, 11, 18)}
BOOKING = {
    "booking_id": "TEST", "party_size": 2, "cancelled_flight_no": "OLD", "origin_airport": "DEN",
    "destination_airport": "MCO", "cancellation_time": "2026-11-15T08:00:00",
    "earliest_acceptable_departure": "2026-11-18T10:00:00", "waiver_eligible": True,
    "fare_class": "Original", "fare_paid_usd": "400.00", "agent_note": None,
    "onward_connection_flight_no": None, "needs_wheelchair_assist": False, "travels_with_infant": False,
}
FLIGHT = {
    "flight_no": "A", "origin_airport": "DEN", "destination_airport": "MCO",
    "departure_datetime": "2026-11-18T10:00:00", "arrival_datetime": "2026-11-18T15:00:00",
    "flight_status": "scheduled", "open_seats_total": 2, "open_seats_adjacent_max": 2,
    "weather_risk_flag": False, "fare_class_open": "Economy", "base_fare_usd": "230.00",
}


@pytest.mark.parametrize("changed", [
    {"origin_airport": "MDW"},
    {"destination_airport": "LAS"},
    {"flight_status": "cancelled"},
    {"departure_datetime": "2026-11-18T09:59:59"},
    {"departure_datetime": "2026-11-24T10:00:00", "arrival_datetime": "2026-11-24T15:00:00"},
    {"departure_datetime": "2026-11-17T10:00:00", "arrival_datetime": "2026-11-17T15:00:00"},
    {"open_seats_total": 1, "open_seats_adjacent_max": 1},
])
def test_hard_flight_rules(changed):
    booking = {**BOOKING, "earliest_acceptable_departure": "2026-11-15T10:00:00"} if (
        changed.get("departure_datetime", "").startswith("2026-11-17")
    ) else BOOKING
    assert suggest(booking, [{**FLIGHT, **changed}], REQUEST)["options"] == []


@pytest.mark.parametrize("departure", ["2026-11-18T00:00:00", "2026-11-23T23:59:00"])
def test_waiver_departure_window_is_inclusive(departure):
    booking = {**BOOKING, "earliest_acceptable_departure": "2026-11-17T00:00:00"}
    arrival = (datetime.fromisoformat(departure) + timedelta(hours=5)).isoformat()
    flight = {**FLIGHT, "departure_datetime": departure, "arrival_datetime": arrival}
    options = suggest(booking, [flight], REQUEST)["options"]
    assert [option["flights"][0]["departure_datetime"] for option in options] == [departure]


def test_waiver_earliest_departure_after_window_routes_to_revenue_management():
    booking = {**BOOKING, "earliest_acceptable_departure": "2026-11-24T08:00:00"}
    flight = {**FLIGHT, "departure_datetime": "2026-11-24T09:00:00", "arrival_datetime": "2026-11-24T14:00:00"}
    response = suggest(booking, [flight], REQUEST)
    assert response["options"] == []
    assert response["routing"] == "Revenue Management"
    assert "(2.1)" in response["reason"]


def test_request_scope_and_alternate_airport():
    b = {**BOOKING, "agent_note": "First flight out any routing"}
    response = suggest(b, [FLIGHT], REQUEST)
    assert response["options"]
    assert ROUTING_PREFERENCE in response["exceptions"]
    for booking, request in [
        (b, {**REQUEST, "destination_airport": "SFB"}),
        (b, {**REQUEST, "request_date": date(2026, 11, 24)}),
        (b, {**REQUEST, "requested_departure_date": date(2026, 11, 24)}),
        ({**b, "cancellation_time": "2026-11-19T10:00:00"}, REQUEST),
        ({**b, "origin_airport": "JFK", "destination_airport": "BOS"}, REQUEST),
    ]:
        response = suggest(booking, [FLIGHT], request)
        assert response["options"] == []
        assert response["routing"] == "Revenue Management"


def test_seating_and_all_four_ordering_keys():
    flights = [
        {**FLIGHT, "flight_no": "split", "open_seats_adjacent_max": 1, "arrival_datetime": "2026-11-18T12:00:00"},
        {**FLIGHT, "flight_no": "later", "arrival_datetime": "2026-11-18T16:00:00"},
        {**FLIGHT, "flight_no": "delayed-safe", "flight_status": "delayed"},
        {**FLIGHT, "flight_no": "scheduled-risk", "weather_risk_flag": True},
        {**FLIGHT, "flight_no": "scheduled-safe"},
    ]
    options = suggest(BOOKING, flights, REQUEST)["options"]
    assert [option["flights"][0]["flight_no"] for option in options] == [
        "scheduled-safe", "scheduled-risk", "delayed-safe", "later", "split",
    ]
    assert SEAT_MAP in options[-1]["exceptions"]
    assert all(isinstance(option["weather_risk_flag"], bool) for option in options)
    assert not any(option["seating_tier"] == 3 for option in options)


def test_split_needs_verified_group_sizes_and_keeps_groups_intact():
    b = {**BOOKING, "party_size": 4, "agent_note": "Happy to split if needed"}
    flights = [
        {**FLIGHT, "flight_no": "A", "open_seats_total": 3},
        {**FLIGHT, "flight_no": "B"},
        {**FLIGHT, "flight_no": "C", "open_seats_total": 1, "open_seats_adjacent_max": 1},
        {**FLIGHT, "flight_no": "D", "flight_status": "cancelled", "open_seats_total": 6},
    ]
    without_groups = suggest(b, flights, REQUEST)
    assert not without_groups["options"]
    assert any("guardian" in flag for flag in without_groups["exceptions"])
    verified = {**REQUEST, "verified_group_sizes": [2, 2]}
    assert not suggest({**b, "agent_note": None}, flights, verified)["options"]
    options = suggest(b, flights, verified)["options"]
    assert len(options) == 1
    assert options[0]["seating_tier"] == 3
    assert [(segment["flight_no"], segment["seats"]) for segment in options[0]["flights"]] == [("A", 2), ("B", 2)]
    flights[0]["open_seats_total"] = 4
    assert [o["seating_tier"] for o in suggest(b, flights, verified)["options"]] == [2]


def test_nonwaiver_fare_and_departure_window():
    outside_window = {**FLIGHT, "departure_datetime": "2026-11-24T10:00:00",
                      "arrival_datetime": "2026-11-24T15:00:00"}
    b = {**BOOKING, "waiver_eligible": False, "agent_note": "Wants same fare class"}
    response = suggest(b, [outside_window], REQUEST)
    fare = response["options"][0]["fare"]
    assert fare["fare_difference_usd"] == "60.00"
    assert "fare_paid_usd / party_size" in fare["assumption"]
    assert any("different open fare class" in flag for flag in response["exceptions"])
    cheaper = suggest(b, [{**outside_window, "base_fare_usd": "100.00"}], REQUEST)["options"][0]
    assert "fare_difference_usd" not in cheaper["fare"]
    fare = suggest(BOOKING, [FLIGHT], REQUEST)["options"][0]["fare"]
    assert fare["change_fee_usd"] == "0.00"
    assert fare["carried_over_usd"] == "400.00"


@pytest.mark.parametrize(("fare_class", "refund_rule"), [
    ("Wanna Get Away", "Refund of unused value per standard fare rules."),
    ("Wanna Get Away Plus", "Refund of unused value per standard fare rules."),
    ("Anytime", "Refundable per standard rules."),
    ("Business Select", "Refundable per standard rules."),
])
def test_section_41_fare_table(fare_class, refund_rule):
    booking = {**BOOKING, "fare_class": fare_class, "waiver_eligible": False, "loyalty_tier": "None"}
    option = suggest(booking, [FLIGHT], REQUEST)["options"][0]
    fare = option["fare"]
    assert fare_class in fare["summary"] and "Change permitted" in fare["summary"]
    assert fare["fare_difference_usd"] == "60.00"
    assert fare["refund_rule"] == refund_rule
    assert "change_fee_usd" not in fare
    assert any("refund and fee details" in flag for flag in option["exceptions"])
    preferred = {**booking, "loyalty_tier": "A-List Preferred"}
    assert suggest(preferred, [FLIGHT], REQUEST)["options"][0]["fare"] == fare


def test_notes_arrival_cutoff_friday_and_assistance():
    b = {**BOOKING, "agent_note": "Land before 9pm local. Not before Friday midday. Needs aisle seat.",
         "needs_wheelchair_assist": True, "travels_with_infant": True, "onward_connection_flight_no": "OTHER"}
    options = suggest(b, [
        {**FLIGHT, "flight_no": "TOO_LATE", "arrival_datetime": "2026-11-18T21:00:00"},
        {**FLIGHT, "arrival_datetime": "2026-11-18T20:59:59"},
    ], REQUEST)
    assert [o["flights"][0]["flight_no"] for o in options["options"]] == ["A"]
    for flag in ("Friday", "wheelchair", "lap infant", "onward", SEAT_MAP):
        assert any(flag in item for item in options["exceptions"])
    b["earliest_acceptable_departure"] = "2026-11-20T12:00:00"
    assert not any("Friday" in item for item in suggest(b, [], REQUEST)["exceptions"])


def test_land_before_9pm_rejects_next_day_arrival():
    booking = {**BOOKING, "agent_note": "Land before 9pm local."}
    red_eye = {**FLIGHT, "flight_no": "RED_EYE", "departure_datetime": "2026-11-18T19:30:00",
               "arrival_datetime": "2026-11-19T00:30:00"}
    assert suggest(booking, [red_eye], REQUEST)["options"] == []
    # Without the note the same flight is offered, so only the cutoff excludes it.
    assert suggest({**booking, "agent_note": None}, [red_eye], REQUEST)["options"]


def test_seed_and_dataset_spot_checks(storm_data):
    bookings, flights, errors = storm_data
    assert (len(bookings), len(flights), len(errors)) == (140, 153, 1)
    assert "WN1154" in errors[0]
    by_id = {b["booking_id"]: b for b in bookings}
    must_sit = suggest(by_id["BKG-10003"], flights, REQUEST)
    assert not must_sit["options"]
    assert any("requires adjacent seating" in flag for flag in must_sit["exceptions"])
    curfew = suggest(by_id["BKG-10072"], flights, REQUEST)
    assert curfew["options"]
    assert all(
        datetime.fromisoformat(flight["departure_datetime"]).strftime("%H:%M") != "17:45"
        and datetime.fromisoformat(flight["arrival_datetime"]).hour < 21
        for option in curfew["options"] for flight in option["flights"]
    )
