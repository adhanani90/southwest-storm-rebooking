import json
import shutil
import subprocess
from contextlib import nullcontext
from datetime import date
from pathlib import Path

import httpx
import pytest

from service import suggestions
from service.audit_families import family_report
from service.explanations import reason_facts, reason_matches_facts
from service.ranking import allocation_rejections, suggest
from test_api import BOOKING, FLIGHT, run

WHEN = date(2026, 11, 18)
REQUEST = {"request_date": WHEN, "provisional_splits": True}
RESPONSE_MODEL = "test/resolved-model"
READY_REASON = "The whole party arrives by 2026-11-18T15:00:00. On WN1000, 2 sit together including the lead."


def openrouter_reply(url, ranks, reason, model=RESPONSE_MODEL):
    reply = {"ranks": ranks, "reason": reason}
    return httpx.Response(200, request=httpx.Request("POST", url), json={
        "model": model, "choices": [{"message": {"content": json.dumps(reply)}}],
    })


@pytest.mark.parametrize(("booking", "flight", "request_overrides", "clause"), [
    ({"cancellation_time": "2026-11-14T23:59:59"}, {}, {}, "1.1"),
    ({"cancellation_time": "2026-11-19T00:00:00"}, {}, {}, "1.1"),
    ({"origin_airport": "JFK", "destination_airport": "BOS"}, {}, {}, "1.2"),
    ({}, {}, {"request_date": date(2026, 11, 24)}, "2.5"),
    ({}, {}, {"destination_airport": "SFB"}, "2.2"),
    ({}, {"origin_airport": "BWI"}, {}, "2.2"),
    ({}, {"destination_airport": "HOU"}, {}, "2.2"),
    ({}, {"flight_status": "cancelled"}, {}, "2.3"),
    ({}, {"flight_status": "boarding"}, {}, "2.3"),
    ({}, {"departure_datetime": "2026-11-18T09:59:59"}, {}, "2.4"),
    ({"earliest_acceptable_departure": "2026-11-15T00:00:00"},
     {"departure_datetime": "2026-11-17T10:00:00"}, {}, "2.1"),
    ({}, {"departure_datetime": "2026-11-24T10:00:00"}, {}, "2.1"),
    ({}, {"open_seats_total": 1, "open_seats_adjacent_max": 1}, {}, "3.5"),
])
def test_every_necessary_condition_logs_its_clause(booking, flight, request_overrides, clause, caplog):
    result = suggest({**BOOKING, **booking}, [{**FLIGHT, **flight}], {**REQUEST, **request_overrides})
    assert not result["options"]
    assert clause in result["clause"]
    assert any(clause in record.message and "Rejected booking=" in record.message for record in caplog.records)


def test_scope_boundaries_and_stored_waiver_control_fare():
    late = {**FLIGHT, "departure_datetime": "2026-11-24T10:00:00", "arrival_datetime": "2026-11-24T15:00:00"}
    for cancelled in ("2026-11-15T00:00:00", "2026-11-18T23:59:59"):
        booking = {**BOOKING, "cancellation_time": cancelled}
        request = {**REQUEST, "request_date": date(2026, 11, 23)}
        assert suggestions.proposal(booking, [FLIGHT], request["request_date"])["options"][0]["fare"]["summary"] == (
            "No fare difference; fare carries over (3.1, 3.2)."
        )
        assert not suggest(booking, [late], request)["options"]
        non_waiver = {**booking, "waiver_eligible": False, "loyalty_tier": "A-List Preferred"}
        fare = suggest(non_waiver, [late], request)["options"][0]["fare"]
        assert "Anytime" in fare["summary"] and "(4.1)" in fare["summary"]
        assert fare["fare_difference_usd"] == "60.00"
        assert "refund_rule" in fare and "fee_rule" in fare


def test_both_agent_note_substrings_match_rpc():
    together = {**BOOKING, "party_size": 4, "agent_note": "Customer MUST SIT TOGETHER due to a request."}
    single = {**FLIGHT, "open_seats_total": 4, "open_seats_adjacent_max": 3}
    assert not suggest(together, [single], {"request_date": WHEN})["options"]
    assert suggestions.proposal(together, [single], WHEN)["options"][0]["seating_tier"] == 2
    assert suggestions.proposal(together, [{**single, "open_seats_adjacent_max": 4}], WHEN)["options"][0]["seating_tier"] == 1
    assert not suggestions.proposal(together, [{**single, "open_seats_total": 3}], WHEN)["options"]

    curfew = {**BOOKING, "agent_note": "Please LAND BEFORE 9PM LOCAL if possible."}
    arrivals = ["2026-11-18T20:59:59", "2026-11-18T21:00:00", "2026-11-19T02:00:00"]
    flights = [{**FLIGHT, "flight_no": str(i), "arrival_datetime": arrival} for i, arrival in enumerate(arrivals)]
    options = suggestions.proposal(curfew, flights, WHEN)["options"]
    assert [item["flights"][0]["flight_no"] for item in options] == ["0"]


