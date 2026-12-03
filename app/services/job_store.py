"""
Job store — the one way a captured posting enters the catalogue.

Every capture path calls `store_postings()`: the full crawl, the hourly
job-room lane, LinkedIn's catalogue copy, a job the user adds by hand. How
often a source is read is a scheduling choice; how a posting is admitted,
stored and refined is not, and two implementations of it drift.

Measured 2026-12-02 before this module existed: the job-room fast lane kept its
own insert loop with none of the storage filters, no refinement and no detail
capture, and LinkedIn kept a third. 10,900 of 20,952 live jobs had never been
refined, because refinement ran only after a detail fetch and the paths that
arrive with text skipped it.

What a stored job must have before anything matches it:
  * a title and URL that pass `refusal_reason()` (the storage gate),
  * its own posting body — `posting_text.text_defect()`. Without one it is queued
    for detail capture and held back from matching and display until it has it.
Everything else (city, workload, contract, work mode, salary) is good to have:
refined when the text states it, never required.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from app.models.database import JobOpportunity
from app.services.posting_text import NO_ROLE, is_held, lacks_body, text_defect

logger = logging.getLogger(__name__)


def has_full_description(text: Optional[str], title: Optional[str] = None) -> bool:
    """True when `text` is a posting body, not a teaser, fragment or error page."""
    return not is_held(text_defect(text, title))


def is_better_text(new: Optional[str], old: Optional[str], title: Optional[str] = None) -> bool:
    """Whether `new` should replace the stored text: a body replaces a non-body
    whatever their lengths (a garbled copy is longer than the clean one), and text
    about the role beats text without any; between two of a kind the longer wins."""
    if not new:
        return False
    def rank(text):
        defect = text_defect(text, title)
        return 2 if defect is None else 1 if defect == NO_ROLE else 0
    new_rank, old_rank = rank(new), rank(old)
    if new_rank != old_rank:
        return new_rank > old_rank
    return len(new) > len(old or "")


@dataclass
class StoreReport:
    new_ids: List[int] = field(default_factory=list)
    updated: int = 0
    revived: int = 0
    refined: int = 0
    refused: Dict[str, int] = field(default_factory=dict)
    needs_capture: List[int] = field(default_factory=list)

    @property
    def new(self) -> int:
        return len(self.new_ids)

    def as_dict(self) -> Dict[str, Any]:
        return {"new": self.new, "updated": self.updated, "revived": self.revived,
                "refined": self.refined, "refused": dict(self.refused),
                "awaiting_capture": len(self.needs_capture)}


def refine_stored(job: JobOpportunity, country: Optional[str] = None) -> bool:
    """Derive what the posting text states or implies — fill-only, with provenance.

    The one refinement step, run whenever a job gains its full text: at storage
    when the source delivered it, after detail capture otherwise.
    """
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.services.job_refinement import apply_refinement, refine
    from app.services.job_structure import extract_salary

    text = job.description or ""
    if not has_full_description(text, job.title):
        return False
    meta = JobFinderAgent.__new__(JobFinderAgent)._detect_job_metadata(job.title or "", text)
    for f in ("job_type", "work_mode", "experience_level"):
        if getattr(job, f) is None and meta.get(f) is not None:
            setattr(job, f, meta[f])
    if not (job.salary_range or "").strip():
        salary = extract_salary(text)
        if salary:
            job.salary_range = salary[:100]
    refinement = refine(title=job.title or "", description=text, country=country,
                        salary_range=job.salary_range, existing_level=job.experience_level)
    apply_refinement(job, refinement)
    job.refined_at = datetime.utcnow()
    return True


def store_postings(db: Session, results: Iterable[Any], *, country: Optional[str],
                   default_source_id: Optional[int] = None,
                   now: Optional[datetime] = None,
                   admit_all: bool = False) -> StoreReport:
    """Admit, upsert and refine captured postings. Commits once per batch.

    `results` are SearchResult-like objects (url, title, company, description,
    snippet, posted_at, location, source, source_db_id). `now` is one timestamp
    for the whole run — the retirement sweep compares `last_seen_at` to it.
    `admit_all` skips the posting-shape gate for a job the user added by hand.
    """
    from agents.job_search_agent.job_finder_agent import (
        JobFinderAgent, clean_job_title, refusal_reason)
    from app.services.job_retirement import revive_reappeared_job
    from app.services.posting_capture import DATE_ESTIMATED, DATE_EXACT

    now = now or datetime.utcnow()
    report = StoreReport()
    finder = JobFinderAgent.__new__(JobFinderAgent)   # stateless helpers only

    unique: Dict[str, Any] = {}
    for r in results:
        if getattr(r, "url", None) and r.url not in unique:
            unique[r.url] = r
    # One query for every posting, never one per posting (§0.4).
    existing_by_url: Dict[str, JobOpportunity] = {}
    urls = list(unique)
    for i in range(0, len(urls), 500):
        for j in db.query(JobOpportunity).filter(
                JobOpportunity.application_url.in_(urls[i:i + 500])).all():
            existing_by_url[j.application_url] = j

    new_jobs: List[JobOpportunity] = []
    unread: List[JobOpportunity] = []
    for url, c in unique.items():
        title = clean_job_title(getattr(c, "title", "") or "")
        company = (getattr(c, "company", None) or "").strip()
        if not company and "@" in title:
            head, _, tail = title.partition("@")
            title, company = head.strip(), tail.strip()
        why = None if admit_all else refusal_reason(title, url, getattr(c, "source", None), country)
        if why:
            report.refused[why] = report.refused.get(why, 0) + 1
            continue

        desc = getattr(c, "description", None) or None
        detect_text = desc or getattr(c, "snippet", None) or ""
        loc = (getattr(c, "location", None) or "").strip() or \
            finder._detect_location(title, detect_text, country)
        posted = getattr(c, "posted_at", None)
        job = existing_by_url.get(url)
        gained_text = False

        if job is None:
            meta = finder._detect_job_metadata(title, detect_text)
            job = JobOpportunity(
                user_id=None,
                source_id=getattr(c, "source_db_id", None) or default_source_id,
                title=title[:500] or "Unknown", company=(company or "Unknown")[:255],
                location=(loc or "")[:255] or None,
                job_type=meta["job_type"], work_mode=meta["work_mode"],
                experience_level=meta["experience_level"],
                application_url=url,
                # A snippet is never a description (invariant 8).
                description=desc,
                posted_at=posted, date_confidence=DATE_EXACT if posted else DATE_ESTIMATED,
                is_live=True, is_verified=False, first_seen_at=now, last_seen_at=now,
            )
            existing_by_url[url] = job
            new_jobs.append(job)
            gained_text = bool(desc)
        else:
            curr = (job.location or "").strip().lower()
            if loc and curr in ("", (country or "").lower(), "unknown") and \
                    loc.strip().lower() not in ("", (country or "").lower(), "unknown"):
                job.location = loc[:255]
            if company and (job.company or "").strip().lower() in ("", "unknown"):
                job.company = company[:255]
            job.last_seen_at = now
            if revive_reappeared_job(job):
                report.revived += 1
            # Only ever upgrade the text — never a captured body to a teaser.
            if is_better_text(desc, job.description, title):
                job.description = desc
                gained_text = True
            if posted and (job.posted_at is None or job.date_confidence != DATE_EXACT):
                job.posted_at, job.date_confidence = posted, DATE_EXACT
            elif not job.date_confidence:
                job.date_confidence = DATE_EXACT if job.posted_at else DATE_ESTIMATED
            report.updated += 1

        if has_full_description(job.description, job.title):
            if gained_text or job.refined_at is None:
                if refine_stored(job, country):
                    report.refined += 1
        elif job.is_live and job.enriched_at is None:
            unread.append(job)

    # Written in one go: a flush per row held the write lock through the refinement
    # of every following row, and the other process gave up after 30 seconds.
    db.add_all(new_jobs)
    db.flush()
    report.new_ids += [j.id for j in new_jobs]
    report.needs_capture += [j.id for j in unread]
    db.commit()
    logger.info(f"[job_store] {report.as_dict()}")
    return report


def incomplete_job_ids(db: Session, limit: int = 2000) -> List[int]:
    """Live jobs whose text is not a posting body, or shows nothing about the
    role, and whose capture was never attempted — whichever path stored them, so
    every path converges on a complete job. Held jobs first."""
    from sqlalchemy import case, or_
    rows = (db.query(JobOpportunity.id)
            .filter(JobOpportunity.is_live == True,
                    JobOpportunity.enriched_at.is_(None),
                    or_(lacks_body(), JobOpportunity.text_defect == NO_ROLE))
            .order_by(case((lacks_body(), 0), else_=1), JobOpportunity.id.desc()).limit(limit).all())
    return [r[0] for r in rows]
