import pytest

from tests.helpers import (
    FOUNDIT_HTML,
    LINKEDIN_HTML,
    NAUKRI_HTML,
    gh_job,
    make_email,
)
from tests.integration.test_search_pipeline import add_company, run_search

SECRET = "app-secret-pass"


@pytest.fixture
def mail_env(monkeypatch):
    """Request this BEFORE `client` so the settings see the mailbox variables."""
    monkeypatch.setenv("MAIL_ADDRESS", "jane@gmail.com")
    monkeypatch.setenv("MAIL_APP_PASSWORD", SECRET)


@pytest.fixture
def inbox(imap):
    imap.messages = [
        make_email("Naukri <jobalert@naukri.com>", html=NAUKRI_HTML),
        make_email("LinkedIn <jobs-noreply@linkedin.com>", html=LINKEDIN_HTML),
        make_email("Foundit <alerts@foundit.in>", html=FOUNDIT_HTML),
    ]
    return imap


def all_jobs(client):
    return client.get("/jobs", params={"include_below_threshold": "true", "limit": 100}).json()["items"]


# ------------------------------------------------------------- /alerts
def test_alerts_status_unconfigured(client):
    s = client.get("/alerts/status").json()
    assert s["configured"] is False and s["address_hint"] is None
    t = client.post("/alerts/test").json()
    assert t["ok"] is False and "Not configured" in t["message"]


def test_alerts_status_masks_address_and_never_returns_password(mail_env, client):
    r = client.get("/alerts/status")
    body = r.text
    assert r.json()["configured"] is True and r.json()["address_hint"] == "j***@gmail.com"
    assert SECRET not in body and "jane@gmail.com" not in body


def test_alerts_test_counts_and_stores_nothing(mail_env, client, inbox):
    out = client.post("/alerts/test").json()
    assert out["ok"] and out["emails_scanned"] == 3 and out["job_links"] == 5
    assert {r["sender"]: r["job_links"] for r in out["per_sender"]} == {
        "foundit.in": 1,
        "linkedin.com": 2,
        "naukri.com": 2,
    }
    assert all_jobs(client) == []


def test_alerts_test_login_failure_is_readable_and_secret_free(mail_env, client, imap):
    imap.login_fails = True
    r = client.post("/alerts/test")
    assert r.status_code == 200 and r.json()["ok"] is False
    assert "app password" in r.json()["message"] and SECRET not in r.text


# ------------------------------------------------------------- search + mailbox
def test_search_includes_email_jobs_with_keyword_or_rule(mail_env, client, inbox):
    for kw in ("Python", "React"):
        client.post("/keywords", json={"keyword": kw})
    s = run_search(client)
    assert s["status"] == "success" and s["qualified_jobs"] == 3
    jobs = all_jobs(client)
    assert sorted(j["title"] for j in jobs) == [
        "Python Backend Engineer",
        "Python Developer",
        "React Developer",
    ]
    assert {j["origin"] for j in jobs} == {"email"}
    assert {j["source"] for j in jobs} == {"naukri_email", "linkedin_email", "foundit_email"}
    py = next(j for j in jobs if j["title"] == "Python Backend Engineer")
    assert py["application_url"] == "https://www.linkedin.com/jobs/view/3912345678"
    assert py["company_name"] == "Acme Corp" and py["matched_keywords"] == ["Python"]


def test_rescan_creates_no_duplicates_and_notifies_once(mail_env, client, inbox, smtp):
    client.post("/keywords", json={"keyword": "Python"})
    client.put("/preferences", json={"email_enabled": True, "email_to": "me@example.com"})
    run_search(client)
    assert len(smtp.sent) == 1 and "Python Backend Engineer" in smtp.sent[0].get_content()
    s2 = run_search(client)
    assert s2["new_jobs"] == 0 and len(all_jobs(client)) == 2 and len(smtp.sent) == 1


