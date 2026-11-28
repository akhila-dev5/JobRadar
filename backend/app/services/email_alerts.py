"""Read job-alert emails (Naukri, LinkedIn, Foundit) from your own mailbox over IMAP.

Why this exists: these portals have no public job-search API, but they already email you
the jobs that match your alerts. Reading *your own* mail with *your own* credentials is
allowed, unlike scraping their websites.

Privacy and safety rules implemented here:
  * Read-only: the folder is opened with readonly=True and messages are fetched with
    BODY.PEEK[], so nothing is marked as read, moved or deleted.
  * Only emails whose sender domain is in MAIL_ALERT_SENDERS are looked at (checked strictly
    on the parsed address, not by substring).
  * Only links that point at the portal's own domain and look like a job posting are kept.
    A phishing email that claims to be from a portal cannot inject a link to another site.
  * Only title, company, location, link and a short snippet are kept. Email bodies, subjects
    and addresses are never stored or logged.
  * The password comes from the environment (a Gmail app password), never from source code.

Limits: alert layouts are decided by the portals and can change. Extraction is best-effort,
based on the job links in the email, so company/location can be missing. `scripts/check_mailbox.py`
shows how many job links were found per sender so you can see whether a layout stopped working.
"""

from __future__ import annotations

import contextlib
import hashlib
import imaplib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

from backend.app.core.config import Settings
from backend.app.core.urls import safe_http_url

logger = logging.getLogger(__name__)

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
_GENERIC_TITLES = {
    "apply",
    "apply now",
    "easy apply",
    "view",
    "view job",
    "view jobs",
    "view details",
    "see job",
    "see jobs",
    "see all jobs",
    "see more jobs",
    "details",
    "here",
    "click here",
    "know more",
    "view all",
    "view similar jobs",
}


class MailboxError(Exception):
    """A readable problem with the mailbox (shown to the user, never contains the password)."""


@dataclass
class AlertJob:
    portal: str  # "linkedin" | "naukri" | "foundit"
    external_id: str
    title: str
    url: str
    company: str | None = None
    location: str | None = None
    snippet: str = ""
    received_at: datetime | None = None


@dataclass
class ScanResult:
    emails_scanned: int = 0
    jobs: list[AlertJob] = field(default_factory=list)
    per_sender: dict[str, list[int]] = field(default_factory=dict)  # domain -> [emails, job_links]


# ------------------------------------------------------------------ portals
@dataclass(frozen=True)
class Portal:
    name: str
    label: str
    host_suffix: str

    def owns(self, host: str) -> bool:
        host = host.lower()
        return host == self.host_suffix or host.endswith("." + self.host_suffix)


def _tail_id(path: str, min_digits: int) -> str | None:
    m = re.search(rf"(\d{{{min_digits},}})/?$", path)
    return m.group(1) if m else None


