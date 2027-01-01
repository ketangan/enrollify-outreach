"""Exceptions to day seven are scoped to a single outbound Message-ID."""
import json
import re
from datetime import date, datetime, timedelta

from dateutil.parser import parse

from scripts.outreach_calendar import closure
from src.followup_schedule import PACIFIC, due_date

PREFIX = "pontora_auto_reply="
AWAY = re.compile(r"\b(?:closed|reopen\w*|away|out of (?:the )?office|vacation|holiday break|winter break|returning|back in (?:the )?office)\b", re.I)
RETURN = re.compile(
    r"\b(?:until|through|re-?open(?:s|ing)?|return(?:s|ing)?|resume(?:s)?|back|available again|end(?:s|ing)?)"
    r"\s+(?:(?:to|in) (?:the )?office )?(?:on |after )?(?:(?:mon|tue|wed|thu|fri|sat|sun)\w*,?\s+)?"
    r"(\d{4}-\d{2}-\d{2}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"\d{1,2}(?:st|nd|rd|th)?(?:,?\s+20\d\d)?|\d{1,2}/\d{1,2}(?:/(?:20)?\d\d)?)\b", re.I)


def state(lead):
    for line in reversed(lead.get("notes", "").splitlines()):
        if line.startswith(PREFIX):
            try:
                data = json.loads(line[len(PREFIX):])
                if isinstance(data, dict) and data.get("original") == lead.get("sent_message_id"):
                    return data
            except ValueError:
                pass
    return {}


def return_day(text, received):
    dates = set()
    for token in RETURN.findall(text):
        try:
            day = parse(token, default=datetime(received.year, 1, 1)).date()
            if day < received and received.month == 12 and day.month == 1 and not re.search(r"\d{4}|/\d+/\d+", token):
                day = day.replace(year=received.year + 1)
            if not received <= day <= received + timedelta(days=180):
                return None
            dates.add(day)
        except (ValueError, OverflowError):
            return None
    return dates.pop() if len(dates) == 1 else None


def new_text(reply):
    return re.split(r"\n(?:On .*wrote:|From:|>|\-+Original Message)", reply.body or reply.snippet or "", maxsplit=1, flags=re.I)[0].strip()

def auto_updates(lead, reply):
    if (lead.get("status") != "sent" or not lead.get("sent_message_id")
            or lead.get("follow_up_sent_at") or lead.get("last_action") == "phase6_followup_drafted"
            or not lead.get("follow_up_at")):
        return {}
    prior = state(lead)
    if reply.gmail_id in prior.get("ids", []):
        return {}
    try:
        sent = datetime.fromisoformat(lead["sent_at"])
        day = due_date(sent)
        if prior.get("due"):
            day = max(day, date.fromisoformat(prior["due"]))
    except (KeyError, ValueError, TypeError, OverflowError):
        return {}
    if not reply.gmail_id or lead["follow_up_at"][:10] != day.isoformat():
        return {}
    if reply.received_at < (sent if sent.tzinfo else sent.replace(tzinfo=PACIFIC)):
        return {}
    body = new_text(reply)
    text = (reply.subject or "") + " " + body
    back = return_day(text, reply.received_at.astimezone(PACIFIC).date())
    if back:
        day = max(day, back + timedelta(days=1))
        while closure(day):
            day += timedelta(days=1)
    elif AWAY.search(text) or re.search(r"\b(?:return|be back|resume|until)\b", text, re.I):
        day = None
    data = dict(original=lead["sent_message_id"], ids=prior.get("ids", []) + [reply.gmail_id],
                due=day.isoformat() if day else "")
    notes = [line for line in lead.get("notes", "").splitlines() if not line.startswith(PREFIX)]
    notes.append(PREFIX + json.dumps(data))
    return dict(notes="\n".join(notes), follow_up_at=data["due"],
                last_action="auto_reply_scheduled" if day else "auto_reply_date_needs_review")


def minimum_met(lead, run_day):
    try:
        return due_date(datetime.fromisoformat(lead["sent_at"])) <= run_day
    except (ValueError, TypeError, OverflowError):
        return False