def test_split_rejects_four_on_three_and_oversubscribed_second_flight():
    booking = {**BOOKING, "party_size": 4}
    first = {**FLIGHT, "flight_no": "A", "open_seats_total": 3, "open_seats_adjacent_max": 3}
    second = {**FLIGHT, "flight_no": "B", "open_seats_total": 1, "open_seats_adjacent_max": 1}
    assert ("3.5", "flight has fewer open seats than assigned passengers", "A") in allocation_rejections(booking, 2, [(first, 4)])
    assert ("3.5", "flight has fewer open seats than assigned passengers", "B") in allocation_rejections(booking, 3, [(first, 2), (second, 2)])
    tier_two = {**first, "open_seats_total": 4}
    assert allocation_rejections(booking, 1, [(tier_two, 4)])
    assert not allocation_rejections(booking, 2, [(tier_two, 4)])
    option, = suggestions.proposal(booking, [first, second], WHEN)["options"]
    assert option["seating_tier"] == 3
    assert [(leg["flight_no"], leg["seats"], leg["includes_lead"], leg["use_adjacent"]) for leg in option["flights"]] == [
        ("A", 3, True, True), ("B", 1, False, True),
    ]


def test_split_ranking_uses_last_arrival_then_worst_status_and_risk():
    booking = {**BOOKING, "party_size": 4}
    lead = {**FLIGHT, "flight_no": "A", "open_seats_total": 3, "open_seats_adjacent_max": 3}
    wing = {**FLIGHT, "open_seats_total": 1, "open_seats_adjacent_max": 1}
    choices = [
        {**wing, "flight_no": "B", "arrival_datetime": "2026-11-18T16:00:00"},
        {**wing, "flight_no": "C", "flight_status": "delayed"},
        {**wing, "flight_no": "D", "weather_risk_flag": True},
        {**wing, "flight_no": "E", "arrival_datetime": "2026-11-18T14:00:00"},
        {**wing, "flight_no": "F", "arrival_datetime": "2026-11-18T14:00:00", "flight_status": "delayed"},
    ]
    options = suggestions.proposal(booking, [lead, *choices], WHEN)["options"]
    assert [option["flights"][1]["flight_no"] for option in options] == ["E", "D", "C", "F", "B"]
    together = {**lead, "open_seats_total": 4, "open_seats_adjacent_max": 4}
    split_seats = {**together, "flight_no": "Z", "open_seats_adjacent_max": 2}
    assert [option["seating_tier"] for option in suggestions.proposal(booking, [together, split_seats, *choices], WHEN)["options"]] == [1, 2]


def test_constrained_split_for_other_party_sizes_prioritizes_larger_adjacent_group():
    booking = {**BOOKING, "party_size": 5, "agent_note": "Must sit together"}
    early = {**FLIGHT, "flight_no": "EARLY", "open_seats_total": 4, "open_seats_adjacent_max": 3}
    late = {**early, "flight_no": "LATE", "open_seats_adjacent_max": 4, "arrival_datetime": "2026-11-18T19:00:00"}
    other = {**FLIGHT, "flight_no": "OTHER"}
    options = suggestions.proposal(booking, [early, late, other], WHEN)["options"]
    lead = next(leg for leg in options[0]["flights"] if leg["includes_lead"])
    assert lead["flight_no"] == "LATE" and lead["seats"] == 4
    assert any(leg["flight_no"] == "EARLY" and leg["includes_lead"] for option in options[1:] for leg in option["flights"])


class QueueDatabase:
    def __init__(self):
        family = {**BOOKING, "booking_id": "FAMILY", "lead_passenger_name": "Test Family", "party_size": 4,
                  "destination_airport": "LAS", "travels_with_infant": True}
        ready = {**BOOKING, "booking_id": "READY", "lead_passenger_name": "Test Passenger"}
        other = {**ready, "booking_id": "OTHER", "cancellation_time": "2026-11-16T08:00:00"}
        routed = {**ready, "booking_id": "ROUTE", "cancellation_time": "2026-11-19T08:00:00"}
        self.tables = {
            "bookings": [family, ready, routed, other],
            "flights": [FLIGHT.copy(),
                        {**FLIGHT, "flight_no": "FIRST", "destination_airport": "LAS", "open_seats_total": 3, "open_seats_adjacent_max": 3},
                        {**FLIGHT, "flight_no": "SECOND", "destination_airport": "LAS", "open_seats_total": 1, "open_seats_adjacent_max": 1}],
            "rebooking_suggestions": [], "booking_decisions": [], "rebookings": [],
        }
        self.client = nullcontext()
        self.calls = []

    def select(self, table, **filters):
        return [row for row in self.tables[table] if all(row[key] == value.removeprefix("eq.") for key, value in filters.items())]

    def select_all(self, table, *, order, select=None, **filters):
        rows = self.select(table, **filters)
        for field in reversed(order.split(",")):
            key, _, direction = field.partition(".")
            rows.sort(key=lambda row: row[key], reverse=direction == "desc")
        return [{select: row[select]} for row in rows] if select else rows

    def upsert_suggestion(self, item):
        table = self.tables["rebooking_suggestions"]
        table[:] = [row for row in table if row["booking_id"] != item["booking_id"]] + [item]

    def rpc(self, name, arguments):
        self.calls.append((name, arguments))
        booking_id = arguments["p_booking_id"]
        if name == "record_booking_decision":
            saved, = self.select("rebooking_suggestions", booking_id=f"eq.{booking_id}")
            assert arguments["p_generated_at"] == saved["generated_at"]
            assert saved["status"] == "no_option_found"
            outcome = "revenue_management" if saved["routing"] == "Revenue Management" else "customer_decision_needed"
            record = {"booking_id": booking_id, "reason": saved["routing_reason"],
                      "clause": saved["routing_clause"], "outcome_type": outcome}
            self.tables["booking_decisions"].append(record)
            return record
        for leg in arguments["p_allocations"]:
            flight, = self.select("flights", flight_no=f"eq.{leg['flight_no']}")
            flight["open_seats_total"] -= leg["seats"]
            flight["open_seats_adjacent_max"] = max(0, flight["open_seats_adjacent_max"] - leg["seats"])
        record = {"booking_id": booking_id, "flights": arguments["p_allocations"], "booking_note": "Confirmation recorded."}
        self.tables["rebookings"].append(record)
        return record


