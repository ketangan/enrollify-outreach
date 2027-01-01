"""
Gmail API client for Pontora outreach mail.

Responsibilities:
- Build RFC 2822 messages from rendered templates.
- Create Gmail drafts for manual review and manual sending.
- Read Gmail Drafts/Sent/Inbox for audit, sent sync, replies, and bounces.

Gmail requires the gmail.compose scope to create drafts. That scope can also
call Gmail's send endpoints, so the draft-only guarantee is enforced here:
the generic send implementation fails closed. Outreach mail must remain
draft-only until Ketan reviews and sends it in Gmail. The only send path is a
narrow allowlisted internal notification for operational summaries.
"""

from __future__ import annotations

import base64
import email
import email.header
import email.utils
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from src import config, drafter

logger = logging.getLogger(__name__)

_RETRYABLE_HTTP_STATUSES = {500, 502, 503, 504}

# Gmail's 403 is overloaded: most 403s (bad scope, not found) mean the
# request itself is invalid and retrying won't help, but these specific
# reasons mean "you're going too fast" — the request would succeed later.
_RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}

# Per-message-fetch pacing for the list-then-get-each-one loops below
# (fetch_sent_messages, fetch_inbox_replies, fetch_inbox_raw_messages,
# fetch_drafts). These call messages().get(format="raw") once per message
# with no gap between calls, which is what actually trips Gmail's
# per-minute quota as sent/reply volume grows — retrying after the fact
# isn't enough on its own if every run immediately re-triggers the same
# burst.
#
# messages().get(format="raw") costs 20 quota units (Gmail API reference:
# developers.google.com/workspace/gmail/api/reference/quota). The
# 2026-09-03 run kept hitting rateLimitExceeded even at 0.15s pacing
# (~6.7 calls/sec = ~8,000 units/min sustained) — that only makes sense if
# this project is on Gmail's newer 6,000-units/minute/user tier rather
# than the older 15,000 default, so size pacing off the lower number.
# Target ~50% of that ceiling, not 100%: messages().list() pagination and
# the other fetch loops in the same script run close together in the same
# rolling window, and this needs headroom for them too, not just itself.
_GMAIL_GET_QUOTA_UNITS = 20
_GMAIL_USER_QUOTA_PER_MINUTE = 6000
_QUOTA_SAFETY_FACTOR = 0.5
_INTER_FETCH_DELAY = 60.0 / (
    (_GMAIL_USER_QUOTA_PER_MINUTE * _QUOTA_SAFETY_FACTOR) / _GMAIL_GET_QUOTA_UNITS
)


def _is_rate_limit_error(err) -> bool:
    """True for a 403/429 whose reason indicates Gmail's rate limiter
    specifically, as opposed to a genuine client error. error_details is a
    list of {"reason": ..., ...} dicts for this shape of error — see
    googleapiclient.errors.HttpError._get_reason."""
    if getattr(err.resp, "status", None) not in (403, 429):
        return False
    details = err.error_details
    if isinstance(details, list):
        return any(isinstance(d, dict) and d.get("reason") in _RATE_LIMIT_REASONS for d in details)
    return False


def _execute_with_retry(request, *, max_attempts: int = 3, base_delay: float = 2.0):
    """Execute a Gmail API request, retrying transient server errors and
    rate-limit responses.

    Gmail's API occasionally returns a bare 500 "Internal error encountered"
    (backendError) on an otherwise-valid request — retrying the same request
    typically succeeds, so a short backoff is enough. A rate-limit response
    needs a much longer wait: Gmail enforces it as a per-minute bucket, so a
    short retry just lands in the same still-exhausted window. Other client
    errors (4xx) aren't retried since trying again won't fix them.
    """
    from googleapiclient.errors import HttpError

    for attempt in range(1, max_attempts + 1):
        try:
            return request.execute()
        except HttpError as err:
            status = getattr(err.resp, "status", None)
            rate_limited = _is_rate_limit_error(err)
            if not (status in _RETRYABLE_HTTP_STATUSES or rate_limited) or attempt == max_attempts:
                raise
            delay = 20.0 * attempt if rate_limited else base_delay * attempt
            logger.warning(
                "Gmail API %s error %s (attempt %d/%d). Retrying in %.1fs.",
                "rate-limit" if rate_limited else "transient",
                status, attempt, max_attempts, delay,
            )
            time.sleep(delay)

