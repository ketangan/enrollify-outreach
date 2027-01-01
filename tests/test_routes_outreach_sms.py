import pytest
from fastapi.testclient import TestClient

from src import outreach_sms
from webapp.webapp.main import app

client = TestClient(app)


def test_outreach_sms_page_loads_with_no_auth_required():
    resp = client.get("/outreach-sms")
    assert resp.status_code == 200
    assert "Outreach SMS composer" in resp.text


def test_outreach_sms_page_renders_all_expected_fields():
    resp = client.get("/outreach-sms")
    assert 'id="sms-business-name"' in resp.text
    assert 'id="sms-contact-name"' in resp.text
    assert 'id="sms-phone"' in resp.text
    assert 'id="sms-business-type"' in resp.text
    assert 'id="sms-observation"' in resp.text
    assert 'id="sms-generated-message"' in resp.text
    assert 'id="sms-copy-message-btn"' in resp.text
    assert 'id="sms-copy-phone-btn"' in resp.text
    assert 'id="sms-reset-btn"' in resp.text
    # No "Send SMS" action anywhere on the page.
    assert "Send SMS" not in resp.text


def test_outreach_sms_page_renders_all_tone_and_option_choices():
    resp = client.get("/outreach-sms")
    for tone in outreach_sms.TONES:
        assert f'value="{tone}"' in resp.text
    for option in outreach_sms.OPTION_ORDER:
        assert f'value="{option}"' in resp.text


def test_outreach_sms_nav_link_present_on_home_page():
    resp = client.get("/")
    assert 'href="/outreach-sms"' in resp.text


