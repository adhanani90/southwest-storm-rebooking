import pytest

from service.seed import ROOT, find_csv, load_data

DATA_DIR = ROOT / "data"


@pytest.fixture
def storm_data():
    """Load the local storm CSVs, or skip because they are kept out of Git."""
    try:
        for stem in ("cancelled_bookings_denver_storm", "flight_seat_availability"):
            find_csv(DATA_DIR, stem)
    except ValueError as exc:
        pytest.skip(f"data/*.csv missing: {exc}")
    return load_data(DATA_DIR)
