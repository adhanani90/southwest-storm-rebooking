import json
import os
import subprocess
from time import monotonic, sleep
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("STORM_TEST_POSTGRES") != "1",
    reason="Set STORM_TEST_POSTGRES=1 and point PG* settings at a disposable migrated database.",
)
PSQL = ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1"]


def sql(statement, *, check=True):
    return subprocess.run(PSQL + ["-c", statement], capture_output=True, text=True, check=check, timeout=10)


def confirmation(booking, legs):
    payload = json.dumps([
        {"flight_no": flight, "seats": seats, "use_adjacent": adjacent}
        for flight, seats, adjacent in legs
    ])
    return f"select public.confirm_rebooking('{booking}', '2026-11-18', null, '{payload}'::jsonb, 'Agent reviewed.');"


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
    assert record["flights"][1]["open_seats_adjacent_max"] == 1


def test_noncovered_has_no_waiver_line_and_duplicate_fails(records):
    _, booking, _, flight, _ = records
    call = confirmation(booking, [(flight, 2, True)])
    record = json.loads(sql(call).stdout)
    assert "STORM WAIVER DEN NOV26" not in record["booking_note"]
    assert "waiver_line" not in record["flights"][0]
    assert "already confirmed" in sql(call, check=False).stderr
