begin;

create table public.rebooking_suggestions (
    booking_id text primary key references public.bookings (booking_id),
    status text not null check (status in ('ready_to_confirm', 'split_party_confirm', 'no_option_found')),
    options jsonb not null check (jsonb_typeof(options) = 'array'),
    approval_options jsonb not null default '[]'::jsonb check (jsonb_typeof(approval_options) = 'array'),
    model_reason text,
    model_id text,
    generated_at timestamptz not null,
    request_date date not null,
    routing text check (routing in ('Agent', 'Revenue Management')),
    routing_reason text,
    routing_clause text,
    check (approval_options = '[]'::jsonb or
        (status = 'no_option_found' and routing = 'Agent' and model_id is not null and model_reason is not null)),
    check (
        (status = 'no_option_found' and options = '[]'::jsonb
            and routing is not null and routing_reason is not null and routing_clause is not null)
        or (status <> 'no_option_found' and options <> '[]'::jsonb and routing is null
            and model_reason is not null and model_id is not null)
    )
);

create table public.booking_decisions (
    booking_id text primary key references public.bookings (booking_id),
    outcome_type text not null check (outcome_type in ('revenue_management', 'customer_decision_needed')),
    reason text not null,
    clause text not null,
    recorded_at timestamptz not null default now()
);

alter table public.rebooking_suggestions enable row level security;
alter table public.booking_decisions enable row level security;
revoke all on public.rebooking_suggestions, public.booking_decisions from public, anon, authenticated, service_role;
grant select, insert, update on public.rebooking_suggestions to service_role;
grant select on public.booking_decisions to service_role;

create function public.record_booking_decision(p_booking_id text, p_generated_at timestamptz)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    suggestion public.rebooking_suggestions%rowtype;
    decision public.booking_decisions%rowtype;
begin
    perform 1 from public.bookings where booking_id = p_booking_id for update;
    if not found then
        raise sqlstate 'PT404' using message = 'Booking not found.';
    end if;
    if exists (select 1 from public.rebookings where booking_id = p_booking_id)
       or exists (select 1 from public.booking_decisions where booking_id = p_booking_id) then
        raise sqlstate 'PT409' using message = 'This booking was already resolved.';
    end if;

    select * into suggestion from public.rebooking_suggestions
    where booking_id = p_booking_id and generated_at = p_generated_at and status = 'no_option_found'
    for update;
    if not found then
        raise sqlstate 'PT409' using message = 'The suggestion changed. Review the waiting list.';
    end if;

    insert into public.booking_decisions (booking_id, outcome_type, reason, clause)
    values (p_booking_id,
        case when suggestion.routing = 'Revenue Management' then 'revenue_management'
             else 'customer_decision_needed' end,
        suggestion.routing_reason, suggestion.routing_clause)
    returning * into decision;
    return to_jsonb(decision);
end;
$$;

revoke all on function public.record_booking_decision(text, timestamptz) from public, anon, authenticated;
grant execute on function public.record_booking_decision(text, timestamptz) to service_role;

commit;
