from datetime import date, datetime

import pytest

from scripts import run_phase_6_followup as job
from src import followup_schedule as schedule


def test_december_18_never_fills_slots_from_backlog(monkeypatch):
    monkeypatch.setattr(schedule, "today", lambda: date(2026, 12, 18))
    headers = ["status", "sent_message_id", "follow_up_sent_at", "last_action", "sent_at", "follow_up_at"]
    rows = [headers] + [
        ["sent", str(i), "", "", f"2026-12-{i:02}", f"2026-12-{i+7:02}"]
        for i in [9, 10, 11, 12]
    ]
    due = job._collect_due_leads(dict(zip(headers, range(len(headers)))), rows)
    assert [lead["sent_message_id"] for lead in due] == ["11"]


@pytest.mark.parametrize("sent,scheduled", [
    ("2026-12-09", "2026-12-18"), ("2026-12-11", "2026-12-17"),
    ("", "2026-12-18"), ("bad", "2026-12-18"), ("2026-12-11", ""),
    ("2026-12-11", "2026-12-18invalid"),
])
def test_missing_or_inconsistent_dates_are_held(sent, scheduled):
    assert not schedule.eligible(sent, scheduled, date(2026, 12, 18))


@pytest.mark.parametrize("sent,expected", [
    ("2026-12-12T07:59:00+00:00", "2026-12-18"),
    ("2026-12-12T08:00:00+00:00", "2026-12-19"),
    ("2026-03-07T07:59:00+00:00", "2026-03-13"),
    ("2026-12-25T10:00:00", "2027-01-01"),
])
def test_pacific_day_of_send(sent, expected):
    assert schedule.due_date(datetime.fromisoformat(sent)).isoformat() == expected
    assert schedule.eligible(sent, expected, date.fromisoformat(expected))
