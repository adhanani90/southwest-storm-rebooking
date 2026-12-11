begin;

create table public.bookings (
    booking_id text primary key,
    party_size integer not null check (party_size > 0),
    lead_passenger_name text,
    cancelled_flight_no text not null,
    origin_airport text not null,
    destination_airport text not null,
    scheduled_departure timestamp,
    cancellation_time timestamp not null,
    fare_class text not null,
    fare_paid_usd numeric(12, 2) not null check (fare_paid_usd >= 0),
    waiver_eligible boolean not null,
    onward_connection_flight_no text,
    has_checked_bags boolean,
    needs_wheelchair_assist boolean not null,
    travels_with_infant boolean not null,
    loyalty_tier text,
    hotel_voucher_issued boolean,
    earliest_acceptable_departure timestamp not null,
    agent_note text
);

create table public.flights (
    flight_no text primary key,
    origin_airport text not null,
    destination_airport text not null,
    departure_datetime timestamp not null,
    arrival_datetime timestamp not null,
    aircraft_type text,
    open_seats_total integer not null check (open_seats_total >= 0),
    open_seats_adjacent_max integer not null
        check (open_seats_adjacent_max between 0 and open_seats_total),
    fare_class_open text not null,
    base_fare_usd numeric(12, 2) not null check (base_fare_usd >= 0),
    flight_status text not null check (flight_status in ('scheduled', 'delayed', 'cancelled')),
    weather_risk_flag boolean not null
);

create index flights_route on public.flights (origin_airport, destination_airport);

create table public.rebookings (
    booking_id text primary key references public.bookings (booking_id),
    rebooking_id uuid not null unique default gen_random_uuid(),
    confirmed_at timestamptz not null default now(),
    request_date date not null,
    waiver_eligible boolean not null,
    flights jsonb not null check (jsonb_typeof(flights) = 'array'),
    booking_note text not null
);

alter table public.bookings enable row level security;
alter table public.flights enable row level security;
alter table public.rebookings enable row level security;

revoke all on public.bookings, public.flights, public.rebookings from public, anon, authenticated, service_role;
grant select on public.bookings, public.flights, public.rebookings to service_role;

create function public.seed_rebooking_data(p_bookings jsonb, p_flights jsonb)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    booking_count integer;
    flight_count integer;
begin
    insert into public.bookings
    select * from jsonb_populate_recordset(null::public.bookings, p_bookings)
    on conflict (booking_id) do nothing;
    get diagnostics booking_count = row_count;

    insert into public.flights
    select * from jsonb_populate_recordset(null::public.flights, p_flights)
    on conflict (flight_no) do nothing;
    get diagnostics flight_count = row_count;

    return jsonb_build_object('bookings_inserted', booking_count, 'flights_inserted', flight_count);
end;
$$;

revoke all on function public.seed_rebooking_data(jsonb, jsonb) from public, anon, authenticated;
grant execute on function public.seed_rebooking_data(jsonb, jsonb) to service_role;
commit;
