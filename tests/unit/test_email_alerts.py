import imaplib
from datetime import date

import pytest

from backend.app.core.config import Settings
from backend.app.core.urls import md_escape, safe_http_url
from backend.app.services.email_alerts import (
    MailboxError,
    MailboxReader,
    classify_link,
    extract_jobs_from_html,
    extract_jobs_from_text,
)
from tests.helpers import (
    FOUNDIT_HTML,
    LINKEDIN_HTML,
    NAUKRI_HTML,
    PLAIN_TEXT,
    FakeImap,
    make_email,
)


def mail_settings(**kw) -> Settings:
    base = {"mail_address": "me@gmail.com", "mail_app_password": "app-secret-pass"}
    return Settings(_env_file=None, **{**base, **kw})


# ------------------------------------------------------------- url helpers
@pytest.mark.parametrize(
    "value", ["javascript:alert(1)", "ftp://x.com/a", "https://", "https://a b.com", "data:text/html,x", ""]
)
def test_safe_http_url_rejects_unsafe(value):
    assert safe_http_url(value) is None


def test_safe_http_url_accepts_http_and_https():
    assert (
        safe_http_url("https://www.naukri.com/job-listings-x-1") == "https://www.naukri.com/job-listings-x-1"
    )
    assert safe_http_url("http://example.com/a") == "http://example.com/a"


def test_md_escape_neutralises_links_and_formatting():
    out = md_escape("[click](http://evil) **bold** `code` <b>")
    assert "[" not in out.replace("\\[", "") and "](" not in out
    assert md_escape(None) == ""


# ------------------------------------------------------------- link classification
def test_classify_linkedin_strips_tracking_and_slug():
    p, ext, url = classify_link("https://www.linkedin.com/comm/jobs/view/3912345678?trackingId=abc")
    assert (p.name, ext, url) == ("linkedin", "3912345678", "https://www.linkedin.com/jobs/view/3912345678")
    _, ext2, _ = classify_link("https://in.linkedin.com/jobs/view/senior-data-analyst-at-globex-3999999999")
    assert ext2 == "3999999999"


def test_classify_naukri_and_foundit():
    p, ext, url = classify_link("https://www.naukri.com/job-listings-java-dev-initech-251125001234?src=e")
    assert p.name == "naukri" and ext == "251125001234" and "?" not in url
    p, ext, _ = classify_link("https://www.foundit.in/job/react-developer-hooli-12345678")
    assert p.name == "foundit" and ext == "12345678"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.naukri.com/mnjuser/profile",
        "https://www.linkedin.com/help/unsubscribe",
        "https://evil.example.com/job-listings-x-123456",
        "https://naukri.com.evil.io/job-listings-x-123456",
        "javascript:alert(1)",
    ],
)
def test_classify_rejects_non_job_and_lookalike_links(url):
    assert classify_link(url) is None


# ------------------------------------------------------------- parsers
def test_linkedin_html_parsed_and_deduped():
    jobs = extract_jobs_from_html(LINKEDIN_HTML)
    assert [j.external_id for j in jobs] == ["3912345678", "3999999999"]
    first = jobs[0]
    assert first.title == "Python Backend Engineer"
    assert first.company == "Acme Corp" and first.location == "Bengaluru, India"
    assert first.url == "https://www.linkedin.com/jobs/view/3912345678"


def test_naukri_apply_button_uses_preceding_text_as_title():
    jobs = extract_jobs_from_html(NAUKRI_HTML)
    assert [j.title for j in jobs] == ["Java Developer", "Python Developer"]
    assert jobs[0].company == "Initech Pvt Ltd" and jobs[0].location == "Pune"
    assert jobs[1].company == "Umbrella" and jobs[1].location == "Chennai"


def test_foundit_html():
    (job,) = extract_jobs_from_html(FOUNDIT_HTML)
    assert job.title == "React Developer" and job.company == "Hooli" and job.location == "Bengaluru"


def test_plain_text_fallback():
    (job,) = extract_jobs_from_text(PLAIN_TEXT)
    assert job.portal == "naukri" and job.title == "Python Engineer at Pied Piper"


def test_garbage_html_does_not_crash():
    assert extract_jobs_from_html("<<<a href=<b>>") == []
    assert extract_jobs_from_html("") == []


