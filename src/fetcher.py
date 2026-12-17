"""
Website fetching + HTML cleanup for Phase 3 classification.

Fetches a site's homepage and (on demand) enrollment-related sub-pages,
strips noise (scripts, styles, nav, footer), and returns compact text
plus a list of outbound links.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 12
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

# Highest-confidence links: these usually point directly to the admissions
# path and must outrank generic "program" or "portal" nav links.
HIGH_INTENT_ENROLLMENT_LINK_PATTERNS = [
    r"enroll",
    r"register",
    r"\bapply\b",
    r"application",
    r"admission",
    r"fsenrollment",
]

# Useful but weaker links. Portal/login may be parent-login only, while
# program/class/schedule pages often describe offerings before they explain
# how to apply. Keep them behind the explicit admissions/apply signals.
PORTAL_LINK_PATTERNS = [
    r"sign[-_\s]?up",
    r"join",
    r"portal",
    r"login",
]

PROGRAM_LINK_PATTERNS = [
    r"class(?:es)?",
    r"programs?",
    r"pricing",
    r"tuition",
    r"schedule",
]

# Backward-compatible union for code/tests that treat "primary" as all
# enrollment-ish links.
PRIMARY_ENROLLMENT_LINK_PATTERNS = (
    HIGH_INTENT_ENROLLMENT_LINK_PATTERNS
    + PORTAL_LINK_PATTERNS
    + PROGRAM_LINK_PATTERNS
)

# Useful but weaker links. Contact pages often clarify the enrollment path,
# but they should not crowd out stronger location/portal evidence.
SECONDARY_ENROLLMENT_LINK_PATTERNS = [
    r"contact",
    r"get[-_\s]?started",
]

LOCATION_LINK_PATTERNS = [
    r"studio",
    r"location",
    r"campus",
    r"branch",
]

# Tags we strip entirely — pure noise
NOISE_TAGS = [
    "script", "style", "noscript", "svg", "iframe",
    "aside",
]

MAX_TEXT_PER_PAGE = 8000  # chars

# Canva exported sites render visible text from a large JavaScript bootstrap
# payload. The static HTML body can look almost empty after scripts are stripped.
CANVA_TEXT_RE = re.compile(
    r'"a":\{"A":\[\{"A\?":"A","A":"((?:\\.|[^"\\])*)"'
)

# Cloudflare email protection — decodes /cdn-cgi/l/email-protection#<hex>
# The hex string is XOR-encrypted with its own first byte as the key.
# e.g. "83f4eaefefecf4efe4e6edc3e6ede4e6edeaf6f0efe6e2f1edeaede4ade0ecee"
#       → key = 0x83, decode remaining bytes XOR 0x83 → "mike@engeniuslearning.com"
CLOUDFLARE_EMAIL_HEX_RE = re.compile(
    r"/cdn-cgi/l/email-protection#([0-9a-fA-F]+)"
)


def _decode_cloudflare_email(hex_str: str) -> str:
    """Decode a Cloudflare-obfuscated email. Returns empty string on failure."""
    try:
        if len(hex_str) < 4 or len(hex_str) % 2 != 0:
            return ""
        key = int(hex_str[:2], 16)
        decoded_bytes = bytes(
            int(hex_str[i:i + 2], 16) ^ key
            for i in range(2, len(hex_str), 2)
        )
        decoded = decoded_bytes.decode("ascii", errors="ignore")
        # Basic sanity check — must look like an email
        if "@" in decoded and "." in decoded.split("@")[-1]:
            return decoded
    except (ValueError, UnicodeDecodeError):
        pass
    return ""


def _extract_cloudflare_emails(html: str) -> list[str]:
    """Find all Cloudflare-obfuscated emails in raw HTML."""
    emails = []
    for hex_str in CLOUDFLARE_EMAIL_HEX_RE.findall(html):
        decoded = _decode_cloudflare_email(hex_str)
        if decoded and decoded not in emails:
            emails.append(decoded)
    # Also handle <a data-cfemail="..."> form (Cloudflare's second pattern)
    # Example: <a class="__cf_email__" data-cfemail="83f4ea...">
    for hex_str in re.findall(r'data-cfemail="([0-9a-fA-F]+)"', html):
        decoded = _decode_cloudflare_email(hex_str)
        if decoded and decoded not in emails:
            emails.append(decoded)
    return emails


def _extract_canva_bootstrap_text(html: str) -> str:
    """Extract visible text chunks from Canva-exported site bootstrap data."""
    if "__canva" not in html and "window['bootstrap']" not in html:
        return ""

    chunks: list[str] = []
    seen: set[str] = set()
    for match in CANVA_TEXT_RE.finditer(html):
        raw = match.group(1)
        try:
            value = json.loads(f'"{raw}"')
        except json.JSONDecodeError:
            continue

        value = value.replace("\\n", "\n").replace("\\r", "\r").replace("\\t", "\t")
        clean = re.sub(r"\s+", " ", value).strip()
        if not clean:
            continue
        if "@" not in clean and sum(ch.isalpha() for ch in clean) < 2:
            continue
        if clean in seen:
            continue
        seen.add(clean)
        chunks.append(clean)

    return " ".join(chunks)


def _normalize_visible_text(text: str) -> str:
    """Convert decorative Unicode letters to normal text for matching."""
    return unicodedata.normalize("NFKC", text or "")


@dataclass
class FetchedPage:
    url: str
    status_code: int
    text: str = ""
    outbound_links: list[dict] = field(default_factory=list)  # {href, text}
    raw_html_snippet: str = ""  # short snippet for pattern-matching vendor URLs
    error: str = ""
    website_names: list[str] = field(default_factory=list)
    form_fields: list[list[str]] = field(default_factory=list)
    contact_text: str = ""
    contact_context: str = ""
    embedded_contacts: dict[str, tuple[str, str, str] | None] = field(default_factory=dict)


def _clean_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _same_domain(a: str, b: str) -> bool:
    try:
        da = urlparse(a).netloc.lower().lstrip("www.")
        db = urlparse(b).netloc.lower().lstrip("www.")
        return da and db and da == db
    except Exception:
        return False


def _registrable_domain(url: str) -> str:
    """
    Lightweight same-site grouping for common school domains.
    This intentionally handles the practical .com/.org/.net case without
    adding a public-suffix dependency for the outreach scraper.
    """
    try:
        host = urlparse(url).netloc.lower().split("@")[-1].split(":")[0]
        host = host.lstrip("www.")
        parts = [p for p in host.split(".") if p]
        if len(parts) < 2:
            return host
        return ".".join(parts[-2:])
    except Exception:
        return ""


def _same_site(a: str, b: str) -> bool:
    if _same_domain(a, b):
        return True
    da = _registrable_domain(a)
    db = _registrable_domain(b)
    return bool(da and db and da == db)


def _embedded_contacts(soup):
    """Read explicit mail links and business schema, never execute page scripts."""
    from html import unescape
    from urllib.parse import unquote

    contacts = {}
    for script in soup.find_all("script"):
        raw = script.string or ""
        if "mailto" in raw.lower():
            decoded = unquote(unescape(raw)).replace(r"\u0040", "@").replace(r"\u003A", ":")
            for address in re.findall(r"""(?i)mailto:([\w.+%-]+@[\w.-]+\.[a-z]{2,})""", decoded):
                contacts.setdefault(address.lower(), None)
        if "ld+json" not in str(script.get("type", "")).lower():
            continue
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        pending = [obj]
        while pending:
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(item)
            if not isinstance(item, dict):
                continue
            pending.append(item.get("@graph"))
            if item.get("@type") in ("Person", "Review", "Author"):
                continue
            addr = item.get("address")
            email = item.get("email")
            if not isinstance(addr, dict) or not isinstance(email, str):
                continue
            email = email.strip().lower().removeprefix("mailto:")
            if re.fullmatch(r"[\w.+%-]+@[\w.-]+\.[a-z]{2,}", email):
                contacts[email] = (str(addr.get("addressLocality") or ""),
                                   str(addr.get("postalCode") or ""), str(item.get("telephone") or ""))
    return contacts


def fetch(url: str) -> FetchedPage:
    """Fetch a URL and return cleaned text + outbound link info."""
    url = _clean_url(url)
    if not url:
        return FetchedPage(url="", status_code=0, error="empty_url")

    try:
        resp = requests.get(
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
    except requests.RequestException as e:
        return FetchedPage(url=url, status_code=0, error=f"request_failed:{type(e).__name__}")

    if resp.status_code >= 400:
        return FetchedPage(url=url, status_code=resp.status_code, error=f"http_{resp.status_code}")

    content_type = resp.headers.get("Content-Type", "")
    if "html" not in content_type.lower():
        return FetchedPage(url=url, status_code=resp.status_code, error=f"not_html:{content_type}")

    html = resp.text
    from src.school_identity import extract_website_names
    website_names = extract_website_names(html)
    # Save a raw snippet for vendor-pattern matching before stripping
    raw_snippet = html[:20000].lower()

    # Decode Cloudflare-obfuscated emails BEFORE BeautifulSoup mangles things.
    # These appear as either /cdn-cgi/l/email-protection#<hex> or
    # data-cfemail="<hex>" attributes. The visible link text shows "[email protected]"
    # which is useless to us; decoding recovers the real address.
    cf_emails = _extract_cloudflare_emails(html)

    canva_text = _extract_canva_bootstrap_text(html)

    soup = BeautifulSoup(html, "html.parser")

    embedded = _embedded_contacts(soup)
    # Strip noise tags
    for tag_name in NOISE_TAGS:
        for tag in soup.find_all(tag_name):
            tag.decompose()

    # Strip comments
    from bs4 import Comment
    for c in soup.find_all(string=lambda t: isinstance(t, Comment)):
        c.extract()

    # Extract outbound links BEFORE we kill them
    links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a.get("href", "").strip()
        text = _normalize_visible_text(a.get_text(" ", strip=True))
        if not href or href.startswith(("#", "javascript:", "tel:")):
            continue
        abs_url = urljoin(url, href)
        if abs_url in seen:
            continue
        seen.add(abs_url)
        links.append({"href": abs_url, "text": text[:80]})
        if len(links) >= 60:
            break

    # Input placeholders often carry the only visible clue that this is an
    # inquiry form. Keep field descriptions, never values entered in a form.
    form_fields = []
    for form in soup.find_all("form", limit=10):
        fields = []
        for control in form.select("input, textarea, select"):
            kind = str(control.get("type") or control.name).lower()
            if kind in {"hidden", "submit", "button", "reset"} or control.has_attr("disabled"):
                continue
            label = control.get("placeholder") or control.get("aria-label") or control.get("name", "")
            fields.append(f"{kind} {label}".strip()[:80])
        if fields:
            form_fields.append(fields[:16])

    # Extract text
    text = _normalize_visible_text(soup.get_text(" ", strip=True))
    if canva_text:
        text = f"{text} {_normalize_visible_text(canva_text)}".strip()
    text = re.sub(r"\s+", " ", text)
    # Keep complete email tokens from the footer and all mailto links even
    # when the classification text or navigation list is truncated.
    mail_links = [a["href"][7:].split("?")[0] for a in soup.select('a[href^="mailto:" i]')]
    contact_text = " ".join(re.findall(r"[^\s<>]+@[^\s<>]+", text) + mail_links + cf_emails + list(embedded))
    contact_context = text if contact_text else ""
    if len(text) > MAX_TEXT_PER_PAGE:
        text = text[:MAX_TEXT_PER_PAGE]

    # Append decoded Cloudflare emails so the downstream regex picks them up.
    # We append rather than inject inline because we want them visible to the
    # email-extraction regex even if the page text would otherwise be truncated
    # before we reach the email's natural position.
    if cf_emails:
        cf_suffix = " " + " ".join(cf_emails)
        text = (text + cf_suffix)[:MAX_TEXT_PER_PAGE + len(cf_suffix)]

    return FetchedPage(
        url=resp.url,
        status_code=resp.status_code,
        text=text,
        outbound_links=links,
        raw_html_snippet=raw_snippet,
        website_names=website_names,
        form_fields=form_fields,
        contact_text=contact_text,
        contact_context=contact_context,
        embedded_contacts=embedded,
    )


def find_contact_url(pages: list[FetchedPage]) -> str:
    """Find the school's contact page even when admissions and class links rank higher."""
    for page in pages:
        for link in page.outbound_links:
            href = link["href"]
            if not _same_site(pages[0].url, href):
                continue
            if re.search(r"\bcontact\b", link["text"], re.I) or re.search(
                r"/contact(?:[-_/?.]|$)", urlparse(href).path, re.I
            ):
                return href
    return ""


