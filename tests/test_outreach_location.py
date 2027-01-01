import pytest
from fastapi.testclient import TestClient

from src import config, outreach_location as loc
from webapp.webapp.main import app


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    monkeypatch.setattr(config, 'HOME_ZIP', '90045')
    monkeypatch.setattr(config, 'LOCAL_VISIT_MAX_MILES', 30)
    monkeypatch.setattr(config, 'REGIONAL_MAX_MILES', 100)


def test_boundaries_and_config(monkeypatch):
    assert loc.tier_for_miles(29.999) is loc.Tier.LOCAL
    assert loc.tier_for_miles(30) is loc.Tier.REGIONAL
    assert loc.tier_for_miles(100) is loc.Tier.REGIONAL
    assert loc.tier_for_miles(100.01) is loc.Tier.REMOTE
    assert loc.tier('93001') is loc.Tier.REGIONAL
    monkeypatch.setattr(config, 'REGIONAL_MAX_MILES', 45)
    assert loc.tier('93001') is loc.Tier.REMOTE
    monkeypatch.setattr(config, 'HOME_ZIP', '93001')
    assert loc.tier('93001') is loc.Tier.LOCAL
    monkeypatch.setattr(config, 'HOME_ZIP', 'bad')
    assert loc.tier('90045') is loc.Tier.UNKNOWN


@pytest.mark.parametrize('zip_code,expected', [
    ('90012-1234', loc.Tier.LOCAL), ('92614', loc.Tier.REGIONAL),
    ('10001', loc.Tier.REMOTE), ('00000', loc.Tier.UNKNOWN), ('', loc.Tier.UNKNOWN),
])
@pytest.mark.parametrize('tone', ['warm', 'direct', 'casual'])
def test_composer(zip_code, expected, tone):
    client = TestClient(app)
    for route, field in [('compose','message'), ('email-preview','body')]:
        data = dict(zip_code=zip_code, tone=tone, business_name='Acme', options=['sbmc'])
        body = client.post('/outreach-sms/' + route, data=data).json()[field]
        if route == 'compose':
            assert 'link to their website?' in body
            assert 'stop by' not in body and 'video call' not in body
        else:
            assert ('stop by' in body) == expected.visit
            assert ('video call' in body) != expected.visit
        assert 'South Bay Music Conservatory' in body
        for tier in loc.Tier:
            if tier.value:
                assert (tier.value in body) == (tier == expected)


def test_editable_zip():
    html = TestClient(app).get('/outreach-sms?zip=92614').text
    assert 'id="school-zip" value="92614"' in html
    assert html.count("'zip_code', schoolZip.value") == 2


def test_lead_zip_precedes_link(monkeypatch):
    from webapp.webapp import routes_outreach_sms as routes
    monkeypatch.setattr(routes, "_sms_lead", lambda _: (None, None, None, {
        "zip": "92614", "status": "needs_owner_review"
    }))
    html = TestClient(app).get("/outreach-sms?lead_id=one&zip=90045").text
    assert 'id="school-zip" value="92614"' in html
