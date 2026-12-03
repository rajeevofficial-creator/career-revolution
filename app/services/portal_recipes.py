"""
Portal recipes — what we learned about each source, and what capture does with it.

`portal_reader` finds out how a site works; this module stores the answer per
source and decides, by evidence, which sources need (re)learning and how each one
is captured:

| Recipe status        | What capture does                                              |
|---|---|
| none                 | the built-in readers (portal API, platform, sitemap, scraper)  |
| working              | replay the recipe; the built-in readers only if it returns nothing |
| refuses_automation   | the site is left alone; an employer's ads come from the public portal |
| no_text_published    | built-in readers, plus the employer's ads from the public portal |
| moved_elsewhere, unreachable, no_listing_found | same; the evidence says what to change |

A source needs learning when it has no live job with its own text seen in the last
`PRODUCTIVE_DAYS`, or most of its jobs have none, or its recipe stopped working.
"""
from __future__ import annotations

import logging
import queue
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.models.database import JobOpportunity, JobSource, PortalRecipe, SessionLocal
from app.services import portal_reader as reader
from app.services.discovery_engine import SearchResult
from app.services.posting_text import has_body

logger = logging.getLogger(__name__)

PRODUCTIVE_DAYS = 4            # captures run twice a day; four silent days is a fact
RELEARN_AFTER = {              # days between attempts, by what the last one found
    reader.WORKING: 0, reader.REFUSED: 30, reader.MOVED: 30, reader.GONE: 7,
    reader.NO_LISTING: 14, "no_text_published": 30,
}
NO_TEXT = "no_text_published"
REPLAY_FAILURES_TO_RELEARN = 2
LEARN_PER_RUN = 12
LEARN_WORKERS = 4
MIN_JOBS_FOR_TEXT_SHARE = 5


# ── Reading ────────────────────────────────────────────────────────────────────

def load(source_id: Optional[int]) -> Optional[Dict[str, Any]]:
    if source_id is None:
        return None
    db = SessionLocal()
    try:
        r = db.get(PortalRecipe, source_id)
        return {"status": r.status, "spec": r.spec or {}} if r else None
    finally:
        db.close()


def _record_replay(source_id: int, found: int) -> None:
    db = SessionLocal()
    try:
        r = db.get(PortalRecipe, source_id)
        if r:
            if found:
                r.failures, r.last_ok_at, r.last_count = 0, datetime.utcnow(), found
            else:
                r.failures = (r.failures or 0) + 1
            db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"[portal] could not record the replay of source {source_id}: {e}")
    finally:
        db.close()


def replay_source(source_id: int, spec: dict, source_url: str, market: str,
                  company_hint: Optional[str]) -> List[SearchResult]:
    """Read a learned source: its list, then the text and market of new postings."""
    from app.services.career_sites import dedupe_results
    listed = reader.replay(spec)
    _record_replay(source_id, len(listed))
    return dedupe_results(reader.complete(listed, spec, market, source_url, source_id, company_hint))


def rendered_sources(db: Session) -> set:
    """Sources whose postings were proved to show their text only in a browser."""
    return {r.source_id for r in db.query(PortalRecipe).filter(PortalRecipe.status == reader.WORKING)
            if (r.spec or {}).get("detail") == "browser"}


def portal_source_id(market: str) -> Optional[int]:
    """The registry row of the market's public portal: its ads are credited there."""
    from app.services.ingestion_service import portal_api_for
    if market not in reader.EMPLOYER_LOOKUP:
        return None
    portal = reader.EMPLOYER_LOOKUP[market][0]
    db = SessionLocal()
    try:
        rows = db.query(JobSource.id, JobSource.url).filter(JobSource.is_active == True).order_by(JobSource.id).all()
        return next((i for i, u in rows if portal_api_for(u) == portal), None)
    finally:
        db.close()


def fallback_for(source_name: str, market: str) -> List[SearchResult]:
    sid = portal_source_id(market)
    ads = reader.consolidator_fallback(source_name, market) if sid else []
    for r in ads:
        r.source_db_id = sid
    if ads:
        logger.info(f"[portal] {source_name}: {len(ads)} ads from the public portal")
    return ads


# ── Learning ───────────────────────────────────────────────────────────────────

def _text_stats(db: Session) -> Dict[int, Dict[str, int]]:
    fresh = datetime.utcnow() - timedelta(days=PRODUCTIVE_DAYS)
    rows = db.query(
        JobOpportunity.source_id, func.count(),
        func.sum(case((has_body(), 1), else_=0)),
        func.sum(case(((has_body()) & (JobOpportunity.last_seen_at >= fresh), 1), else_=0)),
    ).filter(JobOpportunity.is_live == True).group_by(JobOpportunity.source_id).all()
    return {sid: {"live": n, "body": b or 0, "fresh": f or 0} for sid, n, b, f in rows}