GMAIL_COMPOSE_SCOPE = "https://www.googleapis.com/auth/gmail.compose"
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SCOPES = [GMAIL_COMPOSE_SCOPE, GMAIL_READONLY_SCOPE]

GMAIL_DRAFTS_WEB_URL = "https://mail.google.com/mail/u/0/#drafts"
GMAIL_INBOX_WEB_URL = "https://mail.google.com/mail/u/0/#inbox"

_profile_checked = False


@dataclass
class DraftMessage:
    to_email: str
    subject: str
    date_str: str
    uid: str


@dataclass
class SentMessage:
    message_id: str
    to_email: str
    subject: str
    sent_at: datetime
    gmail_id: str
    thread_id: str = ""
    in_reply_to: str = ""
    references: list[str] | None = None
    template_key: str = ""
    lead_id: str = ""
    is_local: bool | None = None
    forwarded_lead: str = ""
    forwarded_key: str = ""


@dataclass
class InboxReply:
    from_email: str
    subject: str
    in_reply_to: str
    references: list[str]
    received_at: datetime
    gmail_id: str
    snippet: str
    body: str = ""
    auto_submitted: bool = False


@dataclass
class RawInboxMessage:
    gmail_id: str
    subject: str
    from_email: str
    in_reply_to: str
    received_at: datetime
    body: str


def _lazy_import_google():
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
    except ImportError as e:
        raise RuntimeError(
            "Gmail API dependencies are missing. Run: pip install -r requirements.txt"
        ) from e
    return Request, Credentials, build