def find_enrollment_links(page: FetchedPage, max_links: int = 3) -> list[str]:
    """From a fetched homepage, pick up to max_links that look enrollment-related."""
    if not page.outbound_links:
        return []
    high_intent_pattern = re.compile("|".join(HIGH_INTENT_ENROLLMENT_LINK_PATTERNS), re.IGNORECASE)
    portal_pattern = re.compile("|".join(PORTAL_LINK_PATTERNS), re.IGNORECASE)
    program_pattern = re.compile("|".join(PROGRAM_LINK_PATTERNS), re.IGNORECASE)
    secondary_pattern = re.compile("|".join(SECONDARY_ENROLLMENT_LINK_PATTERNS), re.IGNORECASE)
    location_pattern = re.compile("|".join(LOCATION_LINK_PATTERNS), re.IGNORECASE)
    candidates = []
    base_url = page.url
    seen = set()
    for order, link in enumerate(page.outbound_links):
        href = link["href"]
        text = link["text"]
        if not _same_site(base_url, href):
            continue
        if href in seen:
            continue

        signal = f"{text} {href}"
        priority = None
        if high_intent_pattern.search(signal):
            priority = 0
        elif portal_pattern.search(signal):
            priority = 1
        elif program_pattern.search(signal):
            priority = 2
        elif location_pattern.search(text):
            # Location subdomains often carry the actual registration portal.
            # Do not inspect the full href here: domains like dancestudio.com
            # would make every link look like a location.
            priority = 3
        elif secondary_pattern.search(signal):
            priority = 4

        if priority is not None:
            seen.add(href)
            candidates.append((priority, order, href))

    candidates.sort(key=lambda item: (item[0], item[1]))
    return [href for _, _, href in candidates[:max_links]]
