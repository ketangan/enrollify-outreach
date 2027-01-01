import base64
from email import message_from_bytes
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from webapp.webapp import routes_saved_texts as saved
from webapp.webapp.main import app


def test_overnight_draft_and_email_export(tmp_path, monkeypatch):
    monkeypatch.setattr(saved, "DATABASE", tmp_path / "drafts.sqlite3")
    gmail = MagicMock()
    monkeypatch.setattr(saved.gmail_client, "get_service", lambda: gmail)
    drafts = gmail.users().drafts()
    drafts.create.return_value.execute.return_value = {"id": "d1"}
    client = TestClient(app)
    url = "/outreach-sms/saved"
    text = "Hi there!\nCould I share a preview?"
    data = {"name": "Academy", "phone": "(562) 555-0100", "body": text, "source": "manual"}
    assert client.post(url, data=data).is_success
    assert client.post(url, data=data).is_success
    listing = client.get(url).text
    assert "Saved texts (1)" in listing and "sms:+15625550100" in listing
    action = {"source": "phone:+15625550100", "body": text.replace("\n", "\r\n")}
    assert client.post(url + "/gmail", data=action).is_success
    assert client.post(url + "/gmail", data=action).is_success
    drafts.create.assert_called_once()
    raw = drafts.create.call_args.kwargs["body"]["message"]["raw"]
    message = message_from_bytes(base64.urlsafe_b64decode(raw))
    assert message.get("To") is None and message.get("Subject") is None
    assert message.get_payload().splitlines() == text.splitlines()
    assert client.post(url + "/texted", data=action).is_success
    assert "Saved texts (0)" in client.get(url).text


def test_review_pending_round_trip_and_confirm(tmp_path, monkeypatch):
    from webapp.webapp import routes_outreach_sms as sms, routes_review
    from scripts import run_phase_5_drafts as initial

    monkeypatch.setattr(saved, "DATABASE", tmp_path / "saved.db")
    client = TestClient(app)
    url = "/outreach-sms/saved"
    ws = MagicMock()
    lead = dict(id="test", status="", owner_name="", notes="Original", last_action="prior")
    headers = list(lead)
    def lookup(key):
        assert key == "test"
        return ws, 2, headers, lead.copy()

    monkeypatch.setattr(saved, "_sms_lead", lookup)
    monkeypatch.setattr(sms, "_sms_lead", lookup)
    ws.update_cell.side_effect = lambda n, col, value: lead.update({headers[col-1]: value})
    data = dict(source="lead:test", name="Music", phone="8185550123", body="Hello")
    for status in ("needs_enrollment_system_classification", "ready_to_send", "needs_owner_review"):
        lead["status"] = status
        assert client.post(url, data=data).is_success
        assert client.post(url, data=data).is_success
        assert lead["status"] == "pending_sms" and lead["last_action"] == "prior"
        assert not any(routes_review._matches_mode(lead, mode) for mode in routes_review.VALID_MODES)
        assert not initial._collect_ready_leads({k:i for i,k in enumerate(headers)}, [headers,list(lead.values())])
        page = client.get(url).text
        assert "Return to Review" in page and "Pending send" in page
        assert client.post(url + "/return", data=data).is_success
        assert lead["status"] == status and lead["notes"] == "Original"
        assert "Saved texts (0)" in client.get(url).text
        assert client.post(url + "/texted", data=data).status_code == 409
    assert client.post(url, data=data).is_success
    lead["status"] = "do_not_contact"
    assert client.post(url + "/return", data=data).status_code == 409
    assert client.post(url + "/texted", data=data).status_code == 409
    lead["status"] = "pending_sms"
    assert client.post(url + "/texted", data=data).is_success
    assert "already_contacted" in str(ws.batch_update.call_args)
    assert "Manual SMS sent" in str(ws.batch_update.call_args)
    assert "Saved texts (0)" in client.get(url).text
    assert client.post(url + "/return", data=data).status_code == 409
