"""Print a transaction for resetting the seeded storm data in the Supabase SQL Editor."""

import argparse
import json
from pathlib import Path

from .database import ROOT
from .seed import load_data


def sql_json(rows):
    return "'" + json.dumps(rows).replace("'", "''") + "'::jsonb"


def reset_sql(bookings, flights):
    if not bookings or not flights:
        raise ValueError("The seed CSVs must contain valid bookings and flights.")
    booking_ids = [{"booking_id": booking["booking_id"]} for booking in bookings]
    baseline = [
        {field: flight[field] for field in ("flight_no", "open_seats_total", "open_seats_adjacent_max")}
        for flight in flights
    ]
    return f"""begin;
set local standard_conforming_strings = on;

create temp table reset_booking_ids on commit drop as
select * from jsonb_to_recordset({sql_json(booking_ids)}) as row(booking_id text);
create temp table reset_flight_counts on commit drop as
select * from jsonb_to_recordset({sql_json(baseline)})
    as row(flight_no text, open_seats_total integer, open_seats_adjacent_max integer);

lock table public.bookings, public.flights, public.rebookings,
    public.booking_decisions, public.rebooking_suggestions in exclusive mode;

do $$
begin
    if exists (
        select 1 from reset_booking_ids baseline
        left join public.bookings live using (booking_id) where live.booking_id is null
    ) or exists (
        select 1 from reset_flight_counts baseline
        left join public.flights live using (flight_no) where live.flight_no is null
    ) then
        raise exception 'The database is missing seeded bookings or flights. Reset cancelled.';
    end if;

    if exists (
        select 1 from public.rebookings rebooking
        cross join lateral jsonb_to_recordset(rebooking.flights) as leg(flight_no text)
        left join reset_booking_ids booking_seed on booking_seed.booking_id = rebooking.booking_id
        left join reset_flight_counts flight_seed on flight_seed.flight_no = leg.flight_no
        where (booking_seed.booking_id is null) <> (flight_seed.flight_no is null)
    ) then
        raise exception 'A rebooking crosses the seed-data boundary. Reset cancelled.';
    end if;
end $$;

with removed_rebookings as (
    delete from public.rebookings live using reset_booking_ids baseline
    where live.booking_id = baseline.booking_id returning live.booking_id
), removed_decisions as (
    delete from public.booking_decisions live using reset_booking_ids baseline
    where live.booking_id = baseline.booking_id returning live.booking_id
), removed_suggestions as (
    delete from public.rebooking_suggestions live using reset_booking_ids baseline
    where live.booking_id = baseline.booking_id returning live.booking_id
), restored_flights as (
    update public.flights live
    set open_seats_total = baseline.open_seats_total,
        open_seats_adjacent_max = baseline.open_seats_adjacent_max
    from reset_flight_counts baseline
    where live.flight_no = baseline.flight_no
      and (live.open_seats_total, live.open_seats_adjacent_max)
          is distinct from (baseline.open_seats_total, baseline.open_seats_adjacent_max)
    returning live.flight_no
)
select (select count(*) from removed_rebookings) as rebookings_deleted,
       (select count(*) from removed_decisions) as booking_decisions_deleted,
       (select count(*) from removed_suggestions) as suggestions_deleted,
       (select count(*) from restored_flights) as flights_restored,
       (select count(*) from reset_flight_counts) as baseline_flights;

commit;"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    try:
        bookings, flights, _ = load_data(args.data_dir)
        print(reset_sql(bookings, flights))
    except (OSError, ValueError) as error:
        parser.exit(1, f"Cannot prepare reset SQL: {error}\n")


if __name__ == "__main__":
    main()