def test_mailbox_failure_gives_partial_status_but_companies_still_searched(mail_env, client, imap, boards):
    boards.greenhouse["acme"] = [gh_job(1, "Python Engineer", "Python work")]
    add_company(client, "Acme", "greenhouse", "acme")
    client.post("/keywords", json={"keyword": "Python"})
    imap.login_fails = True
    s = run_search(client)
    assert s["status"] == "partial" and s["qualified_jobs"] == 1
    assert any("Job-alert mailbox" in e for e in s["errors"]) and SECRET not in str(s)


def test_selected_companies_search_skips_mailbox(mail_env, client, inbox, boards):
    boards.greenhouse["acme"] = [gh_job(1, "Python Engineer", "Python work")]
    cid = add_company(client, "Acme", "greenhouse", "acme")
    client.post("/keywords", json={"keyword": "Python"})
    run_search(client, [cid])
    assert not any(c[0] == "connect" for c in inbox.calls)


def test_no_mailbox_configured_means_no_imap_calls(client, imap, boards):
    boards.greenhouse["acme"] = [gh_job(1, "Python Engineer", "Python work")]
    add_company(client, "Acme", "greenhouse", "acme")
    client.post("/keywords", json={"keyword": "Python"})
    run_search(client)
    assert imap.calls == []


# ------------------------------------------------------------- /jobs/manual
PAYLOAD = {
    "url": "https://www.naukri.com/job-listings-python-dev-acme-bengaluru-1-to-3-years-251128000111?src=x",
    "title": "Python Developer",
    "company": "Acme",
    "location": "Bengaluru",
    "description": "We need Python and FastAPI skills.",
}


def test_manual_job_created_scored_and_kept_without_keyword_match(client):
    client.post("/keywords", json={"keyword": "Rust"})  # does not match: manual jobs are kept anyway
    r = client.post("/jobs/manual", json=PAYLOAD)
    assert r.status_code == 201, r.text
    job = r.json()
    assert job["origin"] == "manual" and job["source"] == "manual" and job["matched_keywords"] == []
    assert job["application_url"] == PAYLOAD["url"]
    assert [j["id"] for j in all_jobs(client)] == [job["id"]]


def test_manual_job_same_link_updates_instead_of_duplicating(client):
    first = client.post("/jobs/manual", json=PAYLOAD).json()
    again = client.post(
        "/jobs/manual",
        json={**PAYLOAD, "url": PAYLOAD["url"].replace("src=x", "utm=other"), "description": "Updated text"},
    )
    assert again.status_code == 200 and again.json()["id"] == first["id"]
    assert "Updated text" in again.json()["description"]
    assert len(all_jobs(client)) == 1


def test_manual_job_matches_keywords_and_can_be_saved(client):
    client.post("/keywords", json={"keyword": "Python"})
    job = client.post("/jobs/manual", json=PAYLOAD).json()
    assert job["matched_keywords"] == ["Python"]
    assert client.post(f"/jobs/{job['id']}/save").status_code in (200, 201, 204)


@pytest.mark.parametrize(
    "bad",
    [
        {"url": "javascript:alert(1)"},
        {"url": "not a url"},
        {"url": "ftp://example.com/x"},
        {"title": ""},
        {"company": ""},
        {"description": "x" * 60001},
    ],
)
def test_manual_job_validation(client, bad):
    assert client.post("/jobs/manual", json={**PAYLOAD, **bad}).status_code == 422


# ------------------------------------------------------------- migration
def test_migration_0003_up_and_down(tmp_path):
    import argparse

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    url = f"sqlite:///{tmp_path / 'm.db'}"
    cfg = Config("alembic.ini")
    cfg.cmd_opts = argparse.Namespace(x=[f"url={url}"])  # same as `alembic -x url=...`

    def job_columns() -> set[str]:
        engine = create_engine(url)
        try:
            return {c["name"] for c in inspect(engine).get_columns("jobs")}
        finally:
            engine.dispose()

    command.upgrade(cfg, "head")
    assert "origin" in job_columns()
    command.downgrade(cfg, "0002")
    assert "origin" not in job_columns()
    command.upgrade(cfg, "head")
    assert "origin" in job_columns()