@pytest.fixture
def offline_queue(monkeypatch):
    db = QueueDatabase()
    calls = []
    monkeypatch.setenv("REBOOKING_REQUEST_DATE", WHEN.isoformat())
    monkeypatch.setenv("OPENROUTER_MODEL", "test/model")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-placeholder")
    monkeypatch.setattr(suggestions, "Supabase", lambda: db)
    monkeypatch.setattr(suggestions, "pending", set())
    monkeypatch.setattr(suggestions, "errors", {})

    def model(url, **kwargs):
        calls.append(kwargs["json"])
        options = json.loads(kwargs["json"]["messages"][1]["content"])
        facts = options[0]
        reason = " ".join([facts["arrival_statement"], *facts["seating_statements"]])
        return openrouter_reply(url, [option["rank"] for option in options], reason)

    monkeypatch.setattr(suggestions.httpx, "post", model)
    return db, calls


def test_waiting_queue_generation_and_both_confirmations_use_stored_results(offline_queue, caplog):
    db, calls = offline_queue

    async def scenario(client):
        endpoint = "/api/waiting-bookings"
        first = (await client.get(endpoint)).json()
        assert [row["booking_id"] for row in first["bookings"]] == ["ROUTE", "OTHER", "FAMILY", "READY"]
        assert first["request_date"] == WHEN.isoformat()
        assert all(row["state"] == "pending" for row in first["bookings"])
        with caplog.at_level("INFO", logger="uvicorn.error.rebooking"):
            generation = await client.post("/api/suggestions/generate")
        assert generation.status_code == 202 and generation.json()["queued"] == 4
        rows = {row["booking_id"]: row for row in (await client.get(endpoint)).json()["bookings"]}
        assert len(calls) == 3
        family = rows["FAMILY"]["suggestion"]
        assert family["status"] == "split_party_confirm"
        assert family["model_id"] == RESPONSE_MODEL
        assert family["model_reason"] == (
            "The whole party arrives by 2026-11-18T15:00:00. "
            "On FIRST, 3 sit together including the lead. On SECOND, 1 passenger travels separately."
        )
        assert f"OpenRouter suggestion stored booking=FAMILY model_id={family['model_id']} model_reason={family['model_reason']}" in caplog.text
        assert rows["FAMILY"]["travels_with_infant"] is True
        assert rows["FAMILY"]["fare_paid_usd"] == "400.00"
        assert rows["FAMILY"]["cancelled_flight_no"] == "OLD"
        assert rows["READY"]["suggestion"]["status"] == "ready_to_confirm"
        assert rows["ROUTE"]["suggestion"]["status"] == "no_option_found"
        assert rows["ROUTE"]["suggestion"]["routing"] == "Revenue Management"

        payload = {"generated_at": family["generated_at"], "option_id": family["options"][0]["option_id"]}
        blocked = await client.post(endpoint + "/FAMILY/confirm", json=payload)
        assert blocked.status_code == 422 and "(3.5)" in blocked.json()["detail"]
        confirmed = await client.post(endpoint + "/FAMILY/confirm", json={**payload, "customer_split_consent": True, "agent_note": "Test note"})
        assert confirmed.status_code == 201 and "booking_note" in confirmed.json()
        name, arguments = db.calls[-1]
        assert name == "confirm_rebooking"
        assert arguments["p_request_date"] == WHEN.isoformat() and arguments["p_departure_date"] is None
        assert arguments["p_agent_note"] == "Test note"
        assert arguments["p_customer_split_consent"] is True
        assert arguments["p_allocations"] == [
            {"flight_no": "FIRST", "seats": 3, "use_adjacent": True}, {"flight_no": "SECOND", "seats": 1, "use_adjacent": True},
        ]
        routed = await client.post(endpoint + "/ROUTE/confirm", json={"generated_at": rows["ROUTE"]["suggestion"]["generated_at"]})
        assert routed.status_code == 201 and db.calls[-1][0] == "record_booking_decision"
        assert routed.json()["outcome_type"] == "revenue_management"
        assert [row["booking_id"] for row in (await client.get(endpoint)).json()["bookings"]] == ["OTHER", "READY"]

        ready = rows["READY"]["suggestion"]
        confirmed = await client.post(endpoint + "/READY/confirm", json={"generated_at": ready["generated_at"], "option_id": ready["options"][0]["option_id"]})
        assert confirmed.status_code == 201
        assert "p_customer_split_consent" not in db.calls[-1][1]
        other, = (await client.get(endpoint)).json()["bookings"]
        assert other["booking_id"] == "OTHER" and other["suggestion"]["status"] == "no_option_found"
        assert len(calls) == 3

    run(db, scenario)


