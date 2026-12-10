"""Confirm outreach recipients against the school's own published contact details."""
import re
from urllib.parse import unquote, urlsplit

from src import fetcher, owner_finder

_EMAIL = re.compile(r"[A-Z0-9._%+'-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
_SHARED = {"facebook.com", "instagram.com", "yelp.com", "linkedin.com", "sites.google.com", "linktr.ee"}


def saved_source(lead):
    for line in str(lead.get("notes") or "").splitlines():
        if line.startswith("email_source="):
            return line.removeprefix("email_source=")
    return lead.get("owner_source_url", "")


def _host(url):
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def _published(page):
    text = page.contact_text + "\n" + page.text + "\n" + "\n".join(
        unquote(link["href"][7:].split("?")[0]) for link in page.outbound_links
        if link["href"].lower().startswith("mailto:")
    )
    return {m.lower() for m in _EMAIL.findall(text)
            if not owner_finder.EMAIL_BLOCKLIST_RE.search(m) and not m.lower().endswith((".png", ".jpg", ".svg"))}


def confirm(lead, candidate, source="", *, allow_replacement=False):
    """Return (address, evidence URL). Keep branch-specific URLs within that branch."""
    website = str(lead.get("website") or "").strip()
    if not website:
        return "", ""
    if "://" not in website:
        website = "https://" + website
    host = _host(website)
    if not host or host in _SHARED:
        return "", ""
    candidate = candidate.strip().lower()
    path = urlsplit(website).path.rstrip("/")
    city = str(lead.get("city") or "").strip().lower()
    urls = [website, source]
    seen = set()
    options = {}
    for url in urls:
        if not url or url in seen or _host(url) != host or urlsplit(url).scheme not in {"http", "https"}:
            continue
        seen.add(url)
        page = fetcher.fetch(url)
        if page.error and url == website and url.startswith("http://"):
            page = fetcher.fetch("https://" + url[7:])
        if page.error or _host(page.url) != host:
            continue
        if path and not (urlsplit(page.url).path.rstrip("/") == path or
                urlsplit(page.url).path.startswith(path + "/") or (city and city in page.text.lower())):
            continue
        emails = _published(page)
        if candidate in emails:
            return candidate, page.url
        for address in emails:
            local = address.split("@")[0]
            if len(local) > 1 and ((address.split("@")[1] == host and local in {"info", "office", "hello", "contact", "admissions", "enrollment", "frontdesk"})
                                  or (address.endswith("@gmail.com") and len(emails) == 1 and
                                      re.sub(r"[^a-z0-9]", "", str(lead.get("name", "")).lower()) == local)):
                options[address] = page.url
        if url == website:
            urls.append(fetcher.find_contact_url([page]))
    if allow_replacement and len(options) == 1:
        return next(iter(options.items()))
    return "", ""
