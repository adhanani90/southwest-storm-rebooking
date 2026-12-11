import asyncio
import json

import httpx
import pytest

from service.explanations import enrich
from service.main import app, database

BOOKING = {
    "booking_id": "BKG-TEST", "party_size": 2, "cancelled_flight_no": "OLD", "origin_airport": "DEN",
    "destination_airport": "MCO", "cancellation_time": "2026-11-15T08:00:00",
    "earliest_acceptable_departure": "2026-11-18T10:00:00", "waiver_eligible": True,
    "fare_class": "Anytime", "fare_paid_usd": "400.00", "agent_note": None,
    "onward_connection_flight_no": None, "needs_wheelchair_assist": False, "travels_with_infant": False,
}
FLIGHT = {
    "flight_no": "WN1000", "origin_airport": "DEN", "destination_airport": "MCO",
    "departure_datetime": "2026-11-18T10:00:00", "arrival_datetime": "2026-11-18T15:00:00",
    "flight_status": "scheduled", "open_seats_total": 2, "open_seats_adjacent_max": 2,
    "weather_risk_flag": False, "fare_class_open": "Anytime", "base_fare_usd": "230.00",
}


def run(db, scenario):
    app.dependency_overrides[database] = lambda: db

    async def main():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            return await scenario(client)

    try:
        return asyncio.run(main())
    finally:
        app.dependency_overrides.pop(database, None)


@pytest.mark.parametrize(("status", "code", "expected_status", "expected_detail"), [
    (404, "PT404", 404, "Booking not found."),
    (422, "PT422", 409, "The selected option could not be confirmed. Review the refreshed options."),
])
def test_confirm_maps_rpc_errors(status, code, expected_status, expected_detail):
    class Database:
        def select(self, table, **filters):
            return {"bookings": [BOOKING], "rebookings": [], "flights": [FLIGHT]}[table]

        def rpc(self, name, arguments):
            request = httpx.Request("POST", "https://example.com/rest/v1/rpc/confirm_rebooking")
            httpx.Response(status, request=request, json={"code": code, "message": "Rejected."}).raise_for_status()

    async def scenario(client):
        body = {"request_date": "2026-11-18", "option_id": "WN1000:2:1"}
        return await client.post("/api/bookings/BKG-TEST/confirm", json=body)

    response = run(Database(), scenario)
    assert response.status_code == expected_status
    assert response.json()["detail"] == expected_detail
    if expected_status == 409:
        assert [option["option_id"] for option in response.json()["refreshed"]["options"]] == ["WN1000:2:1"]
    else:
        assert "refreshed" not in response.json()


def test_agent_search_and_conflict_refresh(monkeypatch, storm_data):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    bookings, flights, _ = storm_data
    booking = next(row for row in bookings if row["booking_id"] == "BKG-10001")

    class Database:
        calls = []

        def select(self, table, **filters):
            if table == "bookings":
                assert filters == {"booking_id": "eq.BKG-10001"}
                return [booking]
            if table == "rebookings":
                return []
            return flights

        def rpc(self, name, arguments):
            self.calls.append((name, arguments))
            selected = arguments["p_allocations"][0]["flight_no"]
            flight = next(row for row in flights if row["flight_no"] == selected)
            flight.update(open_seats_total=0, open_seats_adjacent_max=0)
            request = httpx.Request("POST", "https://example.com/rest/v1/rpc/confirm_rebooking")
            httpx.Response(409, request=request).raise_for_status()

    db = Database()
    app.dependency_overrides[database] = lambda: db

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            page = await client.get("/")
            assert page.status_code == 200 and "Find a replacement flight" in page.text
            asset = await client.get("/assets/agent.js")
            assert asset.status_code == 200 and "Show more" in asset.text
            endpoint = "/api/bookings/BKG-10001"
            request = {"request_date": "2026-11-18"}
            proposal = await client.post(endpoint + "/options", json=request)
            assert proposal.status_code == 200
            assert not db.calls
            assert len(proposal.json()["options"]) == 9
            selected = proposal.json()["options"][0]
            confirm = await client.post(endpoint + "/confirm", json={**request, "option_id": selected["option_id"]})
            assert confirm.status_code == 409
            assert db.calls[0][0] == "confirm_rebooking"
            assert db.calls[0][1]["p_allocations"][0]["flight_no"] == selected["flights"][0]["flight_no"]
            assert "availability changed" in confirm.json()["detail"]
            assert all(option["option_id"] != selected["option_id"] for option in confirm.json()["refreshed"]["options"])

    try:
        asyncio.run(scenario())
    finally:
        app.dependency_overrides.pop(database, None)


def test_openrouter_enrichment_and_failure(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("OPENROUTER_MODEL", "provider/model:free")

    def result():
        return {
            "booking": {"agent_note": "Please discuss the seat map"},
            "options": [{
                "proposed_seating": "2 together on WN1000",
                "weather_risk_flag": False,
                "fare": {"summary": "Waiver fare"},
            }],
            "exceptions": ["Existing deterministic flag"],
        }

    content = {"flags": ["seat_map", "unknown"], "explanations": {"1": "Two seats together."}, "options": []}

    def reply(text):
        def post(url, **kwargs):
            payload = kwargs["json"]
            assert payload["model"].endswith(":free")
            assert payload["response_format"] == {"type": "json_object"}
            system, user = (message["content"] for message in payload["messages"])
            assert "Never state fare amounts" in system and "fare difference" in system
            assert json.loads(user)["options"][0]["fare_ruling"] == "Waiver fare"
            return httpx.Response(200, request=httpx.Request("POST", url), json={
                "choices": [{"message": {"content": text}}],
            })
        return post

    for text in (json.dumps(content), "```json\n" + json.dumps(content, indent=2) + "\n```"):
        response = enrich(result(), post=reply(text))
        assert response["exceptions"] == ["Existing deterministic flag"]
        assert response["model_note_flags"] == ["Seat map check needed"]
        assert response["options"][0]["explanation"] == "Two seats together."

    def failed(*args, **kwargs):
        raise httpx.ReadTimeout("Timed out")

    assert enrich(result(), post=failed) == result()


def test_explanations_mentioning_money_are_dropped(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("OPENROUTER_MODEL", "provider/model:free")
    blocked = [
        "Costs $60 more.", "Same FARE class.", "No Refund is due.", "Change fees are waived.", "No charge applies.",
        "You will not be charged.", "The ticket stays refundable.", "Same airfare as before.", "Rebooked at no extra cost.",
    ]
    # Whole-word matching keeps ordinary words that merely contain a money term.
    allowed = [
        "Two seats together with no weather risk.",
        "Should feel less rushed with the later arrival.",
        "Arrives after the discharge of the delayed inbound aircraft.",
    ]
    options = [
        {"proposed_seating": f"2 together on WN{1000 + index}", "weather_risk_flag": False,
         "fare": {"summary": "No fare difference (3.1, 3.2)."}}
        for index in range(len(blocked) + len(allowed))
    ]
    content = {"explanations": {str(index): text for index, text in enumerate(blocked + allowed, 1)}}

    def post(url, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": json.dumps(content)}}],
        })

    response = enrich({"booking": {"agent_note": None}, "options": options, "exceptions": []}, post=post)
    assert [option["proposed_seating"] for option in response["options"]] == [
        f"2 together on WN{1000 + index}" for index in range(len(options))
    ]
    assert [option.get("explanation") for option in response["options"]] == [None] * len(blocked) + allowed
