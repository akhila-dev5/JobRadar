"""Test doubles: a fake job-board network, a fake SMTP server, and sample files."""

from __future__ import annotations

import io
import json

import httpx

# ---------------------------------------------------------------- job payloads
# Shapes follow the vendors' public API documentation.


def gh_job(job_id: int, title: str, body: str, location: str = "Remote") -> dict:
    return {
        "id": job_id,
        "internal_job_id": job_id + 1000,
        "title": title,
        "updated_at": "2026-11-01T10:00:00-05:00",
        "location": {"name": location},
        "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{job_id}",
        # Greenhouse returns entity-encoded HTML in `content`
        "content": f"&lt;p&gt;{body}&lt;/p&gt;",
        "departments": [],
        "offices": [],
    }


def lever_job(job_id: str, title: str, body: str, location: str = "Hyderabad") -> dict:
    return {
        "id": job_id,
        "text": title,
        "hostedUrl": f"https://jobs.lever.co/globex/{job_id}",
        "applyUrl": f"https://jobs.lever.co/globex/{job_id}/apply",
        "createdAt": 1761990000000,
        "categories": {"location": location, "commitment": "Full-time", "allLocations": [location]},
        "workplaceType": "hybrid",
        "descriptionPlain": body,
        "lists": [{"text": "Requirements", "content": "<li>3+ years of experience</li>"}],
        "additionalPlain": "",
    }


def ashby_job(job_id: str, title: str, body: str, listed: bool = True) -> dict:
    return {
        "id": job_id,
        "title": title,
        "location": "Bengaluru",
        "isListed": listed,
        "isRemote": False,
        "workplaceType": "Hybrid",
        "employmentType": "FullTime",
        "descriptionPlain": body,
        "descriptionHtml": f"<p>{body}</p>",
        "publishedAt": "2026-10-20T08:00:00.000+00:00",
        "jobUrl": f"https://jobs.ashbyhq.com/initech/{job_id}",
        "applyUrl": f"https://jobs.ashbyhq.com/initech/{job_id}/application",
    }


class FakeBoards:
    """Maps board tokens to payloads; mimics the three vendors' URLs."""

    def __init__(self) -> None:
        self.greenhouse: dict[str, list[dict] | int] = {}
        # company name that Greenhouse reports for a board token (GET /v1/boards/{token})
        self.greenhouse_names: dict[str, str] = {}
        self.lever: dict[str, list[dict] | int] = {}
        self.ashby: dict[str, list[dict] | int] = {}
        self.calls: list[str] = []
        self.offline = False  # every request fails like a dropped connection
        self.force_status: int | None = None  # every request answers with this status (e.g. 403)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.calls.append(str(url))
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        if self.force_status is not None:
            return httpx.Response(self.force_status)
        parts = url.path.strip("/").split("/")
        if url.host == "boards-api.greenhouse.io":
            if parts[-1] != "jobs":  # board info: GET /v1/boards/{token}
                name = self.greenhouse_names.get(parts[-1])
                if name is None:
                    return httpx.Response(404, json={"error": "not found"})
                return httpx.Response(200, json={"name": name, "content": ""})
            return self._respond(
                self.greenhouse, parts[-2], lambda jobs: {"jobs": jobs, "meta": {"total": len(jobs)}}
            )
        if url.host in ("api.lever.co", "api.eu.lever.co"):
            skip = int(url.params.get("skip", 0))
            limit = int(url.params.get("limit", 100))
            return self._respond(self.lever, parts[-1], lambda jobs: jobs[skip : skip + limit])
        if url.host == "api.ashbyhq.com":
            return self._respond(self.ashby, parts[-1], lambda jobs: {"apiVersion": "1", "jobs": jobs})
        return httpx.Response(404)

    @staticmethod
    def _respond(store, token, wrap) -> httpx.Response:
        data = store.get(token)
        if data is None:
            return httpx.Response(404, json={"error": "not found"})
        if isinstance(data, int):
            return httpx.Response(data)
        if data == "bad-json":
            return httpx.Response(200, content=b"<html>not json</html>")
        return httpx.Response(200, json=wrap(data))


class FakeSMTP:
    """Callable used as smtp_factory. Records sent messages; can be set to fail."""

    def __init__(self) -> None:
        self.sent: list = []
        self.fail = False
        self.logged_in: tuple | None = None

    def __call__(self, host, port, timeout=None):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        self.logged_in = (user, password)

    def send_message(self, msg):
        if self.fail:
            import smtplib

            raise smtplib.SMTPException("simulated outage")
        self.sent.append(msg)


