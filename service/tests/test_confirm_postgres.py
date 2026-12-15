import json
import os
import subprocess
from datetime import date
from time import monotonic, sleep
from uuid import uuid4

import pytest

from service.ranking import suggest

pytestmark = pytest.mark.skipif(
    os.getenv("STORM_TEST_POSTGRES") != "1",
    reason="Set STORM_TEST_POSTGRES=1 and point PG* settings at a disposable migrated database.",
)
PSQL = ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1"]


def sql(statement, *, check=True):
    return subprocess.run(PSQL + ["-c", statement], capture_output=True, text=True, check=check, timeout=10)


def confirmation(booking, legs, consent=None):
    payload = json.dumps([
        {"flight_no": flight, "seats": seats, "use_adjacent": adjacent}
        for flight, seats, adjacent in legs
    ])
    consent_arg = "" if consent is None else f", {str(consent).lower()}"
    return f"select public.confirm_rebooking('{booking}', '2026-11-18', null, '{payload}'::jsonb, 'Agent reviewed.'{consent_arg});"


@pytest.fixture
def records():
    prefix = uuid4().hex[:12]
    first, second, split = [f"{prefix}-booking-{n}" for n in (1, 2, 3)]
    flight_a, flight_b = [f"{prefix}-flight-{n}" for n in (1, 2)]
    sql(f"""
        insert into public.bookings
            (booking_id, party_size, cancelled_flight_no, origin_airport, destination_airport,
             cancellation_time, fare_class, fare_paid_usd, waiver_eligible, needs_wheelchair_assist,
             travels_with_infant, earliest_acceptable_departure)
        select id, seats, 'OLD', 'DEN', 'MCO', '2026-11-15 08:00', 'Anytime', 400, waiver,
               false, false, '2026-11-18 10:00'
        from (values ('{first}', 2, true), ('{second}', 2, false), ('{split}', 4, true))
            as data(id, seats, waiver);

        insert into public.flights
            (flight_no, origin_airport, destination_airport, departure_datetime, arrival_datetime,
             open_seats_total, open_seats_adjacent_max, fare_class_open, base_fare_usd, flight_status, weather_risk_flag)
        select id, 'DEN', 'MCO', '2026-11-18 10:00', '2026-11-18 15:00', total, adjacent,
               'Anytime', 210, 'scheduled', false
        from (values ('{flight_a}', 2, 2), ('{flight_b}', 2, 1)) as data(id, total, adjacent);
    """)
    try:
        yield first, second, split, flight_a, flight_b
    finally:
        sql(f"""
            delete from public.rebookings where booking_id in ('{first}', '{second}', '{split}');
            delete from public.booking_decisions where booking_id in ('{first}', '{second}', '{split}');
            delete from public.bookings where booking_id in ('{first}', '{second}', '{split}');
            delete from public.flights where flight_no in ('{flight_a}', '{flight_b}');
        """)


def test_two_sessions_compete_for_last_seats(records):
    first, second, _, flight, _ = records
    with subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as winner:
        winner.stdin.write(f"begin;\n{confirmation(first, [(flight, 2, True)])}\n")
        winner.stdin.flush()
        try:
            record = json.loads(winner.stdout.readline())
            assert record["flights"][0]["waiver_line"] == f"STORM WAIVER DEN NOV26 {first}"
            contender = "storm-test-" + second
            with subprocess.Popen(
                PSQL + ["-c", confirmation(second, [(flight, 2, True)])],
                env={**os.environ, "PGAPPNAME": contender}, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            ) as loser:
                deadline = monotonic() + 5
                try:
                    while monotonic() < deadline:
                        waiting = sql(
                            f"select wait_event_type from pg_stat_activity where application_name = '{contender}';"
                        ).stdout.strip()
                        if waiting == "Lock":
                            break
                        sleep(0.05)
                    else:
                        pytest.fail("The second PostgreSQL session did not wait on the flight lock.")
                finally:
                    winner.communicate("commit;\n", timeout=5)
                _, error = loser.communicate(timeout=5)
                assert loser.returncode != 0
                assert "Flight availability changed" in error
        finally:
            if winner.poll() is None:
                winner.communicate("rollback;\n", timeout=5)
    assert sql(f"select open_seats_total, open_seats_adjacent_max from public.flights where flight_no = '{flight}';").stdout.strip() == "0|0"
    assert sql(f"select booking_id from public.rebookings where booking_id in ('{first}', '{second}');").stdout.strip() == first


def test_split_rollback_and_waiver_line_per_flight(records):
    _, _, booking, first, second = records
    sql(f"update public.flights set open_seats_total = 1 where flight_no = '{second}';")
    attempt = sql(confirmation(booking, [(first, 2, True), (second, 2, False)]), check=False)
    assert attempt.returncode != 0
    assert sql(f"select open_seats_total from public.flights where flight_no = '{first}';").stdout.strip() == "2"
    assert sql(f"select count(*) from public.rebookings where booking_id = '{booking}';").stdout.strip() == "0"
    sql(f"update public.flights set open_seats_total = 3 where flight_no = '{second}';")
    record = json.loads(sql(confirmation(booking, [(first, 2, True), (second, 2, False)])).stdout)
    assert len(record["flights"]) == 2
    for leg in record["flights"]:
        assert leg["waiver_line"] == f"STORM WAIVER DEN NOV26 {booking}"
        assert "Other flight record(s):" in leg["documentation"]
    # 3 open with an adjacent block of 1; 2 split-seated passengers leave least(1, max(0, 1 - 2)) = 0.
    assert record["flights"][1]["open_seats_adjacent_max"] == 0


def row(table, key, value):
    return json.loads(sql(f"select row_to_json(t) from public.{table} t where {key} = '{value}';").stdout)


