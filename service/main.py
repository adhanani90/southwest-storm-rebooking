from datetime import date
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .database import Supabase
from .explanations import enrich
from .ranking import suggest

WEB = Path(__file__).resolve().parent / "web"
app = FastAPI(title="Denver storm rebooking")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
app.mount("/assets", StaticFiles(directory=WEB), name="assets")


class Search(BaseModel):
    request_date: date
    origin_airport: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None
    destination_airport: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None
    requested_departure_date: date | None = None
    split_consent: bool = False
    verified_group_sizes: list[Annotated[int, Field(strict=True, gt=0)]] | None = None


class Confirm(Search):
    option_id: str = Field(min_length=1)
    agent_note: str = Field(default="", max_length=4000)


def database():
    try:
        db = Supabase()
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    with db.client:
        yield db


Database = Annotated[Supabase, Depends(database)]


@app.exception_handler(httpx.HTTPError)
def database_error(_request, _error):
    return JSONResponse(status_code=503, content={"detail": "Supabase is unavailable. Try again."})


@app.get("/", include_in_schema=False)
def agent_view():
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


def rpc_error_code(error):
    """Return the PostgREST error code, such as PT404 from `raise sqlstate 'PT404'`."""
    try:
        return error.response.json().get("code")
    except (ValueError, AttributeError):
        return None


def search_booking(db, booking_id, request):
    bookings = db.select("bookings", booking_id=f"eq.{booking_id}")
    if not bookings:
        raise HTTPException(404, "Booking not found.")
    booking = bookings[0]
    confirmed = db.select("rebookings", booking_id=f"eq.{booking_id}")
    if confirmed:
        return {"booking_id": booking_id, "options": [], "confirmed_rebooking": confirmed[0]}
    flights = db.select(
        "flights", origin_airport=f"eq.{booking['origin_airport']}",
        destination_airport=f"eq.{booking['destination_airport']}",
    )
    return suggest(booking, flights, request.model_dump())


@app.post("/api/bookings/{booking_id}/options")
def options(booking_id: str, request: Search, db: Database):
    result = search_booking(db, booking_id, request)
    return enrich(result) if "booking" in result else result


@app.post("/api/bookings/{booking_id}/confirm", status_code=201)
def confirm(booking_id: str, request: Confirm, db: Database):
    result = search_booking(db, booking_id, request)
    option = next((item for item in result["options"] if item["option_id"] == request.option_id), None)
    message = "This booking was already confirmed." if "confirmed_rebooking" in result else (
        "This option is no longer available. Review the refreshed options."
    )
    if option:
        try:
            return db.rpc("confirm_rebooking", {
                "p_booking_id": booking_id, "p_request_date": request.request_date.isoformat(),
                "p_departure_date": request.requested_departure_date.isoformat() if request.requested_departure_date else None,
                "p_allocations": [
                    {key: flight[key] for key in ("flight_no", "seats", "use_adjacent")}
                    for flight in option["flights"]
                ],
                "p_agent_note": request.agent_note,
            })
        except httpx.HTTPStatusError as exc:
            code = rpc_error_code(exc)
            if code == "PT404":
                raise HTTPException(404, "Booking not found.") from exc
            if code != "PT422" and exc.response.status_code != 409:
                raise
            result = search_booking(db, booking_id, request)
            if "confirmed_rebooking" in result:
                message = "This booking was already confirmed."
            elif code == "PT422":
                message = "The selected option could not be confirmed. Review the refreshed options."
            else:
                message = "Flight availability changed. Review the refreshed options."
    return JSONResponse(status_code=409, content=jsonable_encoder({"detail": message, "refreshed": result}))
