"""Exercise the daily entry points through the final Gmail draft boundary."""
import base64
import csv
import sys
from email.message import EmailMessage
from unittest.mock import Mock

import pytest

from scripts import run_phase_5_drafts as first, run_phase_6_followup as follow
from src import drafter, fetcher, gmail_client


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


@pytest.mark.parametrize("scenario", [
    "edited", "unreadable", "already_replied", "multiple", "missing", "wrong_message",
    "wrong_lead", "unverified_initial", "confirmed_initial",
])
def test_followup_uses_sent_message_or_holds(pipeline, monkeypatch, scenario):
    monkeypatch.setattr(follow.followup_schedule, "today", lambda: follow.date(2025, 1, 8))
    lead = dict(id="tiny", status="sent", best_email="stale@example.org", name="Old School",
                owner_name="Susan", sent_at="2025-01-01", sent_message_id="<tiny@example.org>",
                follow_up_at="2025-01-08", follow_up_sent_at="", notes="", last_action="",
                template_key="preschool__email")
    sent = EmailMessage()
    sent["Message-ID"] = lead["sent_message_id"]
    sent["Subject"] = "A question about enrollment"
    sent["To"] = "daycare@example.org"
    if scenario == "multiple":
        sent.replace_header("To", "daycare@example.org, other@example.org")
    elif scenario == "missing":
        del sent["To"]
    elif scenario == "wrong_message":
        sent.replace_header("Message-ID", "<other@example.org>")
    elif scenario == "wrong_lead":
        sent["X-Pontora-Lead"] = "different-school"
    elif scenario in ("unverified_initial", "confirmed_initial"):
        lead["website"] = "https://tiny.org"
        lead["website_mock_status"] = "skip"
        sent.replace_header("To", "m@tiny.org")
        published = "m@tiny.org" if scenario == "confirmed_initial" else "michelle@tiny.org"
        monkeypatch.setattr(fetcher, "fetch", lambda url: fetcher.FetchedPage(url, 200, text=published))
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
    if scenario not in ("edited", "confirmed_initial"):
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


@pytest.mark.parametrize("owner,address,published,expected", [
    ("Michelle Chen", "office@birch.org", "office@birch.org", "Hi Michelle,"),
    ("", "birchcare@gmail.com", "birchcare@gmail.com", "Hi there,"),
    ("Complete Registration Submit", "office@birch.org", "office@birch.org", "needs_owner_review"),
    ("Michelle Chen", "m@birch.org", "michelle@birch.org", "ready_for_owner_lookup"),
    ("Michelle Chen", "office@birch.org", "frontoffice@birch.org", "ready_for_owner_lookup"),
    ("Michelle Chen", "office@birch.org", "office@birch.org.uk", "ready_for_owner_lookup"),
    ("Michelle Chen", "noreply@birch.org", "noreply@birch.org", "ready_for_owner_lookup"),
    ("Michelle Chen", "office@birch.org", "office@birch.org", "redirect"),
])
def test_first_draft_identity(pipeline, monkeypatch, owner, address, published, expected):
    lead = dict(id="birch", status="ready_to_send", website="https://birch.org",
                name="Birch Academy", zip="10001", category="daycare", owner_name=owner,
                best_email=address, enrollment_method="email", discovered_date="2026-01-01",
                notes="", last_action="")
    monkeypatch.setattr(first, "_draft_quality_block", Mock(return_value=None))
    destination = "https://other.org" if expected == "redirect" else lead["website"]
    page = fetcher.FetchedPage(destination, 200, text=f"Contact {published}")
    monkeypatch.setattr(fetcher, "fetch", lambda url: page)
    upload, sheet = pipeline(first, [lead])
    if not expected.startswith("Hi "):
        upload.assert_not_called()
        status = "ready_for_owner_lookup" if expected == "redirect" else expected
        assert {"range": "B2", "values": [[status]]} in sheet.batch_update.call_args.args[0]
        return
    upload.assert_called_once()
    draft = upload.call_args.args[0]
    assert draft["To"] == address
    assert not draft["Cc"] and not draft["Bcc"]
    for kind in ("plain", "html"):
        assert expected in draft.get_body((kind,)).get_content()