def test_revalidating_hides_an_invalid_option_before_regeneration(offline_queue):
    db, _ = offline_queue
    booking = next(row for row in db.tables["bookings"] if row["booking_id"] == "READY")
    db.upsert_suggestion(suggestions.build_suggestion(booking, db.tables["flights"][:1], WHEN))
    db.tables["flights"][0].update(open_seats_total=1, open_seats_adjacent_max=1)
    rows, stale = suggestions.waiting_rows(db, WHEN)
    row = next(row for row in rows if row["booking_id"] == "READY")
    assert row["state"] == "refreshing" and "suggestion" not in row
    assert stale == ["READY"]


@pytest.mark.parametrize("tier", [2, 3])
def test_must_sit_together_split_alternatives_require_consent(offline_queue, tier):
    db, calls = offline_queue
    family, = db.select("bookings", booking_id="eq.FAMILY")
    family["agent_note"] = "Must sit together. Land before 9pm local."
    flight = db.tables["flights"][1]
    flight.update(open_seats_total=5, open_seats_adjacent_max=3)
    db.tables["flights"].extend([
        {**flight, "flight_no": "LATER", "arrival_datetime": "2026-11-18T19:00:00"},
        {**flight, "flight_no": "CURFEW", "arrival_datetime": "2026-11-18T21:00:00"},
        {**flight, "flight_no": "CANCELLED", "flight_status": "cancelled"},
    ])
    saved = suggestions.build_suggestion(family, db.tables["flights"], WHEN)
    db.upsert_suggestion(saved)
    assert len(calls) == 1
    assert saved["status"] == "split_party_confirm"
    assert saved["options"][0]["seating_tier"] == 3
    assert [f["seats"] for f in saved["options"][0]["flights"]] == [3, 1]
    assert [o["flights"][0]["flight_no"] for o in saved["options"] if o["seating_tier"] == 2] == ["FIRST", "LATER"]
    assert all(leg["flight_no"] not in {"CURFEW", "CANCELLED"} for o in saved["options"] for leg in o["flights"])
    option = next(o for o in saved["options"] if o["seating_tier"] == tier)

    async def scenario(client):
        endpoint = "/api/waiting-bookings/FAMILY/confirm"
        payload = {"generated_at": saved["generated_at"], "option_id": option["option_id"]}
        for value in (False, "true"):
            attempted = await client.post(endpoint, json={**payload, "customer_split_consent": value})
            assert attempted.status_code == 422 and not db.calls
        assert (await client.post(endpoint, json={**payload, "customer_split_consent": True})).status_code == 201
        assert db.calls[-1][0] == "confirm_rebooking"
        assert db.calls[-1][1]["p_customer_split_consent"] is True
        assert (await client.post(endpoint, json=payload)).status_code == 409
        remaining = (await client.get("/api/waiting-bookings")).json()["bookings"]
        assert all(row["booking_id"] != "FAMILY" for row in remaining)

    run(db, scenario)


def test_out_of_scope_and_capacity_shortage_are_distinct(offline_queue):
    booking = {**BOOKING, "agent_note": "Must sit together", "waiver_eligible": False}
    split = {**FLIGHT, "open_seats_adjacent_max": 1}
    before = {**split, "departure_datetime": "2026-11-18T08:00:00"}
    for request, flights, clause in [
        ({"destination_airport": "LAS"}, [split], "2.2"),
        ({"request_date": date(2026, 11, 24)}, [split], "2.5"),
        ({}, [before], "4.3"),
    ]:
        result = suggest(booking, flights, {**REQUEST, **request})
        assert result["routing"] == "Revenue Management" and clause in result["clause"]
        assert not result.get("approval_options")
    short = suggestions.build_suggestion(booking, [{**split, "open_seats_total": 1}], WHEN)
    assert short["routing"] == "Agent" and short["approval_options"] == []
    assert "accept split seating" not in short["routing_reason"]
    sold_out = {**split, "open_seats_total": 0, "open_seats_adjacent_max": 0}
    full = suggestions.build_suggestion(booking, [before, sold_out], WHEN)
    assert full["routing"] == "Agent" and full["routing_clause"] == "3.5"
    assert "sold out" in full["routing_reason"] and not full["approval_options"]
    assert not offline_queue[1]


