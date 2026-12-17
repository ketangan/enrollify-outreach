"""Exercise the daily entry points through the final Gmail draft boundary."""
import base64
import csv
import sys
from email.message import EmailMessage
from unittest.mock import Mock

import pytest

from scripts import run_phase_5_drafts as first, run_phase_6_followup as follow
from src import drafter, gmail_client


@pytest.fixture
def pipeline(monkeypatch):
    with (drafter.config.PROJECT_ROOT / "pontora_email_templates_v5.csv").open(
        encoding="utf-8-sig", newline=""
    ) as source:
        templates = {
            r["template_key"]: dict(subject=r["subject"], body=r["body"],
                                    observation=r["specific_observation"])
            for r in csv.DictReader(source)
        }
    monkeypatch.setattr(drafter, "_load_templates", lambda: templates)
    upload = Mock(return_value=(True, ""))
    monkeypatch.setattr(gmail_client, "upload_draft", upload)

    def run(job, rows):
        sheet = Mock()
        sheet.get_all_values.return_value = [list(rows[0])] + [list(r.values()) for r in rows]
        monkeypatch.setattr(job.sheets, "get_tab", lambda tab: sheet)
        monkeypatch.setattr(job.config, "validate", lambda: None)
        monkeypatch.setattr(job.brand_guard, "assert_templates_rebranded", lambda: None)
        monkeypatch.setattr(job.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(job.audit_drafts, "build_audit_context", Mock())
        monkeypatch.setattr(job.audit_drafts, "fetch_drafts", list)
        monkeypatch.setattr(job.audit_drafts, "classify_draft", Mock(return_value=[]))
        monkeypatch.setattr(sys, "argv", ["job", "--limit", "2", "--no-summary"])
        job.main()
        return upload, sheet

    return run


def test_rejected_contact_does_not_consume_daily_slot(pipeline, monkeypatch):
    rows = [
        dict(id=name, status="ready_to_send", website=f"https://{name}.org",
             name=f"{name} Academy", zip="10001", category="daycare", owner_name="",
             best_email=f"{name[0]}@{name}.org" if name == "Apple" else f"office@{name}.org",
             enrollment_method="email", discovered_date="2026-01-01", notes="", last_action="")
        for name in ("Apple", "Birch", "Cedar", "Daisy")
    ]
    monkeypatch.setattr(first, "_draft_quality_block", Mock(return_value=None))
    monkeypatch.setattr(first.contact_evidence, "confirm",
                        lambda lead, email, source: (lead["id"] != "Apple", ""))
    upload, sheet = pipeline(first, rows)
    assert [str(c.args[0]["To"]).lower() for c in upload.call_args_list] == [
        "office@birch.org", "office@cedar.org"
    ]
    assert [cell["range"] for call in sheet.batch_update.call_args_list
            for cell in call.args[0] if cell["values"] == [["awaiting_approval"]]] == ["B3", "B4"]


@pytest.mark.parametrize("scenario", ["edited", "unreadable", "already_replied"])
def test_followup_uses_sent_message_or_holds(pipeline, monkeypatch, scenario):
    lead = dict(id="tiny", status="sent", best_email="stale@example.org", name="Old School",
                owner_name="Susan", sent_at="2025-01-01", sent_message_id="<tiny@example.org>",
                follow_up_at="2025-01-10", follow_up_sent_at="", notes="", last_action="",
                template_key="preschool__email")
    sent = EmailMessage()
    sent["Message-ID"] = lead["sent_message_id"]
    sent["Subject"] = "A question about enrollment"
    sent["To"] = "daycare@example.org"
    sent.set_content("Hi there,")
    prefix = "Unexpected preheader<br>" if scenario == "unreadable" else "\ufeff"
    sent.add_alternative(
        f'<div dir="ltr">{prefix}<div>Hi Michelle,<br><br>'
        'I was looking at the website for Tiny Blossoms Day care and noticed that families</div></div>',
        subtype="html",
    )
    messages = [{"id": "original", "labelIds": ["SENT"]}]
    if scenario == "already_replied":
        messages.append({"id": "reply", "labelIds": ["INBOX"]})
    monkeypatch.setattr(gmail_client, "get_service", Mock())
    monkeypatch.setattr(gmail_client, "_list_message_ids", Mock(return_value=["original"]))
    monkeypatch.setattr(gmail_client, "_execute_with_retry", Mock(side_effect=[
        {"threadId": "thread", "raw": base64.urlsafe_b64encode(sent.as_bytes()).decode()},
        {"messages": messages},
    ]))
    upload, sheet = pipeline(follow, [lead])
    if scenario != "edited":
        upload.assert_not_called()
        sheet.batch_update.assert_not_called()
        return
    upload.assert_called_once()
    assert upload.call_args.kwargs["thread_id"] == "thread"
    draft = upload.call_args.args[0]
    assert draft["To"] == sent["To"]
    assert draft["Subject"] == "Re: " + sent["Subject"]
    assert draft["In-Reply-To"] == sent["Message-ID"]
    for kind in ("plain", "html"):
        body = draft.get_body((kind,)).get_content()
        assert "Hi Michelle," in body and "Tiny Blossoms Day care" in body
        assert all(stale not in body for stale in ("Hi there,", "Susan", "Old School"))
