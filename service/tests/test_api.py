import asyncio
import json

import httpx
import pytest

from service.explanations import enrich
from service.main import app, database
from service.seed import ROOT, load_data


@pytest.mark.skipif(not any((ROOT / "data").glob("*.csv")), reason="Requires the local storm CSVs.")
def test_agent_search_and_conflict_refresh(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    bookings, flights, _ = load_data()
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

    def success(url, **kwargs):
        assert kwargs["json"]["model"].endswith(":free")
        content = {"flags": ["seat_map", "unknown"], "explanations": {"1": "Two seats together."}, "options": []}
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": json.dumps(content)}}],
        })

    response = enrich(result(), post=success)
    assert response["exceptions"] == ["Existing deterministic flag"]
    assert response["model_note_flags"] == ["Seat map check needed"]
    assert response["options"][0]["explanation"] == "Two seats together."

    def failed(*args, **kwargs):
        raise httpx.ReadTimeout("Timed out")

    assert enrich(result(), post=failed) == result()