@pytest.mark.parametrize("label,accepted", [
    ("Director: Michelle Chen", True),
    ("Former Director: Michelle Chen", False),
    ("Assistant Director: Michelle Chen", False),
    ("Michelle Chen, former director", False),
    ("Michelle Chen, assistant director", False),
    ("Complete Registration Submit", False),
])
def test_owner_role_evidence_even_if_model_agrees(label, accepted):
    import json
    from src import owner_finder

    page = fetcher.FetchedPage("https://birch.org/team", 200, text=label)
    client = Mock()
    client.with_options.return_value.messages.create.return_value.content = [
        Mock(text=json.dumps({"confirmed": True, "quote": label}))
    ]
    person = "Michelle Chen" if "Michelle" in label else label
    url, _ = owner_finder._owner_evidence([page], person, client, allow_verification=True)
    assert url == (page.url if accepted else "")


def test_two_schools_keep_each_name_paired_with_its_recipient(pipeline, monkeypatch):
    rows = [
        dict(id=school, status="ready_to_send", website=f"https://{school}.org",
             name=f"{school} Academy", zip="10001", category="daycare", owner_name=owner,
             best_email=f"office@{school.lower()}.org", enrollment_method="email",
             discovered_date="2026-01-01", notes="", last_action="")
        for school, owner in (("Birch", "Michelle Chen"), ("Cedar", "David Kim"))
    ]
    pages = {row["website"]: fetcher.FetchedPage(row["website"], 200, text=row["best_email"])
             for row in rows}
    monkeypatch.setattr(fetcher, "fetch", pages.__getitem__)
    monkeypatch.setattr(first, "_draft_quality_block", Mock(return_value=None))
    upload, _ = pipeline(first, rows)
    assert upload.call_count == 2
    drafts = {str(call.args[0]["To"]): call.args[0] for call in upload.call_args_list}
    for row in rows:
        msg = drafts[row["best_email"]]
        assert msg["X-Pontora-Lead"] == row["id"]
        for kind in ("plain", "html"):
            body = msg.get_body((kind,)).get_content()
            assert f"Hi {row['owner_name'].split()[0]}," in body
            assert row["name"] in body or row["name"] in msg["Subject"]


def test_manual_recipient_survives_missing_website_and_keeps_audit(pipeline, monkeypatch):
    lead = dict(id="birch", status="ready_to_send", website="https://birch.org",
                name="Birch Academy", zip="10001", category="daycare", owner_name="",
                best_email="manual@other.org", email_confidence="manual",
                enrollment_method="email", discovered_date="2026-01-01", notes="", last_action="")
    monkeypatch.setattr(first, "_draft_quality_block", Mock(return_value=None))
    monkeypatch.setattr(first.contact_evidence, "confirm", Mock(side_effect=AssertionError))
    upload, _ = pipeline(first, [lead])
    assert upload.call_args.args[0]["To"] == "manual@other.org"
    first.audit_drafts.classify_draft.assert_called_once()
    assert not first.contact_evidence.manual_recipient(lead, "different@other.org")
    assert not first.contact_evidence.manual_recipient(dict(lead, best_email="a@b.com,c@d.com"), "a@b.com,c@d.com")


def test_manual_address_not_replaced_on_lookup_retry(monkeypatch):
    from scripts import run_phase_4_owners as owners
    row = dict(status="ready_for_owner_lookup", website="https://birch.org", name="Birch",
               category="daycare", city="", state="", zip="", owner_name="", owner_title="",
               owner_source_url="", best_email="manual@other.org", email_confidence="manual",
               notes="", last_action="phase5_unverified_email")
    sheet = Mock()
    sheet.get_all_values.return_value = [list(row), list(row.values())]
    monkeypatch.setattr(owners.sheets, "get_tab", lambda tab: sheet)
    monkeypatch.setattr(owners.config, "validate", lambda: None)
    monkeypatch.setattr(owners, "Anthropic", Mock())
    monkeypatch.setattr(owners.owner_finder, "find_owner", Mock())
    monkeypatch.setattr(sys, "argv", ["lookup"])
    owners.main()
    owners.owner_finder.find_owner.assert_not_called()
    sheet.batch_update.assert_not_called()