def test_booking_without_an_eligible_split_records_customer_decision(offline_queue):
    db, _ = offline_queue
    booking, = db.select("bookings", booking_id="eq.FAMILY")
    booking["agent_note"] = "Must sit together"
    db.tables["flights"][1].update(open_seats_total=2, open_seats_adjacent_max=2)
    saved = suggestions.build_suggestion(booking, suggestions.route_flights(db, booking), WHEN)
    db.upsert_suggestion(saved)
    assert saved["status"] == "no_option_found"

    async def scenario(client):
        response = await client.post("/api/waiting-bookings/FAMILY/confirm", json={"generated_at": saved["generated_at"]})
        assert response.status_code == 201 and response.json()["outcome_type"] == "customer_decision_needed"
        assert not db.tables["rebookings"]
        waiting = (await client.get("/api/waiting-bookings")).json()["bookings"]
        assert all(row["booking_id"] != "FAMILY" for row in waiting)

    run(db, scenario)


def test_live_report_distinguishes_inventory_from_permitted_split():
    family = {**BOOKING, "party_size": 4}
    lead = {**FLIGHT, "flight_no": "A", "open_seats_total": 3, "open_seats_adjacent_max": 3}
    other = {**FLIGHT, "flight_no": "B", "open_seats_total": 1, "open_seats_adjacent_max": 1}
    flights = [lead, other, {**lead, "flight_no": "C", "flight_status": "cancelled"}]
    report = family_report(family, flights, WHEN)
    assert report["exactly_3"] == "A" and report["permitted_3+1"] == "A+B"
    constrained = family_report({**family, "agent_note": "Must sit together"}, flights, WHEN)
    assert constrained["inventory_3+1"] == constrained["permitted_3+1"] == "A+B"
    lead["open_seats_total"] = 4
    tier_two = family_report(family, flights, WHEN)
    assert tier_two["tier"] == 2 and not tier_two["permitted_3+1"]


def test_model_rank_validation_retries_and_never_returns_unvalidated_rank(offline_queue, caplog):
    seed = suggestions.proposal(BOOKING, [FLIGHT], WHEN)["options"]
    ranks = iter([[2], [1]])

    def post(url, **kwargs):
        return openrouter_reply(url, next(ranks), READY_REASON)

    returned, reason, model_id = suggestions.model_suggestions("TEST", seed, post)
    assert returned == seed and reason == READY_REASON and model_id == RESPONSE_MODEL
    assert "model ranks differ from all validated options in order" in caplog.text


@pytest.mark.parametrize(("failure", "message"), [
    ("http", "OpenRouter request failed"),
    ("invalid_choice", "OpenRouter returned an invalid suggestion"),
    ("missing_model", "OpenRouter returned an invalid suggestion"),
    ("wrong_arrival", "OpenRouter returned an invalid suggestion"),
    ("no_seating", "OpenRouter returned an invalid suggestion"),
])
def test_failed_openrouter_generation_is_visible_and_never_stored(offline_queue, monkeypatch, failure, message):
    db, _ = offline_queue
    db.tables["bookings"] = [row for row in db.tables["bookings"] if row["booking_id"] in {"READY", "ROUTE"}]
    successful_post = suggestions.httpx.post
    attempts = []

    def failing_post(url, **kwargs):
        attempts.append(url)
        if failure == "http":
            return httpx.Response(503, request=httpx.Request("POST", url))
        if failure == "invalid_choice":
            return openrouter_reply(url, [99], READY_REASON)
        if failure == "wrong_arrival":
            return openrouter_reply(url, [1], READY_REASON.replace("15:00:00", "14:00:00"))
        if failure == "no_seating":
            return openrouter_reply(url, [1], "The whole party arrives by 2026-11-18T15:00:00.")
        return openrouter_reply(url, [1], READY_REASON, model=None)

    monkeypatch.setattr(suggestions.httpx, "post", failing_post)

    async def scenario(client):
        assert (await client.post("/api/suggestions/generate")).json() == {"queued": 2}
        assert len(attempts) == 2
        assert not db.select("rebooking_suggestions", booking_id="eq.READY")
        rows = (await client.get("/api/waiting-bookings")).json()["bookings"]
        ready, route = (next(row for row in rows if row["booking_id"] == name) for name in ("READY", "ROUTE"))
        assert ready["state"] == "error" and ready["message"].startswith(message)
        assert "suggestion" not in ready
        assert route["suggestion"]["status"] == "no_option_found"
        assert route["suggestion"]["model_id"] is None and route["suggestion"]["model_reason"] is None

        monkeypatch.setattr(suggestions.httpx, "post", successful_post)
        assert (await client.post("/api/suggestions/generate")).json() == {"queued": 1}
        row, = db.select("rebooking_suggestions", booking_id="eq.READY")
        assert row["model_id"] == RESPONSE_MODEL
        assert row["model_reason"] == READY_REASON

    run(db, scenario)


