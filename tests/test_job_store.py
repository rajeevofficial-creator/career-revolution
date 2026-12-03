"""
One storage path, full text before matching, and a retention policy.

Production 2026-12-02: the job-room fast lane, LinkedIn and manual adds each
kept their own insert into job_opportunities — no storage gate, no refinement,
no detail capture — and 10,900 of 20,952 live jobs had never been refined.
4,200 job-room rows held 200-character search extracts and were scored as if
they were postings. 6,857 closed rows were kept forever, with no policy.
"""

import pathlib
import re
from datetime import datetime, timedelta

import pytest

from app.models.database import JobApplication, JobMatch, JobOpportunity, JobSource
from app.services import job_retention, job_store
from app.services.discovery_engine import SearchResult

ROOT = pathlib.Path(__file__).resolve().parents[1]
BODY = ("Wir suchen eine erfahrene Leitung Informatik (80-100%) in Zürich. Sie führen ein "
        "Team von zwölf Personen, verantworten Budget und Lieferantensteuerung und treiben die "
        "Modernisierung unserer Plattform voran. Unbefristete Anstellung, hybrides Arbeiten "
        "möglich. Sie bringen mindestens zehn Jahre Erfahrung in der Führung von IT-Teams mit.")


def _result(url, title="Leiter Informatik (m/w/d)", desc=BODY, source="jobs_ch_api", **kw):
    return SearchResult(title=title, url=url, snippet="", source=source,
                        description=desc, company=kw.pop("company", "Example AG"), **kw)


def test_only_job_store_creates_a_job():
    """A second insert path is how the fast lane skipped every storage rule."""
    offenders = []
    for path in list((ROOT / "app").rglob("*.py")) + list((ROOT / "agents").rglob("*.py")) \
            + list((ROOT / "scripts").rglob("*.py")):
        if "test" in path.name or path.name == "database.py":
            continue
        if re.search(r"\bJobOpportunity\(", path.read_text(encoding="utf-8", errors="ignore")):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == [str(pathlib.Path("app/services/job_store.py"))]


def test_a_posting_with_full_text_is_refined_at_storage(db, job_source):
    """Refinement ran only after a detail fetch, so text-bearing sources skipped it."""
    rep = job_store.store_postings(db, [_result("https://x.test/job/123456")],
                                   country="Switzerland", default_source_id=job_source.id)
    job = db.get(JobOpportunity, rep.new_ids[0])
    assert job.refined_at is not None and job.field_provenance
    assert rep.needs_capture == []


def test_a_teaser_is_queued_for_capture_not_refined(db, job_source):
    rep = job_store.store_postings(db, [_result("https://x.test/job/223456", desc="Kurzer Text " * 15)],
                                   country="Switzerland", default_source_id=job_source.id)
    job = db.get(JobOpportunity, rep.new_ids[0])
    assert job.refined_at is None
    assert rep.needs_capture == [job.id]


def test_storage_gate_applies_to_every_caller(db, job_source):
    rep = job_store.store_postings(db, [_result("https://x.test/login", title="Login", source="direct_x")],
                                   country="Switzerland", default_source_id=job_source.id)
    assert rep.new == 0 and rep.refused == {"junk": 1}


def test_a_captured_body_is_never_replaced_by_a_teaser(db, job_source):
    url = "https://x.test/job/323456"
    job_store.store_postings(db, [_result(url)], country="Switzerland", default_source_id=job_source.id)
    job_store.store_postings(db, [_result(url, desc="kurz " * 30)], country="Switzerland",
                             default_source_id=job_source.id)
    assert db.query(JobOpportunity).filter_by(application_url=url).one().description == BODY


def test_fast_lane_and_linkedin_use_the_store():
    main = (ROOT / "app/main.py").read_text(encoding="utf-8")
    lane = main[main.index("async def _job_room_fast_lane_once"):main.index("async def _job_room_fast_lane_sync_loop")]
    assert "store_postings(" in lane and "_capture_posting_details" in lane
    li = (ROOT / "app/services/linkedin_browser.py").read_text(encoding="utf-8")
    assert "store_postings(" in li


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["align_jobs_to_user", "score_jobs_for_user"])
async def test_a_job_without_full_text_is_not_matched(db, test_user, job_source, entry):
    """A 200-character extract was scored as a posting and could reach My Matches.
    Both entry points: Target Scoring kept its own query without the gate and
    re-created 662 such matches (2026-12-02)."""
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    short = JobOpportunity(source_id=job_source.id, title="Head of IT", company="A AG",
                           application_url="https://x.test/job/9001", description="Head of IT " * 10,
                           is_live=True)
    full = JobOpportunity(source_id=job_source.id, title="Head of IT", company="B AG",
                          application_url="https://x.test/job/9002", description=BODY, is_live=True)
    db.add_all([short, full]); db.commit()
    db.add(JobMatch(user_id=test_user.id, job_opportunity_id=short.id, alignment_score=90, is_eligible=True))
    db.commit()
    await getattr(JobFinderAgent(db), entry)(test_user.id)
    matched = {m.job_opportunity_id for m in db.query(JobMatch).filter_by(user_id=test_user.id)}
    assert full.id in matched and short.id not in matched