def test_split_seating_shrinks_adjacent_block(records):
    _, _, party_of_four, _, _ = records
    prefix = uuid4().hex[:12]
    party_of_three, flight = f"{prefix}-booking-trio", f"{prefix}-flight-wide"
    sql(f"""
        insert into public.bookings
            (booking_id, party_size, cancelled_flight_no, origin_airport, destination_airport,
             cancellation_time, fare_class, fare_paid_usd, waiver_eligible, needs_wheelchair_assist,
             travels_with_infant, earliest_acceptable_departure)
        values ('{party_of_three}', 3, 'OLD', 'DEN', 'MCO', '2026-11-15 08:00', 'Anytime', 300, true,
                false, false, '2026-11-18 10:00');
        insert into public.flights
            (flight_no, origin_airport, destination_airport, departure_datetime, arrival_datetime,
             open_seats_total, open_seats_adjacent_max, fare_class_open, base_fare_usd, flight_status, weather_risk_flag)
        values ('{flight}', 'DEN', 'MCO', '2026-11-18 10:00', '2026-11-18 15:00', 10, 3,
                'Anytime', 210, 'scheduled', false);
    """)
    try:
        # A block of 3 cannot seat 4 together, so the party of 4 is split-seated.
        sql(confirmation(party_of_four, [(flight, 4, False)]))
        after = row("flights", "flight_no", flight)
        assert (after["open_seats_total"], after["open_seats_adjacent_max"]) == (6, 0)

        options = suggest(row("bookings", "booking_id", party_of_three), [after], {"request_date": date(2026, 11, 18)})
        assert options["options"], "The party of 3 still fits on the flight with split seating."
        assert all(option["seating_tier"] != 1 for option in options["options"])

        attempt = sql(confirmation(party_of_three, [(flight, 3, True)]), check=False)
        assert attempt.returncode != 0 and "Flight availability changed" in attempt.stderr
    finally:
        sql(f"""
            delete from public.rebookings where booking_id in ('{party_of_four}', '{party_of_three}');
            delete from public.bookings where booking_id = '{party_of_three}';
            delete from public.flights where flight_no = '{flight}';
        """)


def test_noncovered_has_no_waiver_line_and_duplicate_fails(records):
    _, booking, _, flight, _ = records
    call = confirmation(booking, [(flight, 2, True)])
    record = json.loads(sql(call).stdout)
    assert "STORM WAIVER DEN NOV26" not in record["booking_note"]
    assert "waiver_line" not in record["flights"][0]
    assert "already confirmed" in sql(call, check=False).stderr


def test_must_sit_together_3_plus_1_requires_consent_and_lead_adjacency(records):
    _, _, booking, lead, other = records
    sql(f"update public.bookings set agent_note = 'Must sit together' where booking_id = '{booking}';")
    sql(f"update public.flights set open_seats_total = 4, open_seats_adjacent_max = 3 where flight_no = '{lead}';")
    split = [(lead, 3, True), (other, 1, False)]
    for consent in (None, False):
        assert "The party must sit together." in sql(confirmation(booking, split, consent), check=False).stderr
    assert "lead group requires adjacent seats" in sql(
        confirmation(booking, [(lead, 3, False), (other, 1, True)], True), check=False,
    ).stderr
    assert row("flights", "flight_no", lead)["open_seats_total"] == 4
    result = json.loads(sql(confirmation(booking, split, True)).stdout)
    assert [leg["seats"] for leg in result["flights"]] == [3, 1]
    assert result["booking_note"].count("Agent confirmed customer consent to split seating") == 1


@pytest.fixture
def single_flight_split(records):
    _, _, booking, flight, _ = records
    sql(f"update public.bookings set agent_note = 'Must sit together' where booking_id = '{booking}';")
    sql(f"update public.flights set open_seats_total = 4 where flight_no = '{flight}';")
    return booking, flight


def test_consent_allows_split_seating_on_one_flight(single_flight_split):
    booking, flight = single_flight_split
    result = json.loads(sql(confirmation(booking, [(flight, 4, False)], True)).stdout)
    assert len(result["flights"]) == 1 and result["flights"][0]["seats"] == 4
    assert not result["flights"][0]["use_adjacent"]
    assert "Agent confirmed customer consent to split seating" in result["booking_note"]
    assert row("flights", "flight_no", flight)["open_seats_total"] == 0


def test_one_flight_split_seating_fails_without_consent(single_flight_split):
    booking, flight = single_flight_split
    for consent in (None, False):
        result = sql(confirmation(booking, [(flight, 4, False)], consent), check=False)
        assert result.returncode != 0 and "The party must sit together." in result.stderr
        assert "Flight availability changed" not in result.stderr
    assert row("flights", "flight_no", flight)["open_seats_total"] == 4
    assert sql(f"select count(*) from public.rebookings where booking_id = '{booking}';").stdout.strip() == "0"


def test_consent_is_ignored_when_party_is_not_split(single_flight_split):
    booking, flight = single_flight_split
    sql(f"update public.flights set open_seats_adjacent_max = 4 where flight_no = '{flight}';")
    result = json.loads(sql(confirmation(booking, [(flight, 4, True)], True)).stdout)
    assert "consent to split" not in result["booking_note"]


def test_booking_with_decision_cannot_be_confirmed(records):
    first, _, _, flight, _ = records
    sql(f"""
        insert into public.booking_decisions (booking_id, outcome_type, reason, clause)
        values ('{first}', 'revenue_management', 'No option.', '1.1');
    """)
    result = sql(confirmation(first, [(flight, 2, True)]), check=False)
    assert result.returncode != 0 and "This booking was already resolved." in result.stderr
    assert row("flights", "flight_no", flight)["open_seats_total"] == 2