def test_single_and_batch_retry_preserve_stored_suggestions(offline_queue, monkeypatch):
    db, calls = offline_queue
    family, = db.select("bookings", booking_id="eq.FAMILY")
    saved = suggestions.build_suggestion(family, suggestions.route_flights(db, family), WHEN)
    db.upsert_suggestion(saved)
    suggestions.errors.update({"READY": "OpenRouter request failed", "OTHER": "OpenRouter request failed"})
    writes = []
    original_upsert = db.upsert_suggestion

    def collect_write(suggestion):
        writes.append(suggestion["booking_id"])
        original_upsert(suggestion)

    monkeypatch.setattr(db, "upsert_suggestion", collect_write)

    async def scenario(client):
        path = "/api/waiting-bookings"
        response = await client.post(f"{path}/FAMILY/retry")
        assert response.status_code == 202 and response.json() == {"queued": 0}

        assert (await client.post(f"{path}/READY/retry")).json() == {"queued": 1}
        assert (await client.post(f"{path}/READY/retry")).json() == {"queued": 0}
        assert writes == ["READY"]
        rows = {row["booking_id"]: row for row in (await client.get(path)).json()["bookings"]}
        assert rows["OTHER"]["state"] == "error" and rows["ROUTE"]["state"] == "pending"

        assert (await client.post("/api/suggestions/generate")).json() == {"queued": 1}
        assert (await client.post("/api/suggestions/generate?failed_only=true")).json() == {"queued": 0}
        assert writes == ["READY", "OTHER"]
        rows = {row["booking_id"]: row for row in (await client.get(path)).json()["bookings"]}
        assert rows["ROUTE"]["state"] == "pending"
        assert db.select("rebooking_suggestions", booking_id="eq.FAMILY") == [saved]
        assert len(calls) == 3

    run(db, scenario)


def test_retry_booking_without_saved_suggestion_after_restart(offline_queue, monkeypatch, caplog):
    db, calls = offline_queue
    booking_id = "BKG-10082"
    ready, = db.select("bookings", booking_id="eq.READY")
    db.tables["bookings"].append({**ready, "booking_id": booking_id})
    successful_post = suggestions.httpx.post
    failed_attempts = iter((429, None))

    def failing_post(url, **kwargs):
        status = next(failed_attempts)
        if status is not None:
            return httpx.Response(status, request=httpx.Request("POST", url), text="private provider response")
        raise httpx.ReadTimeout("private exception message")

    async def scenario(client):
        endpoint = f"/api/waiting-bookings/{booking_id}/retry"
        suggestions.errors[booking_id] = "OpenRouter request failed"
        monkeypatch.setattr(suggestions.httpx, "post", failing_post)
        assert (await client.post(endpoint)).json() == {"queued": 1}
        assert booking_id in suggestions.errors
        assert db.tables["rebooking_suggestions"] == []
        assert f"booking={booking_id} attempt=1 error=HTTP 429" in caplog.text
        assert f"booking={booking_id} attempt=2 error=ReadTimeout" in caplog.text
        assert "private provider response" not in caplog.text
        assert "private exception message" not in caplog.text

        suggestions.errors.clear()
        suggestions.pending.clear()
        monkeypatch.setattr(suggestions.httpx, "post", successful_post)
        response = await client.post(endpoint)
        assert response.status_code == 202 and response.json() == {"queued": 1}
        assert [row["booking_id"] for row in db.tables["rebooking_suggestions"]] == [booking_id]
        assert len(calls) == 1
        assert (await client.post(endpoint)).json() == {"queued": 0}

    run(db, scenario)


def test_reason_context_handles_reversed_legs_and_mixed_weather(offline_queue):
    family = {**BOOKING, "party_size": 4}
    lead = {**FLIGHT, "flight_no": "LEAD", "open_seats_total": 3, "open_seats_adjacent_max": 3,
            "arrival_datetime": "2026-11-20T15:00:00"}
    other = {**FLIGHT, "flight_no": "OTHER", "open_seats_total": 1, "open_seats_adjacent_max": 1,
             "flight_status": "delayed", "weather_risk_flag": True}
    option, = suggestions.proposal(family, [lead, other], WHEN)["options"]
    reversed_option = {**option, "flights": list(reversed(option["flights"]))}
    reason = (
        "The whole party arrives by 2026-11-20T15:00:00. On LEAD, 3 sit together including the lead. "
        "On OTHER, 1 passenger travels separately. LEAD is scheduled with no weather flag. "
        "OTHER is delayed with a weather flag."
    )
    contexts = []

    def post(url, **kwargs):
        context, = json.loads(kwargs["json"]["messages"][1]["content"])
        contexts.append(context)
        assert context["last_arrival"] == "2026-11-20T15:00:00"
        assert context["lead_group"] == {"flight_no": "LEAD", "passengers_on_flight": 3, "seated_together": 3}
        assert [(leg["flight_no"], leg["weather_risk_flag"], leg["open_seats_adjacent_max"])
                for leg in context["flights"]] == [("LEAD", False, 3), ("OTHER", True, 1)]
        return openrouter_reply(url, [1], reason)

    for candidate in (option, reversed_option):
        returned, text, _ = suggestions.model_suggestions("TEST", [candidate], post)
        assert returned == [candidate] and text == reason
    assert contexts[0] == contexts[1]
    facts = reason_facts(option)
    assert not reason_matches_facts(reason.replace("OTHER is delayed with a weather flag.",
                                                  "OTHER is delayed with no weather flag."), facts)