def test_search_hides_jobs_without_full_text(client, auth_headers, db, job_source):
    db.add_all([
        JobOpportunity(source_id=job_source.id, title="Projektleiter Bau", company="A AG",
                       application_url="https://x.test/job/7001", description="kurz", is_live=True),
        JobOpportunity(source_id=job_source.id, title="Projektleiter Hochbau", company="B AG",
                       application_url="https://x.test/job/7002", description=BODY, is_live=True),
    ]); db.commit()
    r = client.get("/jobs/search?filter_type=all&size=100", headers=auth_headers).json()
    urls = {j.get("application_url") or j.get("url") for j in r["jobs"]}
    assert "https://x.test/job/7002" in urls and "https://x.test/job/7001" not in urls
    assert r["awaiting_full_text"] >= 1


def test_job_room_capture_reads_the_full_text_from_the_api(monkeypatch):
    """job-room's page is an SPA shell; the per-ad API holds text and status."""
    from app.services import job_room, posting_capture
    ad = job_room.JobRoomAd(ad_id="x", status="PUBLISHED_PUBLIC", description=BODY,
                            company="Example AG", city="Zürich", posted_at=datetime(2026, 11, 30))
    monkeypatch.setattr(job_room, "fetch_ad", lambda url, session=None: ad)
    out = posting_capture.PostingCaptureService().capture(
        "https://www.job-room.ch/home/job-seeker/job-detail/9c237ad1-d281-495d-bb7d-34598a7837b4")
    assert out.description == BODY and out.accepting == "alive" and out.posted_at == datetime(2026, 11, 30)


def test_job_room_parse_keeps_the_longest_description():
    from app.services import job_room
    ad = job_room.parse_ad("x", {"status": "ARCHIVED", "jobContent": {"jobDescriptions": [
        {"description": "short " * 30}, {"description": BODY}]}})
    assert ad.description == BODY and ad.is_open is False


# ── Retention ────────────────────────────────────────────────────────────────

def _job(db, src, url, **kw):
    j = JobOpportunity(source_id=src.id, title="Analyst", company="A AG", application_url=url,
                       description=kw.pop("description", BODY), is_live=kw.pop("is_live", True), **kw)
    db.add(j); db.commit()
    return j


def test_age_never_closes_a_job(db, job_source):
    """Production 2026-12-02: a 60-day age-out closed 1,175 jobs, 638 of them
    listed by their source within the last three days — real openings."""
    now = datetime.utcnow()
    old = _job(db, job_source, "https://x.test/job/1", posted_at=now - timedelta(days=200))
    out = job_retention.enforce(db, now, purge=False)
    db.refresh(old)
    assert old.is_live is True and "aged_out" not in out


def test_market_corpus_keeps_recently_closed_real_jobs(db, job_source):
    """Market intelligence read only open jobs, so every closure shrank it."""
    now = datetime.utcnow()
    open_ = _job(db, job_source, "https://x.test/job/11")
    closed = _job(db, job_source, "https://x.test/job/12", is_live=False,
                  closed_reason="absent_from_source; HTTP 410", closed_at=now - timedelta(days=100))
    stale = _job(db, job_source, "https://x.test/job/13", is_live=False,
                 closed_reason="absent_from_source", closed_at=now - timedelta(days=400))
    junk = _job(db, job_source, "https://x.test/job/14", is_live=False,
                closed_reason="not_a_posting: editorial page", closed_at=now - timedelta(days=5))
    teaser = _job(db, job_source, "https://x.test/job/15", description="kurz")
    ids = {j.id for j in job_retention.market_corpus(db, now)}
    assert open_.id in ids and closed.id in ids
    assert stale.id not in ids and junk.id not in ids and teaser.id not in ids


