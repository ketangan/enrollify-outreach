from datetime import date, timedelta

from scripts.outreach_calendar import closure


def test_pacific_year_end_outreach_pause():
    start = date(2026, 12, 28)
    assert all(closure(start + timedelta(days=i)) for i in range(7))
    assert not closure(date(2027, 1, 4))
    assert not closure(date(2027, 12, 28))
