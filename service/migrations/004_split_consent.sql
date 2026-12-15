-- Requires 003_waiting_queue.sql: confirm_rebooking refuses bookings that have a booking_decisions row.
begin;

-- Fails (and rolls back) here if 003 has not been applied.
select 'public.booking_decisions'::regclass;

drop function public.confirm_rebooking(text, date, date, jsonb, text);

create function public.confirm_rebooking(
    p_booking_id text, p_request_date date, p_departure_date date,
    p_allocations jsonb, p_agent_note text,
    p_customer_split_consent boolean default false
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    booking public.bookings%rowtype;
    confirmed public.rebookings%rowtype;
    allocation record;
    flight public.flights%rowtype;
    allocations_count integer;
    seats_booked bigint;
    unique_flights integer;
    new_reference uuid := gen_random_uuid();
    recorded_at timestamptz := clock_timestamp();
    stored_flights jsonb := '[]'::jsonb;
    waiver_line text;
    documentation text;
    draft text;
    must_sit_together boolean;
    is_split boolean;
    has_split_consent boolean;
begin
    select * into booking from public.bookings where booking_id = p_booking_id for update;
    if not found then
        raise sqlstate 'PT404' using message = 'Booking not found.';
    end if;
    if exists (select 1 from public.rebookings where booking_id = p_booking_id) then
        raise sqlstate 'PT409' using message = 'This booking was already confirmed.';
    end if;
    if exists (select 1 from public.booking_decisions where booking_id = p_booking_id) then
        raise sqlstate 'PT409' using message = 'This booking was already resolved.';
    end if;
    if p_request_date is null or p_request_date > date '2026-11-23'
       or booking.cancellation_time::date not between date '2026-11-15' and date '2026-11-18'
       or not array[booking.origin_airport, booking.destination_airport]
            && array['DEN','MDW','LAS','PHX','BWI','HOU','DAL','LAX','OAK','SAN','STL','MCO','BNA','SMF'] then
        raise sqlstate 'PT409' using message = 'The request is outside the storm scope.';
    end if;

    if jsonb_typeof(p_allocations) is distinct from 'array' then
        raise sqlstate 'PT422' using message = 'Expected a list of flight allocations.';
    end if;
    select count(*), sum(seats), count(distinct flight_no)
    into allocations_count, seats_booked, unique_flights
    from jsonb_to_recordset(p_allocations) as leg(flight_no text, seats integer);
    if allocations_count = 0 or seats_booked is distinct from booking.party_size
       or unique_flights != allocations_count then
        raise sqlstate 'PT422' using message = 'The allocation must seat the party on distinct flights.';
    end if;
    must_sit_together := lower(coalesce(booking.agent_note, '')) like '%must sit together%';
    -- The party is split when it spans flights or any allocation lacks adjacent seats.
    -- Consent only matters for a split party; otherwise it is ignored.
    is_split := allocations_count > 1 or exists (
        select 1 from jsonb_to_recordset(p_allocations) as leg(use_adjacent boolean)
        where leg.use_adjacent is false
    );
    has_split_consent := p_customer_split_consent is true and is_split;
    if must_sit_together and not has_split_consent and exists (
        select 1 from jsonb_to_recordset(p_allocations) as leg(use_adjacent boolean)
        where leg.use_adjacent is false
    ) then
        raise sqlstate 'PT409' using message = 'The party must sit together.';
    end if;
    if must_sit_together and allocations_count != 1 then
        if not has_split_consent then
            raise sqlstate 'PT409' using message = 'The party must sit together.';
        end if;
        -- The lead travels with a largest group that has an adjacent assignment.
        if not exists (
            select 1
            from jsonb_to_recordset(p_allocations) as leg(seats integer, use_adjacent boolean)
            where leg.use_adjacent is true
              and leg.seats = (select max(group_size.seats)
                               from jsonb_to_recordset(p_allocations) as group_size(seats integer))
        ) then
            raise sqlstate 'PT409' using message = 'The lead group requires adjacent seats.';
        end if;
    end if;
    if booking.waiver_eligible then
        waiver_line := 'STORM WAIVER DEN NOV26 ' || booking.booking_id;
    end if;

    -- Acquire flight locks in the same order for every booking.
    for allocation in
        select * from jsonb_to_recordset(p_allocations) as leg(flight_no text, seats integer, use_adjacent boolean)
        order by flight_no
    loop
        if allocation.seats is null or allocation.seats <= 0 or allocation.use_adjacent is null then
            raise sqlstate 'PT422' using message = 'Every flight needs a positive seat count and seating type.';
        end if;
        update public.flights
        -- Assume every seat taken comes out of the largest adjacent block, whether or not the party
        -- sits together, so the stored block never overstates what is left. SET reads the old row.
        set open_seats_total = open_seats_total - allocation.seats,
            open_seats_adjacent_max = least(
                open_seats_total - allocation.seats,
                greatest(0, open_seats_adjacent_max - allocation.seats)
            )
        where flight_no = allocation.flight_no
          and origin_airport = booking.origin_airport and destination_airport = booking.destination_airport
          and flight_status in ('scheduled', 'delayed')
          and departure_datetime >= booking.earliest_acceptable_departure
          and (p_departure_date is null or departure_datetime::date = p_departure_date)
          and (not booking.waiver_eligible or departure_datetime::date between date '2026-11-18' and date '2026-11-23')
          and (lower(coalesce(booking.agent_note, '')) not like '%land before 9pm local%'
            or arrival_datetime < departure_datetime::date + time '21:00')
          and (not must_sit_together or has_split_consent or allocation.use_adjacent)
          and open_seats_total >= allocation.seats
          and (not allocation.use_adjacent or open_seats_adjacent_max >= allocation.seats)
        returning * into flight;
        if not found then
            raise sqlstate 'PT409' using message = 'Flight availability changed. Review the refreshed options.';
        end if;

        documentation := concat_ws(E'\n',
            format('Old flight %s; new flight %s; recorded %s; storm waiver %s.',
                booking.cancelled_flight_no, flight.flight_no, recorded_at,
                case when booking.waiver_eligible then 'applied' else 'not applied' end),
            waiver_line,
            case when allocations_count > 1 then (
                select 'Other flight record(s): ' || string_agg(new_reference::text || '/' || leg.flight_no, ', ' order by leg.flight_no)
                from jsonb_to_recordset(p_allocations) as leg(flight_no text)
                where leg.flight_no != allocation.flight_no
            ) end,
            nullif(btrim(p_agent_note), '')
        );
        stored_flights := stored_flights || jsonb_build_array(jsonb_strip_nulls(jsonb_build_object(
            'flight_no', flight.flight_no, 'seats', allocation.seats, 'use_adjacent', allocation.use_adjacent,
            'departure_datetime', flight.departure_datetime, 'arrival_datetime', flight.arrival_datetime,
            'open_seats_total', flight.open_seats_total, 'open_seats_adjacent_max', flight.open_seats_adjacent_max,
            'record_reference', new_reference::text || '/' || flight.flight_no,
            'waiver_line', waiver_line, 'documentation', documentation
        )));
    end loop;

    select string_agg(leg.value->>'documentation', E'\n\n' order by leg.ordinality)
    into draft
    from jsonb_array_elements(stored_flights) with ordinality as leg(value, ordinality);
    if has_split_consent then
        draft := concat_ws(E'\n\n', draft, 'Agent confirmed customer consent to split seating and that each child travels with a parent or guardian (3.5).');
    end if;
    insert into public.rebookings
        (booking_id, rebooking_id, confirmed_at, request_date, waiver_eligible, flights, booking_note)
    values (p_booking_id, new_reference, recorded_at, p_request_date, booking.waiver_eligible, stored_flights, draft)
    returning * into confirmed;
    return to_jsonb(confirmed);
end;
$$;

revoke all on function public.confirm_rebooking(text, date, date, jsonb, text, boolean) from public, anon, authenticated;
grant execute on function public.confirm_rebooking(text, date, date, jsonb, text, boolean) to service_role;
commit;