def test_market_features_read_the_corpus_not_only_open_jobs():
    for rel in ("app/services/market_intelligence.py", "app/services/ontology.py"):
        assert "market_corpus(" in (ROOT / rel).read_text(encoding="utf-8"), rel
    main = (ROOT / "app/main.py").read_text(encoding="utf-8")
    audit = main[main.index("async def run_linkedin_audit"):]
    assert "market_corpus(" in audit[:20000]


def test_my_matches_lists_fresh_jobs_first(client, auth_headers, db, job_source, test_user):
    """Age ranks a job; it does not close it. A fresh 60 leads an old 95, and
    the old one is still listed."""
    now = datetime.utcnow()
    old = _job(db, job_source, "https://x.test/job/21", posted_at=now - timedelta(days=90))
    fresh = _job(db, job_source, "https://x.test/job/22", posted_at=now - timedelta(days=3))
    db.add_all([JobMatch(user_id=test_user.id, job_opportunity_id=old.id, alignment_score=95, is_eligible=True),
                JobMatch(user_id=test_user.id, job_opportunity_id=fresh.id, alignment_score=60, is_eligible=True)])
    db.commit()
    jobs = client.get("/jobs/search?filter_type=recommended&size=50", headers=auth_headers).json()["jobs"]
    urls = [j.get("application_url") or j.get("url") for j in jobs]
    assert urls.index("https://x.test/job/22") < urls.index("https://x.test/job/21")


def test_incomplete_jobs_retire_only_after_capture_was_tried(db, job_source):
    now = datetime.utcnow()
    tried = _job(db, job_source, "https://x.test/job/4", description="kurz",
                 enriched_at=now - timedelta(days=5))
    untried = _job(db, job_source, "https://x.test/job/5", description="kurz")
    assert job_retention.retire_incomplete(db, now) == 1
    db.refresh(tried); db.refresh(untried)
    assert tried.closed_reason == "no_description" and untried.is_live


def test_purge_deletes_only_when_applied_and_spares_applications(db, job_source, test_user):
    now = datetime.utcnow()
    gone = _job(db, job_source, "https://x.test/job/6", is_live=False, closed_at=now - timedelta(days=400))
    kept = _job(db, job_source, "https://x.test/job/7", is_live=False, closed_at=now - timedelta(days=400))
    recent = _job(db, job_source, "https://x.test/job/8", is_live=False, closed_at=now - timedelta(days=10))
    db.add(JobApplication(user_id=test_user.id, job_opportunity_id=kept.id, status="applied"))
    db.commit()
    ids = (gone.id, kept.id, recent.id)
    assert job_retention.purge_closed(db, now, apply=False) == 1
    assert db.query(JobOpportunity).count() >= 3          # a dry run deletes nothing
    job_retention.purge_closed(db, now, apply=True)
    left = {j.id for j in db.query(JobOpportunity).filter(JobOpportunity.id.in_(ids))}
    assert left == {kept.id, recent.id}


def test_purge_is_off_unless_enabled(db, job_source):
    now = datetime.utcnow()
    _job(db, job_source, "https://x.test/job/9", is_live=False, closed_at=now - timedelta(days=400))
    out = job_retention.enforce(db, now, purge=False)
    assert out["purge_candidates"] == 1 and out["purged"] == 0


def test_no_write_lock_is_held_while_jobs_are_scored_or_refined(db, test_user, job_source, monkeypatch):
    """A DELETE that matched nothing left SQLite's write lock held through the scoring
    of 22,000 jobs; the capture started meanwhile died with "database is locked"."""
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.services import job_store as js
    from app.services.discovery_engine import SearchResult
    agent = JobFinderAgent(db)
    writing = lambda: db.connection().connection.driver_connection.in_transaction
    seen = []
    body = "Your responsibilities: you lead the IT department. Your profile: several years of experience. " * 6
    real = js.refine_stored
    monkeypatch.setattr(js, "refine_stored", lambda *a, **k: seen.append(writing()) or real(*a, **k))
    js.store_postings(db, [SearchResult(title=f"IT Manager {i}", url=f"https://x.ch/job/{1000 + i}", snippet="", source="api_x",
                                        description=body) for i in range(3)], country="Switzerland",
                       default_source_id=job_source.id)
    assert len(seen) == 3 and not any(seen)
    js.store_postings(db, [SearchResult(title="IT Manager ohne Text", url="https://x.ch/job/2000", snippet="", source="api_x")],
                      country="Switzerland", default_source_id=job_source.id)      # held back: its match is withdrawn
    assert len(agent._matchable_jobs(test_user.id)) == 3 and not writing()