def _load_credentials():
    Request, Credentials, _ = _lazy_import_google()

    token_path = Path(config.GMAIL_TOKEN_PATH)
    if not token_path.exists():
        raise RuntimeError(
            f"Gmail token file not found at {token_path}. "
            "Run: python scripts/setup_gmail_oauth.py"
        )

    creds = Credentials.from_authorized_user_file(str(token_path), GMAIL_SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        _save_refreshed_token(token_path, creds)

    if not creds or not creds.valid:
        raise RuntimeError(
            "Gmail OAuth credentials are invalid. "
            "Run: python scripts/setup_gmail_oauth.py"
        )

    return creds


def _save_refreshed_token(token_path: Path, creds) -> None:
    try:
        token_path.write_text(creds.to_json(), encoding="utf-8")
    except OSError as e:
        # Render/GitHub secret files may be read-only. That is okay: the
        # refresh token remains enough for the next process to refresh again.
        logger.info("Could not persist refreshed Gmail token at %s: %s", token_path, e)


def get_service():
    """Return an authenticated Gmail API service for the configured mailbox."""
    _, _, build = _lazy_import_google()
    service = build("gmail", "v1", credentials=_load_credentials(), cache_discovery=False)
    _assert_service_profile_matches(service)
    return service


def _assert_service_profile_matches(service) -> None:
    """Fail closed if the OAuth token belongs to the wrong Gmail mailbox."""
    global _profile_checked
    if _profile_checked:
        return

    profile = service.users().getProfile(userId="me").execute()
    actual = str(profile.get("emailAddress", "")).strip().lower()
    expected = config.OUTREACH_EMAIL.strip().lower()
    if actual != expected:
        raise RuntimeError(
            f"Gmail token is authorized for {actual or '(unknown mailbox)'}, "
            f"but OUTREACH_EMAIL is {expected}. Run scripts/setup_gmail_oauth.py "
            "with the Pontora outreach mailbox."
        )
    _profile_checked = True


def verify_profile_email() -> str:
    """Return the Gmail address authorized by the token."""
    service = get_service()
    profile = service.users().getProfile(userId="me").execute()
    return str(profile.get("emailAddress", "")).strip().lower()


def _encode_message(msg: EmailMessage) -> str:
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


def _decode_raw(raw: str) -> bytes:
    padding = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode((raw + padding).encode("ascii"))


def _html_to_plain(html: str) -> str:
    """Bare-bones HTML to plain-text converter for multipart alternatives."""
    text = html
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</li>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<li>", "- ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def build_message(
    to_email: str,
    subject: str,
    html_body: str,
    from_name: str = "Ketan",
    reply_to: str | None = None,
) -> EmailMessage:
    """Construct an RFC 2822 message ready for Gmail Drafts."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, config.OUTREACH_EMAIL))
    msg["To"] = to_email
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=config.OUTREACH_DOMAIN)
    if reply_to:
        msg["Reply-To"] = reply_to

    plain = _html_to_plain(html_body)
    msg.set_content(plain)
    msg.add_alternative(html_body, subtype="html")
    return msg


def build_threaded_reply(
    to_email: str,
    subject: str,
    html_body: str,
    in_reply_to_message_id: str,
    from_name: str = "Ketan",
) -> EmailMessage:
    """
    Build a follow-up draft that should thread under the original message.
    Gmail primarily uses Subject, In-Reply-To, and References for threading.
    """
    msg = build_message(
        to_email=to_email,
        subject=subject,
        html_body=html_body,
        from_name=from_name,
    )
    if in_reply_to_message_id:
        msg["In-Reply-To"] = in_reply_to_message_id
        msg["References"] = in_reply_to_message_id
    return msg


def upload_draft(msg: EmailMessage, thread_id: str = "") -> tuple[bool, str]:
    """
    Create a Gmail draft.
    Returns (success, error_message_or_empty).
    """
    try:
        service = get_service()
        message = {"raw": _encode_message(msg)}
        if thread_id:
            message["threadId"] = thread_id
        service.users().drafts().create(
            userId="me",
            body={"message": message},
        ).execute()
        return True, ""
    except Exception as e:
        return False, f"gmail_draft_create_failed:{type(e).__name__}:{e}"


def _recipient_addresses(raw: str) -> set[str]:
    return {
        addr.lower().strip()
        for _, addr in email.utils.getaddresses([raw or ""])
        if addr.strip()
    }


def send_internal_notification(
    to_email: str,
    subject: str,
    html_body: str,
) -> tuple[bool, str]:
    """
    Send an internal operational notification.

    This is intentionally not a general mail sender. It may only send to the
    configured SUMMARY_EMAIL_TO recipient(s), so outreach emails remain
    draft-only/manual-review.
    """
    allowed = _recipient_addresses(config.SUMMARY_EMAIL_TO)
    requested = _recipient_addresses(to_email)
    if not allowed:
        return False, "gmail_internal_notification_disabled:no_summary_email_to"
    if not requested:
        return False, "gmail_internal_notification_failed:no_recipient"
    if not requested.issubset(allowed):
        return False, "gmail_internal_notification_blocked:recipient_not_allowlisted"

    msg = build_message(
        to_email=to_email,
        subject=subject,
        html_body=html_body,
        from_name=f"{config.BRAND_NAME} Outreach",
    )

    try:
        service = get_service()
        service.users().messages().send(
            userId="me",
            body={"raw": _encode_message(msg)},
        ).execute()
        return True, ""
    except Exception as e:
        return False, f"gmail_internal_notification_failed:{type(e).__name__}:{e}"


def send_message(msg: EmailMessage) -> tuple[bool, str]:
    """
    Deliberately disabled.

    gmail.compose is required for draft creation and can technically call
    Gmail send endpoints, so keep this function as an explicit guard while
    migrating old call sites.
    """
    return False, "gmail_send_disabled:manual_review_required"


def _parse_addr(raw: str) -> str:
    if not raw:
        return ""
    _, addr = email.utils.parseaddr(raw)
    return (addr or "").lower().strip()


def _parse_datetime(date_hdr: str, internal_date_ms: str | int | None = None) -> datetime:
    try:
        if date_hdr:
            dt = email.utils.parsedate_to_datetime(date_hdr)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt
    except Exception:
        pass

    try:
        if internal_date_ms:
            return datetime.fromtimestamp(int(internal_date_ms) / 1000, tz=timezone.utc)
    except Exception:
        pass

    return datetime.now(timezone.utc)


def _message_from_gmail_resource(resource: dict) -> email.message.Message | None:
    raw = resource.get("raw")
    if not raw and isinstance(resource.get("message"), dict):
        raw = resource["message"].get("raw")
    if not raw:
        return None
    return email.message_from_bytes(_decode_raw(raw))


def _extract_body(msg: email.message.Message) -> str:
    chunks: list[str] = []
    try:
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_maintype() == "multipart":
                    continue
                content_type = part.get_content_type()
                if content_type not in (
                    "text/plain",
                    "text/html",
                    "message/delivery-status",
                    "message/rfc822",
                    "message/global-delivery-status",
                ):
                    continue
                payload = part.get_payload(decode=True)
                if payload:
                    decoded = payload.decode(
                        part.get_content_charset() or "utf-8",
                        errors="replace",
                    )
                    chunks.append(_html_to_plain(decoded) if content_type == "text/html" else decoded)
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                decoded = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
                if msg.get_content_type() == "text/html":
                    decoded = _html_to_plain(decoded)
                chunks.append(decoded)
    except Exception:
        return ""
    return "\n\n".join(chunks).strip()


def _snippet_from_body(body: str, max_chars: int = 300) -> str:
    return re.sub(r"\s+", " ", body or "")[:max_chars]


def _snippet_from_resource(resource: dict, max_chars: int = 300) -> str:
    return re.sub(r"\s+", " ", str(resource.get("snippet", "") or ""))[:max_chars]


def _list_draft_ids(service, since_days: int) -> list[str]:
    query = f"newer_than:{since_days}d"
    draft_ids: list[str] = []
    page_token = None
    while True:
        req = service.users().drafts().list(
            userId="me",
            q=query,
            pageToken=page_token,
            maxResults=100,
        )
        resp = _execute_with_retry(req)
        draft_ids.extend(d["id"] for d in resp.get("drafts", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return draft_ids


def _list_message_ids(service, query: str) -> list[str]:
    message_ids: list[str] = []
    page_token = None
    while True:
        req = service.users().messages().list(
            userId="me",
            q=query,
            pageToken=page_token,
            maxResults=100,
        )
        resp = _execute_with_retry(req)
        message_ids.extend(m["id"] for m in resp.get("messages", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return message_ids


def fetch_drafts(since_days: int = 90) -> list[DraftMessage]:
    """Read recent Gmail Drafts."""
    service = get_service()
    drafts: list[DraftMessage] = []
    for draft_id in _list_draft_ids(service, since_days):
        resource = _execute_with_retry(service.users().drafts().get(
            userId="me",
            id=draft_id,
            format="raw",
        ))
        time.sleep(_INTER_FETCH_DELAY)
        msg = _message_from_gmail_resource(resource)
        if not msg:
            continue
        to_email = _parse_addr(msg.get("To", ""))
        if not to_email:
            continue
        drafts.append(
            DraftMessage(
                to_email=to_email,
                subject=(msg.get("Subject") or "").strip(),
                date_str=(msg.get("Date") or "").strip(),
                uid=draft_id,
            )
        )
    return drafts


def stamp_outreach_draft(msg: EmailMessage, lead: dict, template_key: str) -> None:
    msg["X-Pontora-Template"] = template_key
    msg["X-Pontora-Lead"] = str(lead["id"]).strip()
    msg["X-Pontora-Local"] = "yes" if drafter.is_local(lead.get("zip")) else "no"


def _sent_attribution(msg: email.message.Message) -> dict:
    key = (msg.get("X-Pontora-Template") or "").strip()
    lead_id = (msg.get("X-Pontora-Lead") or "").strip()
    local = (msg.get("X-Pontora-Local") or "").strip()
    segment, _, method = key.partition("__")
    if (segment in drafter.CATEGORY_SEGMENTS.values() and method in (*drafter.METHODS, "follow_up")
            and lead_id and local in ("yes", "no")):
        return dict(template_key=key, lead_id=lead_id, is_local=local == "yes")

    from src.outreach_location import Tier

    # Gmail's editor can rebuild a draft and drop custom headers. Its campaign
    # links and the rendered location wording identify the same send.
    for part in msg.walk():
        if part.get_content_type() != "text/html" or part.get_content_disposition() == "attachment":
            continue
        raw = part.get_payload(decode=True) or b""
        if b"utm_campaign=" not in raw:
            continue
        soup = BeautifulSoup(raw.decode(part.get_content_charset() or "utf-8", errors="replace"), "html.parser")
        for quoted in soup.select("blockquote, .gmail_quote"):
            quoted.decompose()
        text = " ".join(soup.stripped_strings)
        for anchor in soup.select("a[href]"):
            href = anchor["href"]
            if not href.startswith("https://mypontora.com/"):
                continue
            params = parse_qs(urlsplit(href).query)
            campaign = params.get("utm_campaign", [""])[0]
            lead_id = params.get("utm_content", [""])[0]
            if not lead_id or params.get("utm_source") != ["outreach"]:
                continue
            if campaign.startswith("followup_"):
                segment = campaign.removeprefix("followup_")
                method = "follow_up"
                local_phrase, remote_phrase = drafter.LOCAL_OFFER, drafter.REMOTE_OFFER
            elif campaign.startswith("first_"):
                segment, _, method = campaign.removeprefix("first_").partition("_")
                if method not in drafter.METHODS:
                    continue
                local_phrase, remote_phrase = drafter.LOCAL_BASE, drafter.REMOTE_BASE
            else:
                continue
            local_match = local_phrase in text
            if method == "follow_up":
                local_match |= drafter.LEGACY_LOCAL_OFFER in text
            nonlocal_match = remote_phrase in text
            if method != "follow_up":
                nonlocal_match |= Tier.REGIONAL.value in text or "one of the co-founders of Pontora." in text
            if segment in drafter.CATEGORY_SEGMENTS.values() and local_match != nonlocal_match:
                return dict(template_key=f"{segment}__{method}", lead_id=lead_id, is_local=local_match)
    return {}


def _forwarded_campaign(msg):
    """Read original campaign links inside a forward, independently of its new subject."""
    if (msg.get("Cc") or msg.get("Bcc") or len(email.utils.getaddresses(msg.get_all("To", []))) != 1):
        return {}
    links = set()
    forwarded = False
    for part in msg.walk():
        if part.get_content_type() != "text/html" or part.get_filename():
            continue
        raw = part.get_payload(decode=True) or b""
        if b"utm_campaign=" not in raw:
            continue
        soup = BeautifulSoup(raw.decode(part.get_content_charset() or "utf-8", "replace"), "html.parser")
        forwarded |= bool(re.search(r"forwarded message|begin forwarded", soup.get_text(" "), re.I))
        for link in soup.select('a[href^="https://mypontora.com/"]'):
            params = parse_qs(urlsplit(link["href"]).query)
            if params.get("utm_source") == ["outreach"]:
                links.add((tuple(params.get("utm_content", [])), tuple(params.get("utm_campaign", []))))
    if not forwarded or len(links) != 1:
        return {}
    ids, campaigns = links.pop()
    if len(ids) != 1 or len(campaigns) != 1 or not campaigns[0].startswith("first_"):
        return {}
    segment, _, method = campaigns[0][6:].partition("_")
    if segment in drafter.CATEGORY_SEGMENTS.values() and method in drafter.METHODS:
        return dict(forwarded_lead=ids[0], forwarded_key=f"{segment}__{method}")
    return {}


def fetch_sent_messages(since_days: int = 30) -> list[SentMessage]:
    """Pull recent Gmail Sent items."""
    service = get_service()
    results: list[SentMessage] = []
    for gmail_id in _list_message_ids(service, f"in:sent newer_than:{since_days}d"):
        resource = _execute_with_retry(service.users().messages().get(
            userId="me",
            id=gmail_id,
            format="raw",
        ))
        time.sleep(_INTER_FETCH_DELAY)
        msg = _message_from_gmail_resource(resource)
        if not msg:
            continue

        message_id = (msg.get("Message-ID") or "").strip()
        to_email = _parse_addr(msg.get("To", ""))
        subject = (msg.get("Subject") or "").strip()
        if not message_id or not to_email:
            continue

        references_raw = (msg.get("References") or "").strip()
        results.append(
            SentMessage(
                message_id=message_id,
                to_email=to_email,
                subject=subject,
                sent_at=_parse_datetime(msg.get("Date", ""), resource.get("internalDate")),
                gmail_id=gmail_id,
                thread_id=str(resource.get("threadId", "")),
                in_reply_to=(msg.get("In-Reply-To") or "").strip(),
                references=re.findall(r"<[^>]+>", references_raw),
                **_sent_attribution(msg),
                **_forwarded_campaign(msg),
            )
        )
    return results


def fetch_inbox_replies(since_days: int = 30, include_all: bool = False) -> list[InboxReply]:
    """
    Pull recent Gmail inbox messages. By default returns only threaded replies.
    Pass include_all=True to include messages without reply headers.
    """
    service = get_service()
    results: list[InboxReply] = []
    query = f"in:inbox newer_than:{since_days}d"
    if include_all:
        query = f"newer_than:{since_days}d"
        sender = config.OUTREACH_EMAIL.strip()
        if sender:
            query = f"{query} -from:{sender}"

    for gmail_id in _list_message_ids(service, query):
        resource = _execute_with_retry(service.users().messages().get(
            userId="me",
            id=gmail_id,
            format="raw",
        ))
        time.sleep(_INTER_FETCH_DELAY)
        msg = _message_from_gmail_resource(resource)
        if not msg:
            continue

        in_reply_to = (msg.get("In-Reply-To") or "").strip()
        references_raw = (msg.get("References") or "").strip()
        if not include_all and not in_reply_to and not references_raw:
            continue

        body = _extract_body(msg)
        snippet = _snippet_from_body(body) or _snippet_from_resource(resource)
        if not body:
            body = snippet
        results.append(
            InboxReply(
                auto_submitted=str(msg.get("Auto-Submitted", "")).lower().split(";")[0].strip() == "auto-replied",
                from_email=_parse_addr(msg.get("From", "")),
                subject=(msg.get("Subject") or "").strip(),
                in_reply_to=in_reply_to,
                references=re.findall(r"<[^>]+>", references_raw),
                received_at=_parse_datetime(msg.get("Date", ""), resource.get("internalDate")),
                gmail_id=gmail_id,
                snippet=snippet,
                body=body,
            )
        )
    return results


def fetch_inbox_raw_messages(since_days: int = 30) -> list[RawInboxMessage]:
    """Pull recent Inbox messages with full text bodies for bounce parsing."""
    service = get_service()
    results: list[RawInboxMessage] = []
    for gmail_id in _list_message_ids(service, f"in:inbox newer_than:{since_days}d"):
        resource = _execute_with_retry(service.users().messages().get(
            userId="me",
            id=gmail_id,
            format="raw",
        ))
        time.sleep(_INTER_FETCH_DELAY)
        msg = _message_from_gmail_resource(resource)
        if not msg:
            continue
        results.append(
            RawInboxMessage(
                gmail_id=gmail_id,
                subject=(msg.get("Subject") or "").strip(),
                from_email=_parse_addr(msg.get("From", "")),
                in_reply_to=(msg.get("In-Reply-To") or "").strip(),
                received_at=_parse_datetime(msg.get("Date", ""), resource.get("internalDate")),
                body=_extract_body(msg),
            )
        )
    return results


def fetch_sent_email_body(message_id: str) -> str:
    """
    Fetch the body of a previously sent email from Gmail Sent by Message-ID.
    Returns plain text body, or empty string on failure.
    """
    if not message_id:
        return ""

    service = get_service()
    needle = message_id.strip().strip("<>")
    queries = [
        f"in:sent rfc822msgid:{needle}",
        f"in:anywhere rfc822msgid:{needle}",
    ]
    for query in queries:
        ids = _list_message_ids(service, query)
        if not ids:
            continue
        resource = _execute_with_retry(service.users().messages().get(
            userId="me",
            id=ids[0],
            format="raw",
        ))
        msg = _message_from_gmail_resource(resource)
        if msg:
            return _extract_body(msg)

    logger.warning("Sent Gmail message not found for message-id %s", message_id[:50])
    return ""


@dataclass(frozen=True)
class FollowupOriginal:
    recipient: str
    subject: str
    greeting: str
    school: str
    template_key: str


def _sent_opening(message, forwarded=False):
    """Prefer the visible HTML copy. Gmail can leave an older plain alternative."""
    parts = list(message.walk())
    for mime in ("text/html", "text/plain"):
        for part in parts:
            if part.get_content_type() != mime or part.get_filename():
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            if mime == "text/html":
                soup = BeautifulSoup(text, "html.parser")
                for tag in soup.select("style, script" if forwarded else "blockquote, .gmail_quote, style, script"):
                    tag.decompose()
                for tag in soup.select("br"):
                    tag.replace_with("\n")
                for tag in soup.select("p, div"):
                    if forwarded:
                        tag.insert_before("\n")
                    tag.append("\n")
                text = soup.get_text()
            # Apple Mail can put a BOM in its own div before the visible greeting.
            text = re.sub(r"[\ufeff\u200b\u2060\u200e\u200f]", "", text)
            lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
            if forwarded:
                for index, line in enumerate(lines):
                    if re.match(r"^(Hi|Hello|Dear|Hey|Good morning|Good afternoon)\b", line, re.I):
                        return lines[index:]
                continue
            if lines:
                return lines
    return []


def sent_followup_details(original, lead):
    if original.get("Message-ID", "").strip("<> ") != lead["sent_message_id"].strip("<> "):
        return None
    # Gmail edits can strip some or all custom headers. A surviving conflict
    # still rules out this thread even when full attribution is unavailable.
    for value in original.get_all("X-Pontora-Lead", []):
        if value.strip() and value.strip() != str(lead.get("id") or "").strip():
            return None
    recipients = email.utils.getaddresses(original.get_all("To", []))
    if len(recipients) != 1 or not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+", recipients[0][1]):
        return None
    attribution = _sent_attribution(original)
    if attribution and (attribution.get("lead_id") != lead.get("id")
                        or not drafter.saved_segment(attribution.get("template_key"))):
        return None
    subject = str(email.header.make_header(email.header.decode_header(original.get("Subject", "")))).strip()
    if not subject:
        return None
    forwarded = _forwarded_campaign(original)
    if forwarded and forwarded["forwarded_lead"] != lead.get("id"):
        return None
    lines = _sent_opening(original, forwarded=bool(forwarded))
    opening = " ".join(lines[:4])
    greeting = re.match(r"^(?:Hi|Hello|Hey|Dear|Good morning|Good afternoon)\b[^,!?]{0,100}[,!](?=\s|$)", lines[0] if lines else "", re.I)
    salutation = greeting[0] if greeting else ""
    if not greeting and lines and re.fullmatch(r"(?:Hi|Hello|Hey|Dear)\b[^!?,]{0,80}", lines[0], re.I):
        salutation = lines[0] + ","
    if not salutation:
        logger.warning("Follow-up held: could not read the original greeting for %s", lead.get("id"))
        return None
    old_subject = re.fullmatch(r"(?:Enrollment at|Trial classes at|Sign-ups at|Question about) (.{1,180})", subject, re.I)
    school = old_subject[1] if old_subject else "your school"
    for pattern in (r"I was on (.+?)[’']s website and noticed", r"website for (.+?) and noticed", r"families can call (.+?) to get started",
                    r"families can come to (.+?) to sign up"):
        match = re.search(pattern, opening, re.I)
        if match and len(match[1]) <= 180:
            school = match[1]
            break
    return FollowupOriginal(recipients[0][1], subject, salutation, school, attribution.get("template_key", ""))


def find_followup_original(lead):
    """Locate the exact sent message and avoid drafting in an already active thread."""
    service = get_service()
    needle = lead["sent_message_id"].strip("<> ")
    ids = _list_message_ids(service, f"in:sent rfc822msgid:{needle}")
    if not ids:
        return "", None
    resource = _execute_with_retry(service.users().messages().get(userId="me", id=ids[0], format="raw"))
    thread_id = resource["threadId"]
    thread = _execute_with_retry(service.users().threads().get(userId="me", id=thread_id, format="minimal"))
    messages = thread.get("messages", [])
    from src.reply_schedule import state
    automated = state(lead).get("ids", [])
    messages = [m for m in messages if m["id"] not in automated or "SENT" in m.get("labelIds", [])]
    if len(messages) != 1 or messages[0]["id"] != ids[0] or "SENT" not in messages[0].get("labelIds", []):
        return thread_id, None
    msg = _message_from_gmail_resource(resource)
    return thread_id, sent_followup_details(msg, lead) if msg else None


def extract_first_line(body: str) -> str:
    """Extract the first non-empty content line from an email body."""
    if not body:
        return ""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""