def test_compose_endpoint_returns_message_status_and_length():
    resp = client.post("/outreach-sms/compose", data={
        "business_name": "Acme", "contact_name": "Heidi",
        "observation": "I noticed X.", "tone": "casual", "options": [],
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["message"].startswith("Hi Heidi!")
    assert body["status"] == outreach_sms.STATUS_NATURAL
    assert body["length"] == len(body["message"])


def test_compose_endpoint_accepts_multiple_option_values():
    resp = client.post("/outreach-sms/compose", data={
        "business_name": "Acme", "observation": "I noticed X.",
        "options": [outreach_sms.OPTION_WEBSITE_EXAMPLES, outreach_sms.OPTION_FLEXIBLE_SCOPE],
    })
    body = resp.json()
    assert "built websites" in body["message"]
    assert "send you a couple of examples?" in body["message"]
    assert "flexible on pricing" in body["message"]


def test_sms_limit_and_unrestricted_email():
    data = {"business_name": "Acme", "options": [o for o in outreach_sms.OPTION_ORDER if o not in outreach_sms.WIX_OPTIONS]}
    assert client.post("/outreach-sms/compose", data=data).status_code == 422
    email = client.post("/outreach-sms/email-preview", data=data).json()["body"]
    assert "South Bay Music Conservatory" in email and "fits your budget" in email
    assert "show you their site" in email
    assert "sign-ups and booking" in email
    assert email.endswith("Thanks,\nKetan\nmypontora.com")


def test_empty_preview_and_unicode_count():
    assert "{" not in client.post("/outreach-sms/compose").json()["message"]
    data = client.post("/outreach-sms/compose", data={"observation": "I liked your photos 🎵"}).json()
    assert data["length"] == len(data["message"])


def test_compose_endpoint_contact_name_vs_generic_greeting():
    with_name = client.post("/outreach-sms/compose", data={
        "business_name": "Acme", "contact_name": "Heidi", "observation": "I noticed X.",
    }).json()
    without_name = client.post("/outreach-sms/compose", data={
        "business_name": "Acme", "contact_name": "", "observation": "I noticed X.",
    }).json()
    assert with_name["message"].startswith("Hi Heidi!")
    assert without_name["message"].startswith("Hi there! ")


@pytest.mark.parametrize("status", ["needs_enrollment_system_classification", "needs_owner_review", "ready_to_send"])
def test_mark_texted_is_idempotent_and_preserves_notes(monkeypatch, status):
    from unittest.mock import Mock
    from webapp.webapp import routes_outreach_sms as routes

    ws = Mock()
    ws.col_values.return_value = ["id", "school-1"]
    headers = ["id", "status", "last_action", "notes"]
    row = ["school-1", status, "", "Existing note"]
    ws.row_values.side_effect = lambda index: headers if index == 1 else row
    monkeypatch.setattr(routes.sheets, "get_tab", lambda tab: ws)
    payload = {"lead_id": "school-1", "phone": "555-555-0100"}
    assert client.post("/outreach-sms/mark-texted", data=payload).is_success
    changes = ws.batch_update.call_args.args[0]
    assert [cell["range"] for cell in changes] == ["B2", "C2", "D2"]
    row[1:] = [cell["values"][0][0] for cell in changes]
    assert row[1:3] == ["already_contacted", "manual_sms_sent"]
    assert row[3].startswith("Existing note\nManual SMS sent to 555-555-0100")
    assert client.post("/outreach-sms/mark-texted", data=payload).is_success
    assert "Open in Messages" not in client.get("/outreach-sms?lead_id=school-1").text
    row[1:3] = ["do_not_contact", "manual_dnc"]
    assert client.post("/outreach-sms/mark-texted", data=payload).status_code == 409
    ws.batch_update.assert_called_once()


def test_demo_link_uses_review_lead_and_existing_template(monkeypatch):
    from webapp.webapp import routes_outreach_sms as routes
    lead = {"id": "90045-abc", "name": "River Music", "category": "music"}
    monkeypatch.setattr(routes, "_sms_lead", lambda key: (None, None, None, lead))
    monkeypatch.setattr(routes, "_in_review", lambda row: True)
    url = "https://mypontora.com/demo?utm_source=outreach&utm_medium=email&utm_campaign=first_music_email&utm_content="
    monkeypatch.setattr(routes.config, "DEMO_URL", "https://mypontora.com/demo")
    monkeypatch.setattr(routes.drafter, "_template_cache", {
        "music__email": {"subject": "Hello", "body": '<a href="' + url + '{{lead_id}}">Demo</a>', "observation": ""}
    })
    response = client.post("/outreach-sms/demo-link", data={"lead_id": lead["id"]})
    assert response.json() == {"url": url + lead["id"]}
    assert client.post("/outreach-sms/demo-link").status_code == 422
    assert client.post("/outreach-sms/email-draft").status_code == 404


@pytest.mark.parametrize("status", ["needs_enrollment_system_classification", "needs_owner_review", "ready_to_send"])
def test_manual_email_removes_from_review_once(monkeypatch, status):
    from unittest.mock import Mock
    from webapp.webapp import routes_outreach_sms as routes

    ws = Mock()
    headers = ["id", "status", "last_action", "notes"]
    row = ["school-1", status, "", "Original"]
    ws.row_values.side_effect = lambda index: headers if index == 1 else row
    ws.col_values.return_value = ["id", "school-1"]
    monkeypatch.setattr(routes.sheets, "get_tab", lambda tab: ws)
    payload = {"lead_id": "school-1", "recipient": "office@example.org"}
    endpoint = "/outreach-sms/mark-emailed"
    assert client.post(endpoint, data=payload).is_success
    row[1:] = [cell["values"][0][0] for cell in ws.batch_update.call_args.args[0]]
    assert row[1:3] == ["already_contacted", "manual_email_sent"]
    assert row[3].startswith("Original\nManual email sent to office@example.org on ")
    assert not routes._in_review(dict(zip(headers, row)))
    assert client.post(endpoint, data=payload).is_success
    row[1] = "do_not_contact"
    assert client.post(endpoint, data=payload).status_code == 409
    ws.batch_update.assert_called_once()


@pytest.mark.parametrize("option", outreach_sms.OPTION_ORDER)
def test_email_options_without_observation(option):
    endpoint = "/outreach-sms/email-preview"
    data = {"business_name": "River Music"}
    baseline = client.post(endpoint, data=data).json()
    result = client.post(endpoint, data=dict(data, options=[option])).json()
    assert result["body"] != baseline["body"]
    assert len(result["subjects"]) == 3
    assert result["subject"] == "A website idea for River Music"


@pytest.mark.parametrize("path", ["compose", "email-preview"])
def test_wix_choices_conflict(path):
    response = client.post("/outreach-sms/" + path, data={"options": ["wix_free", "wix_paid"]})
    assert response.status_code == 422
    assert "Wix" in response.json()["detail"]
