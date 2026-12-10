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


def test_index_and_facebook_candidates_stay_in_review(monkeypatch):
    lead = {"website": "https://school.org/west", "city": "Westville", "name": "West School"}
    def search(prompt, client, *, tool, collect_sources):
        domain, = tool["allowed_domains"]
        url = "https://" + domain + "/west"
        collect_sources.add(url)
        return {"email": "hello@school.org", "source_url": url}
    monkeypatch.setattr(contact_evidence.owner_web_search, "_run_web_search", search)
    def fetch(url):
        assert "facebook" not in url
        return fetcher.FetchedPage(url, 200, text="Contact us")
    monkeypatch.setattr(fetcher, "fetch", fetch)
    addr, proof, notes = contact_evidence.discover(lead, object())
    assert not addr and not proof
    assert "https://facebook.com/west" in notes and "hello@school.org" in notes
    monkeypatch.setattr(fetcher, "fetch", lambda url: fetcher.FetchedPage(url, 200, text="hello@school.org"))
    assert contact_evidence.discover(lead, object()) == ("hello@school.org", lead["website"], "")


def test_search_cannot_supply_an_invented_source(monkeypatch):
    monkeypatch.setattr(contact_evidence.owner_web_search, "_run_web_search",
                        lambda *args, **kw: {"email": "a@example.org", "source_url": "https://facebook.com/example"})
    assert contact_evidence.discover({"website": "https://m.facebook.com/example"}, object()) == ("", "", "")
