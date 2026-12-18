"""Follow-ups have one eligible Pacific calendar date, even across DST."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")


def today() -> date:
    return datetime.now(PACIFIC).date()


def due_date(sent_at: datetime) -> date:
    # Legacy timestamps without an offset were recorded in local time.
    local = sent_at.astimezone(PACIFIC) if sent_at.tzinfo else sent_at
    return local.date() + timedelta(days=7)


def eligible(sent_at: str, scheduled: str, run_day: date) -> bool:
    try:
        return (date.fromisoformat(scheduled.strip()) == run_day
                and due_date(datetime.fromisoformat(sent_at.strip())) == run_day)
    except (ValueError, OverflowError):
        return False