def _hash_id(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


PORTALS = [
    Portal("linkedin", "LinkedIn", "linkedin.com"),
    Portal("naukri", "Naukri", "naukri.com"),
    Portal("foundit", "Foundit", "foundit.in"),
]


def classify_link(url: str) -> tuple[Portal, str, str] | None:
    """Return (portal, external_id, canonical_url) if the URL is a job posting on a known portal."""
    clean = safe_http_url(url)
    if clean is None:
        return None
    parts = urlsplit(clean)
    host, path = (parts.hostname or "").lower(), parts.path
    for portal in PORTALS:
        if not portal.owns(host):
            continue
        if portal.name == "linkedin":
            m = re.match(r"^/(?:comm/)?jobs/view/(?:[^/?#]*?-)?(\d{6,})", path)
            if m:
                return portal, m.group(1), f"https://www.linkedin.com/jobs/view/{m.group(1)}"
        elif portal.name == "naukri":
            if path.startswith("/job-listings-"):
                ext = _tail_id(path, 6) or _hash_id(path)
                return portal, ext, f"https://{host}{path}"
        elif portal.name == "foundit" and path.startswith("/job/"):
            ext = _tail_id(path, 5) or _hash_id(path)
            return portal, ext, f"https://{host}{path}"
    return None


# ------------------------------------------------------------------ HTML parsing
class _Tokens(HTMLParser):
    """Flattens an HTML email into an ordered list of text, link and block-break tokens."""

    BLOCK = {"br", "tr", "td", "div", "p", "li", "table", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[tuple] = []
        self._skip = 0
        self._href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "a":
            self._href = dict(attrs).get("href") or ""
            self._link_text = []
        elif tag in self.BLOCK:
            self.tokens.append(("br",))

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._href is not None:
            self.tokens.append(("link", self._href, _clean(" ".join(self._link_text))))
            self._href = None
        elif tag in self.BLOCK:
            self.tokens.append(("br",))

    def handle_data(self, data):
        if self._skip:
            return
        if self._href is not None:
            self._link_text.append(data)
        else:
            text = _clean(data)
            if text:
                self.tokens.append(("text", text))


def _clean(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def _is_generic(title: str) -> bool:
    return len(title) < 3 or title.lower().strip(" .!>›»") in _GENERIC_TITLES


def _split_company_location(chunks: list[str]) -> tuple[str | None, str | None]:
    company = location = None
    if chunks:
        first = chunks[0]
        if len(first) <= 90 and not _is_generic(first):
            for sep in (" · ", " • ", " | "):
                if sep in first:
                    company, location = (x.strip() or None for x in first.split(sep, 1))
                    break
            else:
                company = first
    if location is None and len(chunks) > 1 and len(chunks[1]) <= 90:
        location = chunks[1]
    return company, location


def extract_jobs_from_html(html: str, received_at: datetime | None = None) -> list[AlertJob]:
    parser = _Tokens()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed markup should never break a whole scan
        logger.warning("Could not fully parse one alert email")
    tokens = parser.tokens
    found: dict[tuple[str, str], AlertJob] = {}
    for i, tok in enumerate(tokens):
        if tok[0] != "link":
            continue
        hit = classify_link(tok[1])
        if hit is None:
            continue
        portal, ext_id, canonical = hit
        title = tok[2]
        before: list[str] = []  # text just before an "Apply now" style button: title, company, location
        if _is_generic(title):
            title = ""
            for prev in reversed(tokens[:i]):
                if prev[0] == "link":
                    break  # that text belongs to an earlier job
                if prev[0] == "text" and not _is_generic(prev[1]):
                    before.append(prev[1])
                    if len(before) >= 3:
                        break
            before.reverse()
            if before and 3 <= len(before[0]) <= 200:
                title = before[0]
        following: list[str] = []
        if not before:  # text after a real title link describes that job; after a button it does not
            for nxt in tokens[i + 1 :]:
                if nxt[0] == "link":
                    if classify_link(nxt[1]) is not None:
                        break  # the next job starts here
                    continue
                if nxt[0] == "text":
                    following.append(nxt[1])
                    if len(following) >= 4:
                        break
        else:
            following = before[1:]
        key = (portal.name, ext_id)
        existing = found.get(key)
        if existing is not None:
            if not existing.title and title:
                existing.title = title
            continue
        if not title:
            continue
        company, location = _split_company_location(following)
        found[key] = AlertJob(
            portal=portal.name,
            external_id=ext_id,
            title=title[:300],
            url=canonical,
            company=company[:200] if company else None,
            location=location[:300] if location else None,
            snippet=" | ".join(following)[:300],
            received_at=received_at,
        )
    return [j for j in found.values() if j.title]


_URL_RE = re.compile(r"https?://[^\s<>\"')]+")


def extract_jobs_from_text(text: str, received_at: datetime | None = None) -> list[AlertJob]:
    """Fallback for plain-text-only emails: the line before a job link is taken as the title."""
    found: dict[tuple[str, str], AlertJob] = {}
    previous = ""
    for line in text.splitlines():
        line = line.strip()
        for url in _URL_RE.findall(line):
            hit = classify_link(url)
            if hit is None:
                continue
            portal, ext_id, canonical = hit
            title = _clean(_URL_RE.sub("", line)) or previous
            if 3 <= len(title) <= 200 and not _is_generic(title):
                found.setdefault(
                    (portal.name, ext_id),
                    AlertJob(portal.name, ext_id, title, canonical, received_at=received_at),
                )
        if line and not _URL_RE.search(line):
            previous = line
    return list(found.values())


# ------------------------------------------------------------------ IMAP
def _imap_date(d: date) -> str:
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"  # not strftime: it depends on the locale


def _sender_domain(msg: EmailMessage) -> str:
    addr = parseaddr(str(msg.get("From", "")))[1].lower()
    return addr.rsplit("@", 1)[-1] if "@" in addr else ""


def _matching_domain(sender_domain: str, allowed: list[str]) -> str | None:
    for d in allowed:
        if sender_domain == d or sender_domain.endswith("." + d):
            return d
    return None


ImapFactory = Callable[..., imaplib.IMAP4]


class MailboxReader:
    def __init__(self, settings: Settings, imap_factory: ImapFactory | None = None):
        self.settings = settings
        self._factory = imap_factory or imaplib.IMAP4_SSL

    @property
    def configured(self) -> bool:
        return self.settings.mail_configured

    def _domains(self) -> list[str]:
        return [d for d in self.settings.mail_sender_domains if _DOMAIN_RE.match(d)]

    def scan(self, *, today: date | None = None) -> ScanResult:
        s = self.settings
        if not s.mail_configured:
            raise MailboxError("Mailbox is not configured. Set MAIL_ADDRESS and MAIL_APP_PASSWORD in .env.")
        domains = self._domains()
        if not domains:
            raise MailboxError("MAIL_ALERT_SENDERS has no valid domains.")
        since = _imap_date((today or date.today()) - timedelta(days=s.mail_lookback_days))
        result = ScanResult(per_sender={d: [0, 0] for d in domains})
        try:
            imap = self._factory(s.mail_imap_host, s.mail_imap_port, timeout=30)
        except (TimeoutError, OSError) as exc:
            raise MailboxError(f"Could not connect to {s.mail_imap_host}: {type(exc).__name__}") from exc
        try:
            try:
                imap.login(s.mail_address, s.mail_app_password)
            except imaplib.IMAP4.error as exc:
                raise MailboxError(
                    "The mailbox rejected the login. Use a Gmail app password (needs 2-Step Verification) "
                    "in MAIL_APP_PASSWORD, and check MAIL_ADDRESS."
                ) from exc
            typ, _ = imap.select(s.mail_folder, readonly=True)  # read-only: never changes the mailbox
            if typ != "OK":
                raise MailboxError(f"Could not open the mail folder '{s.mail_folder}'.")

            ids: dict[bytes, str] = {}  # message number -> allowed domain it was found under
            for domain in domains:
                typ, data = imap.search(None, f'(SINCE {since} FROM "{domain}")')
                if typ != "OK" or not data or not data[0]:
                    continue
                for num in data[0].split():
                    ids.setdefault(num, domain)
            newest = sorted(ids, key=int, reverse=True)[: s.mail_max_messages]

            seen: set[tuple[str, str]] = set()
            for num in newest:
                typ, data = imap.fetch(num, "(BODY.PEEK[])")
                if typ != "OK" or not data or not isinstance(data[0], tuple):
                    continue
                msg = message_from_bytes(data[0][1], policy=policy.default)
                domain = _matching_domain(_sender_domain(msg), domains)
                if domain is None:  # substring match from the server, but not really that sender
                    continue
                result.emails_scanned += 1
                result.per_sender[domain][0] += 1
                try:
                    received = (
                        parsedate_to_datetime(str(msg["Date"])).astimezone(UTC) if msg["Date"] else None
                    )
                except (TypeError, ValueError):
                    received = None
                jobs = _jobs_from_message(msg, received)
                for job in jobs:
                    key = (job.portal, job.external_id)
                    if key in seen:
                        continue
                    seen.add(key)
                    result.jobs.append(job)
                    result.per_sender[domain][1] += 1
        except (TimeoutError, imaplib.IMAP4.error, OSError) as exc:
            raise MailboxError(f"Mailbox error while reading: {type(exc).__name__}") from exc
        finally:
            with contextlib.suppress(Exception):  # closing a broken connection may itself fail
                imap.logout()
        logger.info("Mailbox scan: %d alert emails, %d job links", result.emails_scanned, len(result.jobs))
        return result


def _jobs_from_message(msg: EmailMessage, received: datetime | None) -> list[AlertJob]:
    html_part = msg.get_body(preferencelist=("html",))
    if html_part is not None:
        try:
            return extract_jobs_from_html(html_part.get_content(), received)
        except (LookupError, ValueError):
            return []
    text_part = msg.get_body(preferencelist=("plain",))
    if text_part is not None:
        try:
            return extract_jobs_from_text(text_part.get_content(), received)
        except (LookupError, ValueError):
            return []
    return []