@pytest.mark.parametrize("suffix", [
    " The first candidate is best.", " Rank 1 is best.", " There is no weather risk.",
    " It also arrives at 2026-11-18T14:00:00.", " On WN1000, 1 sits together including the lead.",
])
def test_reason_rejects_unsupported_claims(offline_queue, suffix):
    option, = suggestions.proposal(BOOKING, [FLIGHT], WHEN)["options"]
    assert not reason_matches_facts(READY_REASON + suffix, reason_facts(option))


@pytest.mark.parametrize("changed", [
    {"arrival_datetime": "2026-11-18T16:00:00"},
    {"flight_status": "delayed"}, {"weather_risk_flag": True}, {"open_seats_adjacent_max": 3},
])
def test_changed_reason_facts_invalidate_same_option_ids(offline_queue, changed):
    db, _ = offline_queue
    booking, = db.select("bookings", booking_id="eq.READY")
    saved = suggestions.build_suggestion(booking, [FLIGHT], WHEN)
    current = suggestions.proposal(booking, [{**FLIGHT, **changed}], WHEN)
    assert [option["option_id"] for option in saved["options"]] == [option["option_id"] for option in current["options"]]
    assert suggestions.current_suggestion(saved, current, WHEN) is None
    unchanged = suggestions.proposal(booking, [FLIGHT], WHEN)
    assert suggestions.current_suggestion(saved, unchanged, WHEN) is not None


@pytest.mark.parametrize(("booking_id", "last_arrival", "lead", "other"), [
    ("BKG-10011", "2026-11-20T09:20:00", "WN1088", "WN1017"),
    ("BKG-10023", "2026-11-19T10:45:00", "WN1046", "WN1020"),
    ("BKG-10066", "2026-11-19T10:45:00", "WN1046", "WN1020"),
    ("BKG-10091", "2026-11-20T09:20:00", "WN1088", "WN1017"),
    ("BKG-10103", "2026-11-20T09:30:00", "WN1081", "WN1041"),
])
def test_five_booking_reasons_accept_correct_mocked_output(offline_queue, storm_data, booking_id, last_arrival, lead, other):
    bookings, flights, _ = storm_data
    booking = next(row for row in bookings if row["booking_id"] == booking_id)
    options = suggestions.proposal(booking, flights, WHEN)["options"]
    reason = (f"The whole party arrives by {last_arrival}. On {lead}, 3 sit together including the lead. "
              f"On {other}, 1 passenger travels separately.")

    def post(url, **kwargs):
        context = json.loads(kwargs["json"]["messages"][1]["content"])
        assert context[0]["last_arrival"] == last_arrival
        return openrouter_reply(url, list(range(1, len(options) + 1)), reason)

    returned, text, model = suggestions.model_suggestions(booking_id, options, post)
    assert returned == options and text == reason and model == RESPONSE_MODEL




