import argparse
import csv
import json
import re
import subprocess
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .database import ROOT, Supabase


def local_datetime(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?", value):
        raise ValueError("expected a local datetime without a timezone")
    return datetime.fromisoformat(value).isoformat()


def boolean(value):
    return {"true": True, "false": False}[value.lower()]


def money(value):
    amount = Decimal(value)
    if not amount.is_finite() or not 0 <= amount < 10**10 or amount != amount.quantize(Decimal("0.01")):
        raise ValueError("expected a nonnegative dollar amount with at most two decimal places")
    return str(amount)


def airport(value):
    if not re.fullmatch(r"[A-Z]{3}", value):
        raise ValueError("expected a three-letter airport code")
    return value


BOOKING_FIELDS = {
    "booking_id": str, "party_size": int, "lead_passenger_name": str,
    "cancelled_flight_no": str, "origin_airport": airport, "destination_airport": airport,
    "scheduled_departure": local_datetime, "cancellation_time": local_datetime,
    "fare_class": str, "fare_paid_usd": money, "waiver_eligible": boolean,
    "onward_connection_flight_no": str, "has_checked_bags": boolean,
    "needs_wheelchair_assist": boolean, "travels_with_infant": boolean,
    "loyalty_tier": str, "hotel_voucher_issued": boolean,
    "earliest_acceptable_departure": local_datetime, "agent_note": str,
}
FLIGHT_FIELDS = {
    "flight_no": str, "origin_airport": airport, "destination_airport": airport,
    "departure_datetime": local_datetime, "arrival_datetime": local_datetime,
    "aircraft_type": str, "open_seats_total": int, "open_seats_adjacent_max": int,
    "fare_class_open": str, "base_fare_usd": money, "flight_status": str,
    "weather_risk_flag": boolean,
}
BOOKING_OPTIONAL = {
    "lead_passenger_name", "scheduled_departure", "onward_connection_flight_no",
    "has_checked_bags", "loyalty_tier", "hotel_voucher_issued", "agent_note",
}


def find_csv(data_dir, stem):
    canonical = data_dir / f"{stem}.csv"
    if canonical.is_file():
        return canonical
    matches = sorted(data_dir.glob(f"{stem}_*.csv"))
    if len(matches) != 1:
        raise ValueError(f"Expected {canonical.name} or one suffixed copy in {data_dir}.")
    return matches[0]


def read_rows(path, key, fields, optional):
    accepted, rejected, seen = [], [], set()
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if sorted(reader.fieldnames or []) != sorted(fields):
            raise ValueError(f"{path.name}: unexpected CSV headers.")
        for source_row in reader:
            issues, row = [], {}
            identifier = (source_row[key] or "").strip() or "(missing ID)"
            for field, convert in fields.items():
                value = (source_row[field] or "").strip()
                if not value:
                    row[field] = None
                    if field not in optional:
                        issues.append(f"missing {field}")
                    continue
                try:
                    row[field] = convert(value)
                except (ValueError, KeyError, InvalidOperation):
                    issues.append(f"invalid {field}")
            if None in source_row:
                issues.append("extra CSV fields")
            if identifier in seen:
                issues.append(f"duplicate {key}")
            if not issues and key == "booking_id" and not 0 < row["party_size"] < 2**31:
                issues.append("invalid party_size")
            if not issues and key == "flight_no":
                if not 0 <= row["open_seats_adjacent_max"] <= row["open_seats_total"] < 2**31:
                    issues.append("invalid seat counts")
                if row["flight_status"] not in {"scheduled", "delayed", "cancelled"}:
                    issues.append("invalid flight_status")
            if issues:
                rejected.append(f"{path.name} row {reader.line_num} ({identifier}): {', '.join(issues)}")
            else:
                accepted.append(row)
                seen.add(identifier)
    return accepted, rejected


def load_data(data_dir=ROOT / "data"):
    bookings, booking_errors = read_rows(
        find_csv(data_dir, "cancelled_bookings_denver_storm"),
        "booking_id", BOOKING_FIELDS, BOOKING_OPTIONAL,
    )
    flights, flight_errors = read_rows(
        find_csv(data_dir, "flight_seat_availability"), "flight_no", FLIGHT_FIELDS, {"aircraft_type"},
    )
    return bookings, flights, booking_errors + flight_errors


def main():
    parser = argparse.ArgumentParser(description="Validate and seed bookings and flight inventory.")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--validate-only", action="store_true")
    mode.add_argument("--psql", action="store_true", help="Use psql and its PG* connection settings.")
    args = parser.parse_args()
    try:
        bookings, flights, rejected = load_data(args.data_dir)
        for issue in rejected:
            print(f"Rejected {issue}")
        print(f"Validated {len(bookings)} bookings and {len(flights)} flights. Rejected {len(rejected)} rows.")
        if args.validate_only:
            return 0
        if args.psql:
            # Quote JSON as SQL literals. JSON is ASCII-escaped, and psql reads from stdin.
            values = ["'" + json.dumps(rows).replace("'", "''") + "'::jsonb" for rows in (bookings, flights)]
            result = subprocess.run(
                ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1"],
                input="set standard_conforming_strings = on;\n"
                      + f"select public.seed_rebooking_data({', '.join(values)});\n",
                text=True, capture_output=True, check=True,
            )
            counts = json.loads(result.stdout)
        else:
            db = Supabase()
            with db.client:
                counts = db.rpc("seed_rebooking_data", {"p_bookings": bookings, "p_flights": flights})
        print(f"Inserted {counts['bookings_inserted']} bookings and {counts['flights_inserted']} flights.")
        return 0
    except httpx.HTTPStatusError as exc:
        print(f"Seed RPC failed (HTTP {exc.response.status_code}). Check the migration and server key.", file=sys.stderr)
    except subprocess.CalledProcessError as exc:
        print(f"psql seed failed with exit code {exc.returncode}. Check the connection and migration.", file=sys.stderr)
    except (OSError, RuntimeError, ValueError, httpx.RequestError) as exc:
        print(f"Seed failed: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