def mostly_textless(s: Dict[str, int]) -> bool:
    return s["live"] >= MIN_JOBS_FOR_TEXT_SHARE and s["body"] < 0.5 * s["live"]


def sources_to_learn(db: Session, country: Optional[str] = None, now: Optional[datetime] = None) -> List[JobSource]:
    """Active sources the built-in readers do not serve, least recently tried first."""
    from app.services.ingestion_service import portal_api_for
    from app.services.source_qualification import DIAG_DUPLICATE
    now = now or datetime.utcnow()
    stats = _text_stats(db)
    recipes = {r.source_id: r for r in db.query(PortalRecipe).all()}
    q = db.query(JobSource).filter(JobSource.is_active == True)
    if country:
        q = q.filter(JobSource.country == country)
    due = []
    for s in q.all():
        if portal_api_for(s.url) or s.diagnosis == DIAG_DUPLICATE or "linkedin.com" in (s.url or ""):
            continue                               # read through their own API / signed-in capture
        st = stats.get(s.id, {"live": 0, "body": 0, "fresh": 0})
        r = recipes.get(s.id)
        if r is not None and r.status == reader.WORKING:
            if (r.failures or 0) < REPLAY_FAILURES_TO_RELEARN:
                continue
        elif st["fresh"] and not mostly_textless(st):
            continue
        elif r is not None and r.learned_at and now - r.learned_at < timedelta(days=RELEARN_AFTER.get(r.status, 7)):
            continue
        due.append((r.learned_at if r and r.learned_at else datetime.min, s.id, s))
    return [s for _, _, s in sorted(due, key=lambda t: t[:2])]


def learn_sources(sources: List[JobSource], progress=None) -> List[Dict[str, Any]]:
    """Learn each source in a browser and store the result. Blocking: call from a
    worker thread or a script, never on the server's event loop."""
    db = SessionLocal()
    try:
        stats = _text_stats(db)
    finally:
        db.close()
    todo: "queue.Queue" = queue.Queue()
    for s in sources:
        todo.put({"id": s.id, "name": s.name, "url": s.url, "employer": s.source_role == "employer",
                  "country": s.country})
    out: List[Dict[str, Any]] = []
    lock = threading.Lock()

    def work():
        try:
            with reader.browser() as b:
                while True:
                    try:
                        s = todo.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        got = reader.learn(b, s["name"], s["url"], s["employer"], s["country"])
                    except Exception as e:          # one broken site must not stop the rest
                        got = reader.Learned(reader.GONE, f"error while learning: {e}"[:300])
                    st = stats.get(s["id"])
                    if got.status == reader.NO_LISTING and st and mostly_textless(st):
                        got.status = NO_TEXT
                    with lock:
                        out.append({**s, "status": got.status, "evidence": got.evidence, "spec": got.spec})
                        if progress:
                            progress(len(out))
        except Exception as e:
            logger.warning(f"[portal] browser unavailable while learning: {e}")

    threads = [threading.Thread(target=work, daemon=True) for _ in range(min(LEARN_WORKERS, len(sources)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    save(out)
    return out


def save(learned: List[Dict[str, Any]]) -> None:
    db = SessionLocal()
    try:
        for x in learned:
            r = db.get(PortalRecipe, x["id"]) or PortalRecipe(source_id=x["id"])
            r.status, r.evidence, r.spec = x["status"], (x["evidence"] or "")[:1000], x["spec"] or None
            r.learned_at, r.failures = datetime.utcnow(), 0
            db.add(r)
        db.commit()
    finally:
        db.close()


def learn_due(db: Session, country: Optional[str] = None, limit: int = LEARN_PER_RUN) -> Dict[str, Any]:
    """One capture run's share of learning: the sources that need it, oldest first."""
    due = sources_to_learn(db, country)
    got = learn_sources(due[:limit]) if due else []
    by: Dict[str, int] = {}
    for x in got:
        by[x["status"]] = by.get(x["status"], 0) + 1
    if due:
        logger.info(f"[portal] learned {len(got)} of {len(due)} sources due: {by}")
    return {"due": len(due), "learned": len(got), "by_status": by}


def learn_due_now(country: Optional[str] = None, limit: int = LEARN_PER_RUN) -> Dict[str, Any]:
    """`learn_due` with its own session, for a worker thread. Never fails a capture."""
    db = SessionLocal()
    try:
        return learn_due(db, country, limit)
    except Exception as e:
        logger.warning(f"[portal] learning skipped: {e}")
        return {"error": str(e)[:200]}
    finally:
        db.close()
