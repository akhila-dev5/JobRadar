"""Add a job you found yourself (Naukri, LinkedIn, Foundit, a friend's message...).

You paste the link, title, company and, ideally, the description. The job is stored, scored
against your resume like any other job, and can be saved and tracked.

Because you chose to add it, the keyword rule does not filter it out: it is always kept.
Matched keywords are still computed and shown when there are any.
"""

from __future__ import annotations

import hashlib
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from backend.app.collectors import NormalizedJob
from backend.app.core.config import Settings
from backend.app.database.base import utcnow
from backend.app.matching.embeddings import Embedder
from backend.app.matching.keyword_matcher import KeywordMatcher, KeywordRule
from backend.app.models import Job
from backend.app.repositories.config_repos import KeywordRepository, PreferenceRepository
from backend.app.repositories.job_repos import JobRepository, ResumeRepository
from backend.app.schemas.api import ManualJobIn
from backend.app.services.matching_service import MatchingService


def _external_id(url: str) -> str:
    """Same link (ignoring tracking parameters) = same job, so pasting twice never duplicates."""
    parts = urlsplit(url)
    stable = f"{(parts.hostname or '').lower()}{parts.path.rstrip('/')}"
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()[:32]


def add_manual_job(
    db: Session, settings: Settings, embedder_factory, payload: ManualJobIn
) -> tuple[Job, bool]:
    """Returns (job, created). Re-adding the same link updates the text and re-scores it."""
    rules = [KeywordRule(k.keyword, tuple(k.aliases or ())) for k in KeywordRepository(db).enabled()]
    matcher = KeywordMatcher(rules)
    nj = NormalizedJob(
        source="manual",
        external_id=_external_id(payload.url),
        company_name=payload.company,
        title=payload.title,
        description=payload.description,
        application_url=payload.url,
        location=payload.location,
    )
    jobs = JobRepository(db)
    job, created, _changed = jobs.upsert(nj, None, utcnow(), origin="manual")
    result = matcher.match(nj.title, nj.description)
    embedder: Embedder = embedder_factory()
    matching = MatchingService(db, embedder, settings)
    prefs = PreferenceRepository(db).get()
    matching.score_and_store([(job, result)], matching.build_context(ResumeRepository(db).active(), prefs))
    return job, created
