"""
Outreach SMS composer — an internal page for writing short, human-sounding
text messages by hand before reaching out to a lead. Deliberately not an
automated outreach engine: no AI call, no phone-number validation, no
sending. See src/outreach_sms.py for the deterministic message-building
rules this page is a thin UI over.

No access gate — unlike routes_site_generator.py, nothing here spends API
money or sends anything, so it follows the rest of the webapp (Home, Leads,
Review, etc.), which also has no auth.
"""

from __future__ import annotations

from datetime import datetime, timezone
from threading import Lock
from urllib.parse import parse_qs, urlsplit
from bs4 import BeautifulSoup
import re
import sys
from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from gspread.utils import rowcol_to_a1
from src import config, outreach_sms, sheets, drafter

router = APIRouter()
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=TEMPLATES_DIR)

TONE_OPTIONS = [
    {"value": outreach_sms.TONE_CASUAL, "label": "Casual"},
    {"value": outreach_sms.TONE_DIRECT, "label": "Direct"},
    {"value": outreach_sms.TONE_WARM, "label": "Warm"},
]

OPTIONAL_POINTS = [
    {"value": key, "label": outreach_sms.OPTION_LABELS[key]}
    for key in outreach_sms.OPTION_ORDER
]


SMS_PENDING = "pending_sms"
_mark_lock = Lock()


def _in_review(row):
    from .routes_review import VALID_MODES, _matches_mode as matches_mode

    return any(matches_mode(row, mode) for mode in VALID_MODES)


def _sms_lead(lead_id):
    ws = sheets.get_tab(config.TAB_LEADS)
    headers = ws.row_values(1)
    ids = ws.col_values(headers.index("id") + 1)
    if not lead_id.strip() or ids.count(lead_id) != 1:
        raise HTTPException(404, "Could not identify a unique lead.")
    index = ids.index(lead_id) + 1
    row = dict(zip(headers, ws.row_values(index)))
    if row.get("id") != lead_id:
        raise HTTPException(409, "Lead moved. Refresh and try again.")
    return ws, index, headers, row


@router.post("/outreach-sms/mark-texted")
def mark_texted(lead_id: str = Form(...), phone: str = Form(...)):
    return _record_contact(lead_id, phone.strip(), "SMS", "manual_sms_sent")


@router.post("/outreach-sms/mark-emailed")
def mark_emailed(lead_id: str = Form(...), recipient: str = Form(...)):
    address = recipient.strip()
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", address):
        raise HTTPException(422, "Enter the address you emailed.")
    return _record_contact(lead_id, address, "email", "manual_email_sent")


def _record_contact(lead_id, destination, channel, action):
    with _mark_lock:
        ws, index, headers, row = _sms_lead(lead_id)
        if row.get("last_action") == action and row.get("status") == "already_contacted":
            return {"marked": True}
        if not _in_review(row) and not (channel == "SMS" and row.get("status") == SMS_PENDING):
            raise HTTPException(409, "This lead already left the review queue. Refresh its record.")
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        note = f"Manual {channel} sent to {destination} on {stamp}"
        fields = {"status": "already_contacted", "last_action": action,
                  "notes": "\n".join(filter(None, [row.get("notes"), note]))}
        ws.batch_update([
            {"range": rowcol_to_a1(index, headers.index(key) + 1), "values": [[value]]}
            for key, value in fields.items()
        ], value_input_option="RAW")
    return {"marked": True}


