"""Read-only ranking reports using the service's live Supabase client."""

import argparse
from collections import defaultdict
from datetime import time

import httpx

from .database import Supabase
from .ranking import flight_rejections
from .suggestions import proposal, request_date, route, status_for


def family_report(booking, flights, when):
    candidates = [flight for flight in flights if route(flight) == route(booking)]
    result = proposal(booking, candidates, when)
    top = next(iter(result["options"]), None)
    note = (booking["agent_note"] or "").lower()
    limit = time(21) if "land before 9pm local" in note else None
    usable = [
        flight for flight in candidates
        if result.get("routing") != "Revenue Management"
        and not flight_rejections(booking, flight, arrival_limit=limit)
    ]
    triples = [f["flight_no"] for f in usable if f["open_seats_adjacent_max"] == 3]
    pairs = [
        f"{lead['flight_no']}+{other['flight_no']}"
        for lead in usable if lead["open_seats_adjacent_max"] >= 3
        for other in usable if lead["flight_no"] != other["flight_no"]
    ]
    permitted = []
    for option in result["options"]:
        if option["seating_tier"] == 3 and sorted(leg["seats"] for leg in option["flights"]) == [1, 3]:
            lead = next(leg for leg in option["flights"] if leg["includes_lead"])
            other = next(leg for leg in option["flights"] if not leg["includes_lead"])
            permitted.append(f"{lead['flight_no']}+{other['flight_no']}")
    legs = [
        f"{leg['flight_no']}/{leg['open_seats_total']}/{leg['open_seats_adjacent_max']}/{leg['seats']}"
        for leg in top["flights"]
    ] if top else []
    return {
        "booking": booking["booking_id"], "status": status_for(result["options"]),
        "tier": top["seating_tier"] if top else "none",
        "flight/open/adjacent/assigned": ",".join(legs), "exactly_3": ",".join(triples),
        "inventory_3+1": ",".join(pairs), "permitted_3+1": ",".join(permitted),
    }


def all_bookings_report(bookings, flights, confirmed, when):
    by_route = defaultdict(list)
    for flight in flights:
        by_route[route(flight)].append(flight)
    counts = dict.fromkeys((
        "ready_to_confirm", "split_party_confirm tier 2", "split_party_confirm tier 3",
        "no_option_found revenue_management", "no_option_found customer_decision_needed",
    ), 0)
    tier_three_flights = set()
    results = {}
    for booking in bookings:
        result = proposal(booking, by_route[route(booking)], when)
        options = result["options"]
        results[booking["booking_id"]] = options
        status = status_for(options)
        if status == "split_party_confirm":
            status += f" tier {options[0]['seating_tier']}"
        elif status == "no_option_found":
            outcome = "revenue_management" if result.get("routing") == "Revenue Management" else "customer_decision_needed"
            status += f" {outcome}"
        counts[status] += 1
        tier_three_flights.update(
            leg["flight_no"] for option in options if option["seating_tier"] == 3 for leg in option["flights"]
        )

    print(f"Supabase / request date {when} / {len(bookings)} bookings / {len(flights)} flights")
    for status, count in counts.items():
        print(f"{status}: {count}")
    print(f"Already confirmed: {len(confirmed)}")
    print(f"Flights across all tier 3 options: {len(tier_three_flights)}")
    for booking_id in ("BKG-10037", "BKG-10050"):
        options = results.get(booking_id, [])
        if options:
            used = {leg["flight_no"] for option in options for leg in option["flights"]}
            print(f"{booking_id} top={options[0]['option_id']} tier={options[0]['seating_tier']} "
                  f"confirmed={booking_id in confirmed} tier_3_overlap={sorted(used & tier_three_flights)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="Show status counts for every booking and test flight overlap.")
    args = parser.parse_args()
    when = request_date()
    db = Supabase()
    with db.client:
        url = db.client.base_url
        if (url.scheme, url.host, url.port) != ("https", "kctcruyemwsvbqetlvhx.supabase.co", None):
            raise SystemExit("The configured Supabase endpoint differs from the approved HTTPS endpoint.")
        try:
            filters = {} if args.all else {"party_size": "eq.4"}
            bookings = db.select_all("bookings", order="booking_id", **filters)
            flights = db.select_all("flights", order="flight_no")
            confirmed = {row["booking_id"] for row in db.select_all("rebookings", order="booking_id", select="booking_id")}
        except httpx.HTTPError as error:
            raise SystemExit(f"Supabase read failed ({type(error).__name__}).") from error

    if args.all:
        all_bookings_report(bookings, flights, confirmed, when)
        return

    print(f"Supabase / request date {when} / {len(bookings)} families / {len(flights)} flights")
    for booking in bookings:
        row = family_report(booking, flights, when)
        row["confirmed"] = "yes" if booking["booking_id"] in confirmed else "no"
        print("  ".join(f"{key}={value or '-'}" for key, value in row.items()))


if __name__ == "__main__":
    main()
