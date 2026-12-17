from types import SimpleNamespace

import pytest

from src import contact_evidence as evidence, drafter, fetcher, owner_finder


def website(monkeypatch, html):
    url = "https://school.org/"
    response = SimpleNamespace(url=url, status_code=200, headers={"Content-Type": "text/html"}, text=html)
    monkeypatch.setattr(fetcher.requests, "get", lambda *args, **kwargs: response)
    return url


@pytest.mark.parametrize("city,zipcode,phone,correct,wrong,body", [
    ("Canoga Park", "91304", "(818) 346-3035", "info.cp@tinythinkers.com", "info.nh@tinythinkers.com",
     "North Hills, CA 91343 818-892-2655 info.nh@tinythinkers.com "
     "Canoga Park, CA 91304 818-346-3035 info.cp@tinythinkers.com"),
    ("Hacienda Heights", "91745", "6263218518", "usartscenterhh@gmail.com", "usarts.diamond@gmail.com",
     "Diamond Bar, CA 91789 usarts.diamond@gmail.com Mobile (626)941 - 1181 "
     "Hacienda Heights, CA 91745 usartscenterhh@gmail.com Mobile (626)321 - 8518"),
])
def test_match_campus_even_below_classifier_cutoff(monkeypatch, city, zipcode, phone, correct, wrong, body):
    url = website(monkeypatch, "<p>" + "intro " * 1500 + "</p><footer>" + body + "</footer>")
    lead = dict(website=url, city=city, zip=zipcode, phone=phone)
    assert evidence.confirm(lead, wrong) == ("", "")
    assert evidence.confirm(lead, correct) == (correct, url)
    assert evidence.confirm({"website": url}, correct) == ("", "")


def test_schema_address_must_agree_with_lead(monkeypatch):
    url = website(monkeypatch, '''<script type="application/ld+json">{"@graph":[
        {"email":"westcovina@arthurmurray.studio","address":{"addressLocality":"West Covina",
         "postalCode":"91792"},"telephone":"+1 (323) 804-6624"},
        {"email":"someone@unrelated.org","@type":"Person"}]}</script>''')
    lead = dict(website=url, city="West Covina", zip="91792", phone="3238046624")
    addr = "westcovina@arthurmurray.studio"
    assert evidence.confirm(lead, addr) == (addr, url)
    for mismatch in (dict(city="Covina"), dict(zip="91791"), dict(phone="3238046625")):
        assert evidence.confirm({**lead, **mismatch}, addr) == ("", "")
    assert evidence.confirm(lead, "someone@unrelated.org") == ("", "")


@pytest.mark.parametrize("link", [
    r'{"href_url":"mailto:discoverymontessori2451@gmail.com"}',
    r'{"Q":"mailto:discoverymontessori2451\u0040gmail.com"}',
    r'<a href=\"mailto:discoverymontessori2451%40gmail.com?subject=Visit\">',
])
def test_script_mail_links_but_not_unrelated_script_strings(monkeypatch, link):
    url = website(monkeypatch, f'<script>let config={link}; let debug="vendor@other.org"</script>')
    addr = "discoverymontessori2451@gmail.com"
    assert addr in owner_finder._extract_emails(fetcher.fetch(url).contact_text)
    assert evidence.confirm(dict(website=url), addr) == (addr, url)
    assert evidence.confirm(dict(website=url), "vendor@other.org") == ("", "")


@pytest.mark.parametrize("label", ["KTVU FOX", "Emergency Information", "Student Recruitment As", "View More We"])
def test_non_people_cannot_be_promoted_even_next_to_director_title(label):
    page = fetcher.FetchedPage("https://school.org/", 200, text="Director: " + label)
    assert not owner_finder._owner_evidence([page], label, None, allow_verification=False)[0]
    assert drafter.greeting_quality_problem(label, "Birch Academy")
    assert not drafter.greeting_quality_problem("Michelle Fox", "Birch Academy")


def test_single_other_campus_phone_cannot_validate_an_address(monkeypatch):
    url = website(monkeypatch, "North Hills 818-892-2655 info.nh@tinythinkers.com")
    lead = dict(website=url, city="Canoga Park", phone="818-346-3035")
    assert evidence.confirm(lead, "info.nh@tinythinkers.com", allow_replacement=True) == ("", "")


def test_ignore_template_mailbox_and_individual_schema(monkeypatch):
    url = website(monkeypatch, '''<script type="application/ld+json">
        {"@type":"Person","address":{"addressLocality":"Covina"},"email":"editor@vendor.org"}
        </script><script>const link="mailto:example@mysite.com"</script>''')
    assert not evidence._published(fetcher.fetch(url))