# ---------------------------------------------------------------- resume files
RESUME_TEXT = """Jane Doe
Senior Software Engineer
Summary
Backend engineer with 6+ years of experience building APIs.

Technical Skills
Python, FastAPI, PostgreSQL, Docker, AWS, Git, REST APIs, Pytest

Experience
Senior Software Engineer at Acme Corp
Jan 2019 - Present
- Built microservices in Python and FastAPI on AWS
Software Developer at Initech
Jun 2016 - Dec 2018
- Maintained SQL Server databases

Education
B.Tech in Computer Science, JNTU Hyderabad, 2016

Certifications
AWS Certified Solutions Architect
Microsoft Certified: Azure Fundamentals
"""


def make_docx(text: str = RESUME_TEXT) -> bytes:
    from docx import Document

    doc = Document()
    for line in text.splitlines():
        doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def make_pdf(text: str = RESUME_TEXT) -> bytes:
    import pymupdf as fitz

    doc = fitz.open()
    page = doc.new_page()
    y = 50
    for line in text.splitlines():
        page.insert_text((40, y), line, fontsize=10)
        y += 13
        if y > 800:
            page = doc.new_page()
            y = 50
    data = doc.tobytes()
    doc.close()
    return data


def make_blank_pdf() -> bytes:
    import pymupdf as fitz

    doc = fitz.open()
    doc.new_page()
    data = doc.tobytes()
    doc.close()
    return data


def json_bytes(obj) -> bytes:
    return json.dumps(obj).encode()


# ---------------------------------------------------------------- fake mailbox
# The alert-email layouts below are SYNTHETIC: they follow the link patterns the parser
# assumes, not real Naukri/LinkedIn/Foundit emails (which were not available when written).


def make_email(
    sender: str, html: str | None = None, text: str | None = None, date: str | None = None
) -> bytes:
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "me@example.com"
    msg["Subject"] = "Job alert"
    msg["Date"] = date or "Wed, 25 Nov 2026 08:00:00 +0000"
    msg.set_content(text or "Your job alert")
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


LINKEDIN_HTML = """
<html><body><table>
<tr><td><a href="https://www.linkedin.com/comm/jobs/view/3912345678?trackingId=abc&amp;refId=x">Python Backend Engineer</a></td></tr>
<tr><td>Acme Corp · Bengaluru, India</td></tr>
<tr><td><a href="https://www.linkedin.com/comm/jobs/view/3912345678?trackingId=zzz">View job</a></td></tr>
<tr><td><a href="https://www.linkedin.com/jobs/view/senior-data-analyst-at-globex-3999999999?x=1">Senior Data Analyst</a></td></tr>
<tr><td>Globex · Hyderabad</td></tr>
<tr><td><a href="https://www.linkedin.com/help/unsubscribe">Unsubscribe</a></td></tr>
</table></body></html>
"""

NAUKRI_HTML = """
<html><body>
<div>Java Developer</div>
<div>Initech Pvt Ltd</div>
<div>Pune</div>
<a href="https://www.naukri.com/job-listings-java-developer-initech-pune-2-to-5-years-251125001234?src=email">Apply now</a>
<div>Python Developer</div>
<div>Umbrella · Chennai</div>
<a href="https://www.naukri.com/job-listings-python-developer-umbrella-chennai-1-to-3-years-251125005678">Apply now</a>
<a href="https://www.naukri.com/mnjuser/profile">Update profile</a>
</body></html>
"""

FOUNDIT_HTML = """
<html><body>
<a href="https://www.foundit.in/job/react-developer-hooli-bengaluru-bangalore-12345678">React Developer</a>
<div>Hooli • Bengaluru</div>
</body></html>
"""

PLAIN_TEXT = """Your daily alert
Python Engineer at Pied Piper
https://www.naukri.com/job-listings-python-engineer-pied-piper-delhi-0-to-2-years-260101009999?src=x
Not a job: https://www.naukri.com/mnjuser/profile
"""


class FakeImap:
    """Callable used as imap_factory; also behaves like the IMAP connection it returns."""

    def __init__(self) -> None:
        self.messages: list[bytes] = []
        self.login_fails = False
        self.connect_fails = False
        self.calls: list[tuple] = []
        self._order: list[bytes] = []

    def __call__(self, host, port, timeout=None):
        self.calls.append(("connect", host, port))
        if self.connect_fails:
            raise TimeoutError("timed out")
        return self

    def login(self, user, password):
        import imaplib

        self.calls.append(("login", user))
        if self.login_fails:
            raise imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] bad password {password}")
        return "OK", [b"ok"]

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def search(self, charset, criteria):
        self.calls.append(("search", criteria))
        domain = criteria.split('FROM "')[1].split('"')[0]
        # like a real server: substring match against the header block
        nums = [
            str(i + 1).encode()
            for i, m in enumerate(self.messages)
            if domain.encode() in m.split(b"\n\n", 1)[0].lower()
        ]
        return "OK", [b" ".join(nums)]

    def fetch(self, num, parts):
        self.calls.append(("fetch", num, parts))
        return "OK", [(b"1 (BODY[] {n})", self.messages[int(num) - 1]), b")"]

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", [b"bye"]