# ------------------------------------------------------------- mailbox reader
def imap_with(*raw: bytes) -> FakeImap:
    f = FakeImap()
    f.messages = list(raw)
    return f


def test_scan_reads_read_only_and_never_writes():
    imap = imap_with(
        make_email("Naukri <jobalert@naukri.com>", html=NAUKRI_HTML),
        make_email("LinkedIn <jobs-noreply@linkedin.com>", html=LINKEDIN_HTML),
        make_email("Foundit <alerts@foundit.in>", html=FOUNDIT_HTML),
    )
    res = MailboxReader(mail_settings(), imap_factory=imap).scan(today=date(2026, 11, 28))
    assert res.emails_scanned == 3 and len(res.jobs) == 5
    assert res.per_sender == {"naukri.com": [1, 2], "linkedin.com": [1, 2], "foundit.in": [1, 1]}
    kinds = [c[0] for c in imap.calls]
    assert set(kinds) <= {"connect", "login", "select", "search", "fetch", "logout"}  # no store/copy/delete
    assert ("select", "INBOX", True) in imap.calls  # readonly
    assert all(c[2] == "(BODY.PEEK[])" for c in imap.calls if c[0] == "fetch")  # does not mark as read
    assert any("SINCE 21-Nov-2026" in c[1] for c in imap.calls if c[0] == "search")
    assert imap.calls[-1] == ("logout",)


def test_scan_ignores_spoofed_sender_that_only_contains_domain():
    spoof = make_email("Naukri <x@naukri.com.evil.io>", html=NAUKRI_HTML)
    imap = imap_with(spoof, make_email("Foundit <a@foundit.in>", html=FOUNDIT_HTML))
    res = MailboxReader(mail_settings(), imap_factory=imap).scan()
    assert res.emails_scanned == 1 and [j.portal for j in res.jobs] == ["foundit"]


def test_scan_dedupes_same_job_across_emails_and_plain_text_only():
    e1 = make_email("a@naukri.com", html=NAUKRI_HTML)
    e2 = make_email("a@naukri.com", text=PLAIN_TEXT)
    imap = imap_with(e1, e1, e2)
    res = MailboxReader(mail_settings(), imap_factory=imap).scan()
    assert res.emails_scanned == 3 and len(res.jobs) == 3  # 2 from html (once) + 1 text


def test_scan_respects_max_messages_newest_first():
    imap = imap_with(*[make_email("a@foundit.in", html=FOUNDIT_HTML) for _ in range(5)])
    res = MailboxReader(mail_settings(mail_max_messages=2), imap_factory=imap).scan()
    assert res.emails_scanned == 2
    assert [c[1] for c in imap.calls if c[0] == "fetch"] == [b"5", b"4"]


def test_login_failure_message_never_contains_password():
    imap = FakeImap()
    imap.login_fails = True
    with pytest.raises(MailboxError) as e:
        MailboxReader(mail_settings(), imap_factory=imap).scan()
    assert "app-secret-pass" not in str(e.value) and "app password" in str(e.value)
    assert imap.calls[-1] == ("logout",)


def test_connect_failure_and_unconfigured():
    imap = FakeImap()
    imap.connect_fails = True
    with pytest.raises(MailboxError, match="Could not connect"):
        MailboxReader(mail_settings(), imap_factory=imap).scan()
    with pytest.raises(MailboxError, match="not configured"):
        MailboxReader(Settings(_env_file=None), imap_factory=FakeImap()).scan()


def test_invalid_sender_domains_are_dropped():
    s = mail_settings(mail_alert_senders='naukri.com,bad domain" OR ALL,foundit.in')
    imap = FakeImap()
    MailboxReader(s, imap_factory=imap).scan()
    searches = [c[1] for c in imap.calls if c[0] == "search"]
    assert len(searches) == 2 and all("OR ALL" not in q for q in searches)


def test_server_error_during_read_becomes_mailbox_error():
    class Broken(FakeImap):
        def fetch(self, num, parts):
            raise imaplib.IMAP4.error("boom")

    imap = Broken()
    imap.messages = [make_email("a@foundit.in", html=FOUNDIT_HTML)]
    with pytest.raises(MailboxError, match="Mailbox error while reading"):
        MailboxReader(mail_settings(), imap_factory=imap).scan()