@router.get("/outreach-sms", response_class=HTMLResponse)
def outreach_sms_home(request: Request, lead_id: str = ""):
    lead = _sms_lead(lead_id)[3] if lead_id else {}
    if lead_id and not _in_review(lead):
        return HTMLResponse('<p>This lead has left the review queue. <a href="/review">Return to Review</a></p>')
    business_type = outreach_sms.display_business_type(request.query_params.get("category", ""))
    return templates.TemplateResponse(
        request,
        "outreach_sms.html",
        {
            "school_zip": lead.get("zip") or request.query_params.get("zip", ""),
            "business_type": business_type,
            "recipient": lead.get("best_email", ""),
            "suggest_sbmc": "music" in business_type.casefold().split(),
            "page_title": "Outreach SMS",
            "tone_options": TONE_OPTIONS,
            "optional_points": OPTIONAL_POINTS,
            "default_tone": outreach_sms.DEFAULT_TONE,
            "reasons": outreach_sms.REASONS,
            "sms_limit": outreach_sms.SMS_LIMIT,
        },
    )


def _validate_wix(options):
    if outreach_sms.WIX_OPTIONS.issubset(options):
        raise HTTPException(422, "Choose either the free or paid Wix option.")


@router.post("/outreach-sms/compose")
def outreach_sms_compose(
    business_name: str = Form(""),
    zip_code: str = Form(""),
    contact_name: str = Form(""),
    observation: str = Form(""),
    tone: str = Form(outreach_sms.DEFAULT_TONE),
    business_type: str = Form(""),
    reason: str = Form("general"), custom_transition: str = Form(""),
    options: list[str] = Form(default=[]),
):
    _validate_wix(options)
    if len(set(options).intersection(outreach_sms.OPTION_ORDER)) > outreach_sms.SMS_LIMIT:
        raise HTTPException(422, "Choose up to three points for a text message.")
    message = outreach_sms.compose_message(
        zip_code=zip_code,
        business_name=business_name,
        contact_name=contact_name,
        observation=observation,
        tone=tone,
        business_type=business_type,
        options=options, reason=reason, custom_transition=custom_transition,
    )
    return {
        "message": message,
        "status": outreach_sms.message_status(message),
        "length": len(message),
    }


def _tracked_demo(lead):
    # Unclassified schools have no enrollment method yet. Use the email
    # template for their segment solely to obtain its tracked demo link.
    if not drafter.initial_method(lead.get("enrollment_method")):
        lead = dict(lead, enrollment_method="email")
    rendered = drafter.render_email(lead)
    if rendered:
        for anchor in BeautifulSoup(rendered.html_body, "html.parser").select("a[href]"):
            url = anchor["href"]
            parsed = urlsplit(url)
            params = parse_qs(parsed.query)
            if (url.split("?")[0].rstrip("/") == config.DEMO_URL.rstrip("/")
                    and params.get("utm_content") == [lead["id"]]
                    and params.get("utm_source") == ["outreach"]
                    and params.get("utm_medium") == ["email"]
                    and params.get("utm_campaign")):
                return url
    raise HTTPException(422, "The email template has no valid tracked demo link for this school.")


@router.post("/outreach-sms/email-preview")
def email_preview(zip_code: str = Form(""), business_name: str = Form(""), contact_name: str = Form(""),
                  observation: str = Form(""), business_type: str = Form(""),
                  reason: str = Form("general"), custom_transition: str = Form(""),
                  tone: str = Form(outreach_sms.DEFAULT_TONE), options: list[str] = Form(default=[])):
    _validate_wix(options)
    school = business_name.strip() or "your school"
    body = outreach_sms.compose_message(
        zip_code=zip_code,
        business_name=business_name, contact_name=drafter._greeting_name(contact_name.strip()),
        observation=observation, business_type=business_type, tone=tone, options=options,
        reason=reason, custom_transition=custom_transition, email=True,
    )
    subjects = [f"A website idea for {school}", f"Helping families get started at {school}",
                f"A quick question about {school}"]
    return {"subject": subjects[0], "subjects": subjects, "body": body}


@router.post("/outreach-sms/demo-link")
def demo_link(lead_id: str = Form(...)):
    lead = _sms_lead(lead_id)[3]
    if not _in_review(lead):
        raise HTTPException(409, "This school has left Review. Check its outreach history.")
    return {"url": _tracked_demo(lead)}
