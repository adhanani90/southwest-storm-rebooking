from datetime import date
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, StrictBool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .database import Supabase
from .explanations import enrich
from .ranking import suggest
from .suggestions import (
    GenerationError, current_suggestion, proposal, queue_generation, refresh_invalid,
    request_date, route_flights, waiting_rows,
)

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


class ConfirmWaiting(BaseModel):
    generated_at: str = Field(min_length=1)
    option_id: str | None = None
    customer_split_consent: StrictBool = False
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


@app.exception_handler(GenerationError)
def generation_error(_request, error):
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.get("/", include_in_schema=False)
def agent_view():
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


def rpc_error_code(error):
    """Return the PostgREST error code, such as PT404 from `raise sqlstate 'PT404'`."""
    try:
        return error.response.json().get("code")
    except (ValueError, AttributeError):
        return None


def rpc_error_message(error):
    try:
        return error.response.json().get("message", "")
    except (ValueError, AttributeError):
        return ""


def record_flight_confirmation(db, booking_id, when, option, agent_note="", departure_date=None, *, customer_split_consent=False):
    parameters = {
        "p_booking_id": booking_id, "p_request_date": when.isoformat(),
        "p_departure_date": departure_date.isoformat() if departure_date else None,
        "p_allocations": [
            {key: flight[key] for key in ("flight_no", "seats", "use_adjacent")}
            for flight in option["flights"]
        ],
        "p_agent_note": agent_note,
    }
    if customer_split_consent:
        parameters["p_customer_split_consent"] = True
    return db.rpc("confirm_rebooking", parameters)


@app.get("/api/waiting-bookings")
def waiting_bookings(db: Database, background: BackgroundTasks):
    when = request_date()
    rows, stale = waiting_rows(db, when)
    queue_generation(background, stale, when)
    return {"request_date": when, "bookings": rows}


@app.post("/api/suggestions/generate", status_code=202)
def generate_suggestions(db: Database, background: BackgroundTasks, failed_only: bool = False):
    when = request_date()
    rows, _ = waiting_rows(db, when)
    failed = [row["booking_id"] for row in rows if row["state"] == "error"]
    if failed_only or failed:
        return {"queued": queue_generation(background, failed, when, failed_only=True)}
    ids = [row["booking_id"] for row in rows if row["state"] in {"pending", "refreshing"}]
    return {"queued": queue_generation(background, ids, when)}


@app.post("/api/waiting-bookings/{booking_id}/retry", status_code=202)
def retry_suggestion(booking_id: str, db: Database, background: BackgroundTasks):
    when = request_date()
    rows, _ = waiting_rows(db, when)
    row = next((row for row in rows if row["booking_id"] == booking_id), None)
    if row is None:
        raise HTTPException(404, "Booking is no longer in the waiting list.")
    if row["state"] not in {"error", "pending"}:
        return {"queued": 0}
    return {"queued": queue_generation(background, [booking_id], when, failed_only=row["state"] == "error")}


@app.post("/api/waiting-bookings/{booking_id}/confirm", status_code=201)
def confirm_waiting(booking_id: str, request: ConfirmWaiting, db: Database, background: BackgroundTasks):
    when = request_date()
    if db.select("rebookings", booking_id=f"eq.{booking_id}") or db.select("booking_decisions", booking_id=f"eq.{booking_id}"):
        raise HTTPException(409, "This booking was already resolved.")
    bookings = db.select("bookings", booking_id=f"eq.{booking_id}")
    if not bookings:
        raise HTTPException(404, "Booking not found.")
    saved = db.select("rebooking_suggestions", booking_id=f"eq.{booking_id}")
    booking = bookings[0]
    current = current_suggestion(saved[0] if saved else None, proposal(booking, route_flights(db, booking), when), when)
    if not current:
        queue_generation(background, [booking_id], when)
        return JSONResponse(status_code=409, content={"detail": "Inventory changed. Refreshing the stored suggestion."})
    if current["generated_at"] != request.generated_at:
        raise HTTPException(409, "The suggestion changed. Review the updated options.")
    try:
        if current["status"] == "no_option_found":
            if request.option_id is not None:
                raise HTTPException(409, "There is no flight option to confirm.")
            record = db.rpc("record_booking_decision", {
                "p_booking_id": booking_id, "p_generated_at": current["generated_at"],
            })
        else:
            option = next((item for item in current["options"] if item["option_id"] == request.option_id), None)
            if option is None:
                raise HTTPException(409, "Select an available option before confirming.")
            split = option["seating_tier"] > 1
            if split and not request.customer_split_consent:
                raise HTTPException(422, "Confirm that the customer agreed to split and each child travels with a parent or guardian (3.5).")
            record = record_flight_confirmation(
                db, booking_id, when, option, request.agent_note,
                customer_split_consent=split and request.customer_split_consent,
            )
    except httpx.HTTPStatusError as exc:
        code = rpc_error_code(exc)
        if code == "PT404":
            raise HTTPException(404, "Booking not found.") from exc
        if code == "PT422":
            raise HTTPException(422, "The selected seating assignment could not be recorded. Review the option.") from exc
        if code != "PT409" and exc.response.status_code != 409:
            raise
        background.add_task(refresh_invalid, when)
        message = "The booking changed. Review the waiting list."
        if rpc_error_message(exc).startswith("Flight availability changed"):
            message = "Flight availability changed. Refreshing this booking’s options."
        return JSONResponse(status_code=409, content={"detail": message})
    if current["status"] != "no_option_found":
        background.add_task(refresh_invalid, when)
    return record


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
            return record_flight_confirmation(db, booking_id, request.request_date, option, request.agent_note,
                                              request.requested_departure_date)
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
