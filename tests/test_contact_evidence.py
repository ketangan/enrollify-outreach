from src import contact_evidence, fetcher


def test_verify_exact_address_and_prefer_official_office(monkeypatch):
    page = fetcher.FetchedPage("https://school.org/", 200, text="Contact office@school.org")
    monkeypatch.setattr(fetcher, "fetch", lambda url: page)
    lead = {"website": page.url}
    assert contact_evidence.confirm(lead, "e@school.org") == ("", "")
    assert contact_evidence.confirm(lead, "e@school.org", allow_replacement=True) == ("office@school.org", page.url)
    page.text = "Contact e@school.org"
    assert contact_evidence.confirm(lead, "e@school.org") == ("e@school.org", page.url)


def test_other_branch_or_unrelated_redirect_is_insufficient(monkeypatch):
    lead = {"website": "https://school.org/west", "city": "Westville"}
    pages = {lead["website"]: fetcher.FetchedPage(lead["website"], 200),
             "https://school.org/east": fetcher.FetchedPage("https://school.org/east", 200, text="x@school.org")}
    monkeypatch.setattr(fetcher, "fetch", pages.__getitem__)
    assert contact_evidence.confirm(lead, "x@school.org", "https://school.org/east") == ("", "")
    pages[lead["website"]] = fetcher.FetchedPage("https://unrelated.org", 200, text="x@school.org")
    assert contact_evidence.confirm(lead, "x@school.org") == ("", "")