def test_opened_fare_and_editable_booking_draft():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the mocked DOM regression test.")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
class Node {
  constructor(tag, text = '') {
    this.tag = tag;
    this.textContent = text;
    this.children = [];
    this.dataset = {};
    this.listeners = {};
  }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener(event, handler) { this.listeners[event] = handler; }
  get text() { return this.textContent + this.children.map(child => child.text).join(''); }
  find(tag) { return this.tag === tag ? this : this.children.map(child => child.find(tag)).find(Boolean); }
}
const sandbox = {
  document: {
    querySelector: () => new Node('root'),
    createElement: tag => new Node(tag),
    createTextNode: text => new Node('#text', text)
  }
};
vm.createContext(sandbox);
const source = fs.readFileSync('service/web/agent.js', 'utf8');
vm.runInContext(source.slice(0, source.lastIndexOf('generate.addEventListener')), sandbox);
const option = {
  option_id: 'WNA:2:1', seating_tier: 1,
  flights: [{
    flight_no: 'WNA', departure_datetime: '2026-11-19T10:00:00', open_seats_total: 4,
    open_seats_adjacent_max: 2, seats: 2, includes_lead: true, use_adjacent: true, adjacent_seats: 2
  }],
  fare: {summary: 'No fare difference; fare carries over (3.1, 3.2).'}
};
const row = {
  booking_id: 'TEST', cancelled_flight_no: 'OLD', fare_class: 'Anytime', fare_paid_usd: '1275.00',
  waiver_eligible: true,
  suggestion: {options: [option], model_reason: 'TEST', generated_at: '2026-12-01T12:00:00Z'}
};
const details = sandbox.renderDetails(row, option);
assert.match(details.text, /Waiver eligible Yes · Original fare Anytime · Fare paid \$1,275\.00/);
assert.match(details.text, /No fare difference; fare carries over \(3\.1, 3\.2\)/);
console.log('PASS opened fare displays original class, $1,275.00 USD, waiver eligibility and clause.');
const four = { ...row, scheduled_departure: '2026-11-15T16:00:00' };
const split = { option_id:'WNA:3:1|WNB:1:1', seating_tier:3, fare:option.fare, flights:[
  {...option.flights[0], seats:3, adjacent_seats:3, open_seats_adjacent_max:3},
  {...option.flights[0], flight_no:'WNB', departure_datetime:'2026-11-20T13:25:00',seats:1,adjacent_seats:1,includes_lead:false}
]};
four.suggestion = {...row.suggestion, options:[split, option]};
const note = sandbox.renderDetails(four, split).find('textarea');
assert.match(note.value, /Old flight OLD departing 2026-11-15 16:00/);
assert.match(note.value, /Rebooking time \(draft, UTC\) \d{4}-\d{2}-\d{2}T.*Z/);
assert.match(note.value, /Waiver used Yes\nSTORM WAIVER DEN NOV26 \[original confirmation number\]/);
assert.match(note.value, /WNA departing 2026-11-19 10:00\. 3 passengers, including the lead passenger, seated together\. Other booking\(s\) \[booking number for WNB\]/);
assert.match(note.value, /WNB departing 2026-11-20 13:25\. 1 passenger\. Other booking\(s\) \[booking number for WNA\]/);
assert.ok(!sandbox.bookingNoteForConfirmation(four, note.value).includes('STORM WAIVER DEN NOV26'));
note.value = note.value.replace('[original confirmation number]', 'ORIGINAL123') + '\nAgent verified seating.';
note.listeners.input();
assert.match(sandbox.renderDetails(four, option).find('textarea').value, /New flight WNA /);
assert.ok(!sandbox.renderDetails(four, option).find('textarea').value.includes('WNB'));
assert.equal(sandbox.renderDetails(four, split).find('textarea').value, note.value);
const refreshed = {...four, suggestion: {...four.suggestion, generated_at: '2026-12-01T12:30:00Z'}};
const rescheduled = {...split, flights: [{...split.flights[0], departure_datetime: '2026-11-20T11:00:00'}, split.flights[1]]};
assert.match(sandbox.renderDetails(refreshed, rescheduled).find('textarea').value, /WNA departing 2026-11-20 11:00/);
const noncovered = {...row, waiver_eligible:false, cancelled_flight_no:null};
const noncoveredNote = sandbox.draftBookingNote(noncovered, option);
assert.match(noncoveredNote, /Old flight \[original flight number\]/);
assert.match(noncoveredNote, /Waiver used No/);
assert.ok(!noncoveredNote.includes('STORM WAIVER DEN NOV26'));
assert.equal(sandbox.bookingNoteForConfirmation(noncovered, noncoveredNote), noncoveredNote);
let payload;
sandbox.status = () => {};
sandbox.render = () => {};
sandbox.loadQueue = async () => {};
sandbox.showConfirmation = () => {};
sandbox.api = async (_url, opts) => {
  payload = JSON.parse(opts.body);
  return {flights: []};
};
vm.runInContext('guardianVerified = true;', sandbox);
(async () => {
  await sandbox.confirmRow(four, split, true);
  assert.equal(payload.customer_split_consent, true);
  assert.equal(payload.option_id, split.option_id);
  assert.match(payload.agent_note, /Original confirmation number ORIGINAL123/);
  assert.match(payload.agent_note, /Agent verified seating\./);
  assert.ok(!payload.agent_note.includes('STORM WAIVER DEN NOV26'));
  console.log('PASS split and non-covered drafts, placeholders, option switching, edits, consent and duplicate waiver-line prevention.');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-e", script], cwd=Path(__file__).resolve().parents[2],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS split and non-covered drafts" in result.stdout


@pytest.mark.parametrize(("status", "rpc_message", "page_message"), [
    (404, "Booking not found.", "Booking not found."),
    (409, "Flight availability changed. Review the refreshed options.", "Flight availability changed."),
    (422, "Invalid seat allocation.", "The selected seating assignment could not be recorded."),
])
def test_waiting_confirmation_maps_rpc_errors(offline_queue, monkeypatch, status, rpc_message, page_message):
    db, _ = offline_queue
    booking, = db.select("bookings", booking_id="eq.READY")
    saved = suggestions.build_suggestion(booking, [db.tables["flights"][0]], WHEN)
    db.upsert_suggestion(saved)

    def rpc(name, arguments):
        if status == 409:
            db.tables["flights"][0].update(open_seats_total=0, open_seats_adjacent_max=0)
        request = httpx.Request("POST", "https://example.com/rest/v1/rpc/confirm_rebooking")
        httpx.Response(status, request=request, json={"code": f"PT{status}", "message": rpc_message}).raise_for_status()

    monkeypatch.setattr(db, "rpc", rpc)

    async def scenario(client):
        endpoint = "/api/waiting-bookings"
        response = await client.post(endpoint + "/READY/confirm", json={
            "generated_at": saved["generated_at"], "option_id": saved["options"][0]["option_id"],
        })
        assert response.status_code == status
        assert response.json()["detail"].startswith(page_message)
        if status == 409:
            ready = next(row for row in (await client.get(endpoint)).json()["bookings"] if row["booking_id"] == "READY")
            assert ready["suggestion"]["status"] == "no_option_found"

    run(db, scenario)
