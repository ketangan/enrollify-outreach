"""Local overnight SMS drafts. Gmail export and recording a send are explicit actions."""
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlencode
import re
import sqlite3

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from src import gmail_client, sheets
from .routes_outreach_sms import templates, mark_texted, _sms_lead, _in_review, _mark_lock, SMS_PENDING

router = APIRouter(prefix="/outreach-sms/saved")
DATABASE = Path(__file__).resolve().parents[2] / "data" / "saved_texts.sqlite3"


@contextmanager
def database():
    db = sqlite3.connect(DATABASE, timeout=20)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS texts (
                source TEXT PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL,
                body TEXT NOT NULL, gmail_id TEXT DEFAULT '', exported TEXT DEFAULT '',
                sent INTEGER DEFAULT 0, updated TEXT DEFAULT CURRENT_TIMESTAMP)""")
            db.execute("""CREATE TABLE IF NOT EXISTS sms_review (
                source TEXT PRIMARY KEY, previous_status TEXT NOT NULL, state TEXT NOT NULL)""")
            yield db
    finally:
        db.close()


@router.get("")
def saved_list(request: Request):
    with database() as db:
        rows = db.execute("""SELECT texts.*, sms_review.state FROM texts LEFT JOIN sms_review USING(source)
            WHERE sent=0 AND COALESCE(state,'') != 'returned' ORDER BY updated DESC, name""").fetchall()
    return templates.TemplateResponse(request, "saved_texts.html", {"rows": rows, "page_title": "Saved texts"})


def _set_status(ws, index, headers, status):
    ws.update_cell(index, headers.index("status") + 1, status)


def _reserve(db, source):
    # Keep the original queue across retries and edits. Persist the text before
    # contacting Sheets so a timeout cannot strand the lead without its draft.
    with _mark_lock:
        ws, index, headers, row = _sms_lead(source[5:])
        previous = db.execute("SELECT * FROM sms_review WHERE source=?", (source,)).fetchone()
        if row.get("status") == SMS_PENDING and previous and previous["state"] != "returned":
            return
        if not _in_review(row):
            raise HTTPException(409, "Lead is no longer in Review. Refresh before continuing.")
        db.execute("INSERT OR REPLACE INTO sms_review VALUES (?, ?, 'saving')", (source, row["status"]))
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        _set_status(ws, index, headers, SMS_PENDING)


def _return_to_review(db, source):
    original = db.execute("SELECT * FROM sms_review WHERE source=?", (source,)).fetchone()
    if not original or original["state"] == "returned":
        raise HTTPException(409, "No pending text to return.")
    with _mark_lock:
        ws, index, headers, row = _sms_lead(source[5:])
        status = original["previous_status"]
        if row.get("status") == SMS_PENDING:
            _set_status(ws, index, headers, status)
        elif row.get("status") != status:
            raise HTTPException(409, "Lead changed. No status was overwritten.")
        db.execute("UPDATE sms_review SET state='returned' WHERE source=?", (source,))


@router.post("")
def save_text(source: str = Form(...), name: str = Form(...), phone: str = Form(...), body: str = Form(...)):
    body = body.replace("\r\n", "\n")
    number = re.sub(r"[().\s-]", "", phone)
    if re.fullmatch(r"[0-9]{10}", number):
        number = "+1" + number
    elif re.fullmatch(r"1[0-9]{10}", number):
        number = "+" + number
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", number):
        raise HTTPException(422, "Enter a valid phone number, including country code outside the US.")
    if not name.strip() or not body.strip():
        raise HTTPException(422, "Enter the school name and message.")
    if source == "manual":
        source = "phone:" + number
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("""INSERT INTO texts(source,name,phone,body) VALUES(?,?,?,?)
            ON CONFLICT(source) DO UPDATE SET name=excluded.name, phone=excluded.phone,
            body=excluded.body, updated=CURRENT_TIMESTAMP WHERE texts.sent=0""",
            (source, name.strip(), number, body)).rowcount
        if not changed:
            raise HTTPException(409, "This school was already marked as texted.")
        if source.startswith("lead:"):
            _reserve(db, source)
            db.execute("UPDATE sms_review SET state='pending' WHERE source=?", (source,))
    return {"saved": True}


@router.post("/{action}")
def saved_action(action: str, request: Request, source: str = Form(...), body: str = Form(...)):
    body = body.replace("\r\n", "\n")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM texts WHERE source=? AND sent=0", (source,)).fetchone()
        if not row:
            raise HTTPException(409, "This text has already been handled. Refresh the list.")
        if body != row["body"]:
            raise HTTPException(409, "The saved text changed. Refresh before continuing.")
        state = db.execute("SELECT state FROM sms_review WHERE source=?", (source,)).fetchone()
        if state and state["state"] == "returned":
            raise HTTPException(409, "This text was returned to Review.")
        if action == "return" and source.startswith("lead:"):
            _return_to_review(db, source)
        elif action == "gmail":
            if row["exported"] != body:
                message = EmailMessage()
                message.set_content(body)
                drafts = gmail_client.get_service().users().drafts()
                payload = {"message": {"raw": gmail_client._encode_message(message)}}
                if row["gmail_id"]:
                    result = drafts.update(userId="me", id=row["gmail_id"], body=payload).execute()
                else:
                    result = drafts.create(userId="me", body=payload).execute()
                db.execute("UPDATE texts SET gmail_id=?, exported=? WHERE source=?", (result["id"], body, source))
        elif action == "texted":
            if source.startswith("lead:"):
                mark_texted(source[5:], row["phone"])
            elif source.startswith("school:"):
                from .routes_site_generator import require_access, no_website_schools
                require_access(request)
                if not no_website_schools.mark_status(source[7:], no_website_schools.STATUS_CONTACTED):
                    raise HTTPException(409, "School record could not be updated.")
            db.execute("UPDATE texts SET sent=1 WHERE source=?", (source,))
        else:
            raise HTTPException(404)
    url = "/outreach-sms/saved"
    if action in ("texted", "return") and source.startswith("lead:"):
        url += "?" + urlencode({action: source[5:]})
    return RedirectResponse(url, status_code=303)
