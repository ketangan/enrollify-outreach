"""Confirm outreach recipients against the school's own published contact details."""
import re
from urllib.parse import unquote, urlsplit

from src import fetcher, owner_finder, owner_web_search

_EMAIL = re.compile(r"[A-Z0-9._%+'-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
_SHARED = {"facebook.com", "instagram.com", "yelp.com", "linkedin.com", "sites.google.com", "linktr.ee"}


def manual_recipient(lead, address):
    """Manual approval belongs only to the exact saved recipient."""
    return (str(lead.get("email_confidence") or "").strip().lower() == "manual"
            and str(lead.get("best_email") or "").strip().casefold() == address.strip().casefold()
            and bool(re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", address.strip())))


def approved_recipient(lead, address):
    return manual_recipient(lead, address) or bool(confirm(lead, address, saved_source(lead))[0])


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


_PHONE = re.compile(r"(?<!\d)(?:\+?1[ .-]*)?\(?\d{3}\)?[ .-]*\d{3}[ .-]*\d{4}(?!\d)")


def _digits(number):
    return re.sub(r"\D", "", str(number or ""))[-10:]


def _campus_addresses(lead, page):
    emails = _published(page)
    city = str(lead.get("city") or "").strip().casefold()
    zipcode = str(lead.get("zip") or "")[:5]
    phone = _digits(lead.get("phone"))
    text = (page.contact_context or page.text).lower()
    phones = {_digits(m[0]) for m in _PHONE.finditer(text)}
    # A lone mailbox next to a different campus phone is not proof either.
    multiple = len(emails) > 1 or len(phones) > 1
    conflicting_phone = bool(phone and phones and phone not in phones)
    accepted = set()
    for email in emails:
        location = page.embedded_contacts.get(email)
        if location:
            town, code, tel = location
            pairs = [(city, town.strip().casefold()), (zipcode, code[:5]), (phone, _digits(tel))]
            comparisons = [a == b for a, b in pairs if a and b]
            if comparisons and all(comparisons):
                accepted.add(email)
        elif not multiple and not conflicting_phone:
            accepted.add(email)
    if not multiple:
        return accepted
    # Keep evidence local to the mailbox. A city elsewhere on a directory
    # page cannot validate a different campus's address.
    matches = list(_EMAIL.finditer(text))
    for i, match in enumerate(matches):
        email = match[0]
        if email not in emails or page.embedded_contacts.get(email):
            continue
        start = matches[i-1].end() if i else 0
        end = matches[i+1].start() if i+1 < len(matches) else len(text)
        before = text[max(start, match.start()-105):match.start()]
        after = text[match.end():min(end, match.end()+48)]
        local_phones = {_digits(m[0]) for m in _PHONE.finditer(before + " " + after)}
        local_zips = re.findall(r"\b[A-Za-z]{2},?\s+(\d{5})\b", before)
        if local_zips and zipcode and local_zips[-1] != zipcode:
            continue
        if phone and local_phones:
            # A tightly packed directory can put a neighbour's number in
            # the same window. Require another local identifier in that case.
            if phone in local_phones and (len(local_phones) == 1 or
                    (zipcode and local_zips and local_zips[-1] == zipcode)):
                accepted.add(email)
        elif not conflicting_phone and ((city and re.search(rf"\b{re.escape(city)}\b", before.casefold())) or (
                zipcode and local_zips and local_zips[-1] == zipcode)):
            accepted.add(email)
    return accepted


def confirm(lead, candidate, source="", *, allow_replacement=False):
    """Return (address, evidence URL). Keep branch-specific URLs within that branch."""
    website = str(lead.get("website") or "").strip()
    if not website:
        return "", ""
    if "://" not in website:
        website = "https://" + website
    host = _host(website)
    if not host or any(host == domain or host.endswith("." + domain) for domain in _SHARED):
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
        emails = _campus_addresses(lead, page)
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

def discover(lead, client):
    """Try the school index, then Facebook's public search listings. Return live proof or review notes."""
    website = str(lead.get("website") or "")
    host = _host(website if "://" in website else "https://" + website)
    school_site = host and not any(host == d or host.endswith("." + d) for d in _SHARED)
    targets = ([host] if school_site else []) + ["facebook.com"]
    review = []
    for domain in targets:
        sources = set()
        prompt = (
            f"Search site:{domain} for {lead.get('name', '')} in {lead.get('city', '')}, "
            f"{lead.get('state', '')}. Find the public contact email for this specific campus. "
            "Use indexed search results only. For Facebook use the school's own business Page, "
            "excluding groups, community posts and personal profiles. Check the name and location. "
            "Exclude recruiting or unrelated contacts. Return one JSON object with keys email and "
            "source_url (exact search result URL). Copy only a complete published address. "
            "If only a matching campus contact page is found, return its URL with empty email."
        )
        answer = owner_web_search._run_web_search(
            prompt, client, tool={**owner_web_search.WEB_SEARCH_TOOL, "allowed_domains": [domain]},
            collect_sources=sources,
        )
        if not isinstance(answer, dict):
            continue
        url = str(answer.get("source_url") or "").strip()
        address = str(answer.get("email") or "").strip().lower()
        if url not in sources or not url.startswith(("https://", "http://")):
            continue
        hostname = _host(url)
        if hostname != domain and not hostname.endswith("." + domain):
            continue
        if not _EMAIL.fullmatch(address) or owner_finder.EMAIL_BLOCKLIST_RE.search(address):
            address = ""
        if domain == "facebook.com":
            path = urlsplit(url).path.lower().strip("/")
            if not path or path.split("/")[0] in {"groups", "events", "login", "share", "sharer", "watch"}:
                continue
        else:
            verified, proof = confirm(lead, address, url, allow_replacement=True)
            if verified:
                return verified, proof, ""
        label = "Facebook Page" if domain == "facebook.com" else "School website"
        review.append(f"{label} (manual review): {address or 'Check contact page'} {url}")
    return "", "", "\n".join(review)
