"""
Source Qualification — make `maturity_level` mean something.

A source used to be marked "qualified" by a vetting step that asked whether the
page *looked* like a job board. It never asked whether the source had ever
produced a job. Measured on the live registry:

    active sources                231
    marked "qualified"            229
    have EVER yielded a job        76   (31% of active)

So roughly 155 sources sat there labelled healthy having produced nothing, ever.
A label that reports health it does not have is worse than no label, because it
stops anyone looking.

Two gates, implemented here:

    Gate 1  REACHABILITY  does the registered URL still answer?
    Gate 6  YIELD         has it produced jobs in the recent past?

Gate 6 is the only one that may set `qualified`. Everything else is diagnosis.

Why reachability matters more than it sounds
--------------------------------------------
A 24-source sample of the dead ones found **33% returning HTTP 404** — the
largest single cause, ahead of JavaScript rendering (12%). These are stale URLs,
not scraping problems: every site root returned 200, and Hays' root even exposed
job links, so the site works and only the registered path is dead. Fixing that is
URL repair, not a scraper. Diagnosing it correctly is what stops us writing a
Playwright adapter for a page that simply moved.

Safety
------
Nothing here disables a source. A validation failure increments
`validation_failures`; demotion needs `DEMOTE_AFTER_FAILURES` consecutive ones,
because one network blip is not evidence a source is dead — the same reasoning
as the retirement sweep's two-strike rule. Being reachable resets the counter.

Country-agnostic by construction: no gate reads a country, and the sweep takes an
optional country filter that comes from the registry rather than a literal.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import requests
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.database import JobOpportunity, JobSource

logger = logging.getLogger(__name__)

from app.services.http_identity import browser_headers

# ── Maturity levels ──────────────────────────────────────────────────────────
QUALIFIED = "qualified"        # gate 6 passed: produced jobs recently
UNPRODUCTIVE = "unproductive"  # reachable, but nothing for YIELD_WINDOW_DAYS
UNREACHABLE = "unreachable"    # gate 1 failed repeatedly
NEW = "new"                    # never had a fair chance yet
INVALID = "invalid"            # manually condemned; never auto-set here

# ── Diagnosis codes ──────────────────────────────────────────────────────────
# Stable machine codes, never message text, so the UI can group and count them.
DIAG_OK = "ok"
DIAG_NO_YIELD = "no_yield"
DIAG_HTTP_ERROR = "http_error"
DIAG_NOT_FOUND = "http_404"
DIAG_BLOCKED = "blocked"
DIAG_UNREACHABLE = "unreachable"
DIAG_NEVER_CRAWLED = "never_crawled"
DIAG_DUPLICATE = "duplicate"

# Hosts shared by many employers: the tenant, not the domain, is the site.
_SHARED_PLATFORM_DOMAINS = (
    "myworkdayjobs.com", "smartrecruiters.com", "successfactors.com", "successfactors.eu",
    "greenhouse.io", "lever.co", "recruitee.com", "personio.de", "personio.com",
    "teamtailor.com", "workable.com", "refline.ch", "umantis.com", "join.com", "oraclecloud.com",
)
_TWO_LEVEL_SUFFIXES = ("co.uk", "com.au", "co.jp", "com.sg", "co.in", "com.br")


def site_key(url: str) -> str:
    """The site a registry URL reads, for spotting two rows that read the same one.

    The registered domain (www.job-room.ch/x and job-room.ch/y are one site);
    on a host shared by many employers, the tenant — its subdomain or first path
    segment — because two Workday or SmartRecruiters rows are different employers.
    """
    from urllib.parse import urlparse
    u = urlparse(url if "://" in (url or "") else "https://" + (url or ""))
    host = (u.hostname or "").lower()
    labels = host.split(".")
    n = 3 if ".".join(labels[-2:]) in _TWO_LEVEL_SUFFIXES else 2
    domain = ".".join(labels[-n:])
    if domain in _SHARED_PLATFORM_DOMAINS:
        seg = next((x for x in u.path.split("/") if x), "")
        return f"{host}/{seg.lower()}"
    return domain


def duplicate_rows(sources: List[Any], productive_ids: set) -> Dict[int, Any]:
    """{id of a silent row: the row it duplicates} — a row is a duplicate when
    another active row reads the same site and is productive (or, when none of
    them is, has the lowest id). A productive row is never a duplicate: Michael
    Page's Basel and IT searches are one domain and both produce."""
    groups: Dict[str, List[Any]] = {}
    for src in sources:
        groups.setdefault(site_key(src.url), []).append(src)
    dupes: Dict[int, Any] = {}
    for rows in groups.values():
        if len(rows) < 2:
            continue
        rows = sorted(rows, key=lambda r: r.id)
        primary = next((r for r in rows if r.id in productive_ids), rows[0])
        for r in rows:
            if r.id != primary.id and r.id not in productive_ids:
                dupes[r.id] = primary
    return dupes

#: How far back "recently produced jobs" reaches. Five weekly cycles, so a
#: source that misses one or two runs is not condemned for it.
YIELD_WINDOW_DAYS = 35

#: Consecutive failed validations before a source is demoted.
DEMOTE_AFTER_FAILURES = 2

#: A source registered more recently than this has not had a fair chance to
#: prove itself, so it stays `new` rather than being called unproductive.
GRACE_PERIOD_DAYS = 14


# ── Gate 1: reachability ─────────────────────────────────────────────────────

def check_reachability(url: str, timeout: int = 20) -> Dict[str, Any]:
    """
    Does the registered URL still answer?

    Returns a diagnosis, never raises. A HEAD request would be cheaper but many
    job boards answer HEAD with 405 or a bare shell, so this issues a GET and
    discards the body.
    """
    if not url or not url.startswith(("http://", "https://")):
        return {"ok": False, "diagnosis": DIAG_HTTP_ERROR,
                "detail": f"Not an http(s) URL: {url!r}", "status": None}

    try:
        resp = requests.get(url, headers=browser_headers(),
                            timeout=timeout, allow_redirects=True)
    except requests.RequestException as e:
        return {"ok": False, "diagnosis": DIAG_UNREACHABLE,
                "detail": f"{type(e).__name__}", "status": None}

    code = resp.status_code
    final = str(resp.url)
    moved = final.rstrip("/") != url.rstrip("/")

    if code == 404:
        return {"ok": False, "diagnosis": DIAG_NOT_FOUND,
                "detail": "The registered URL no longer exists. The site itself "
                          "may be fine — this needs URL repair, not a scraper.",
                "status": code, "final_url": final}

    if code in (401, 403, 429):
        # Not a dead source: we are being refused. Distinguished from 404 because
        # the fix is different (headers, rate limit, or a browser fetch).
        return {"ok": False, "diagnosis": DIAG_BLOCKED,
                "detail": f"Refused with HTTP {code}", "status": code,
                "final_url": final}

    if code >= 400:
        return {"ok": False, "diagnosis": DIAG_HTTP_ERROR,
                "detail": f"HTTP {code}", "status": code, "final_url": final}

    detail = f"HTTP {code}"
    if moved:
        detail += f" (redirected to {final[:200]})"
    return {"ok": True, "diagnosis": DIAG_OK, "detail": detail,
            "status": code, "final_url": final}


# ── Gate 6: yield ────────────────────────────────────────────────────────────

def compute_yield(db: Session, source_id: int,
                  window_days: int = YIELD_WINDOW_DAYS) -> Dict[str, Any]:
    """
    Has this source produced jobs recently?

    Counts postings whose `last_seen_at` falls inside the window, so a source
    that produced 300 jobs a year ago and nothing since does not count as
    productive on the strength of its history.
    """
    cutoff = datetime.utcnow() - timedelta(days=window_days)

    # A job counts when it has its own posting text and was not closed as "never
    # a job". Menus and bot checks made 15 sources read as qualified (Indeed,
    # Robert Walters, StepStone, Spencer Stuart — measured 2026-12-03).
    from app.services.job_retention import NOT_A_JOB_REASONS
    from app.services.posting_text import has_body
    recent = (
        db.query(JobOpportunity)
        .filter(JobOpportunity.source_id == source_id,
                JobOpportunity.last_seen_at >= cutoff, has_body(),
                *[~func.coalesce(JobOpportunity.closed_reason, "").like(f"{r}%") for r in NOT_A_JOB_REASONS])
        .count()
    )
    ever = db.query(JobOpportunity).filter(
        JobOpportunity.source_id == source_id
    ).count()
    last_seen = (
        db.query(JobOpportunity.last_seen_at)
        .filter(JobOpportunity.source_id == source_id)
        .order_by(JobOpportunity.last_seen_at.desc())
        .first()
    )

    return {
        "recent": recent,
        "ever": ever,
        "last_productive_at": last_seen[0] if last_seen else None,
        "productive": recent > 0,
    }


# ── Combined verdict ─────────────────────────────────────────────────────────

def qualify_source(db: Session, source: JobSource,
                   check_http: bool = True) -> Dict[str, Any]:
    """
    Run both gates against one source and persist the verdict.

    Order matters: yield is checked FIRST. A source that is producing jobs is
    qualified whatever an HTTP probe says — a portal might refuse a bare GET from
    us while the ingestion tier reaches it through an API. Evidence of actual
    output outranks a synthetic probe.
    """
    now = datetime.utcnow()
    y = compute_yield(db, source.id)

    source.jobs_last_run = y["recent"]
    source.last_productive_at = y["last_productive_at"]
    source.last_validated_at = now

    # Gate 6 first — demonstrated output beats any probe.
    if y["productive"]:
        source.maturity_level = QUALIFIED
        source.diagnosis = DIAG_OK
        source.diagnosis_detail = (
            f"{y['recent']} job(s) in the last {YIELD_WINDOW_DAYS} days"
        )
        source.validation_failures = 0
        return {"source_id": source.id, "level": QUALIFIED,
                "diagnosis": DIAG_OK, "recent": y["recent"]}

    # Not producing. Now the HTTP probe tells us WHY.
    reach = {"ok": True, "diagnosis": DIAG_NO_YIELD, "detail": "", "status": None}
    if check_http:
        reach = check_reachability(source.url)
        source.last_http_status = reach.get("status")

    if reach["ok"]:
        # Reachable but silent. Genuinely unproductive, unless it is too new to
        # have had a fair chance.
        created = source.created_at or now
        if (now - created) < timedelta(days=GRACE_PERIOD_DAYS) and y["ever"] == 0:
            source.maturity_level = NEW
            source.diagnosis = DIAG_NEVER_CRAWLED
            source.diagnosis_detail = "Registered recently; not yet crawled."
            return {"source_id": source.id, "level": NEW,
                    "diagnosis": DIAG_NEVER_CRAWLED, "recent": 0}

        source.maturity_level = UNPRODUCTIVE
        source.diagnosis = DIAG_NO_YIELD
        source.diagnosis_detail = (
            f"Reachable ({reach['detail']}) but no jobs in "
            f"{YIELD_WINDOW_DAYS} days. Ever produced: {y['ever']}."
        )
        source.validation_failures = 0     # reachable is not a failure
        return {"source_id": source.id, "level": UNPRODUCTIVE,
                "diagnosis": DIAG_NO_YIELD, "recent": 0}

    # Gate 1 failed. Strike, and demote only after several.
    source.validation_failures = (source.validation_failures or 0) + 1
    source.diagnosis = reach["diagnosis"]
    source.diagnosis_detail = reach["detail"][:500]

    # A source that produced nothing is NOT qualified, whatever it was called
    # before. The two-strike rule governs how HARSH the demotion is
    # (unproductive vs unreachable), never whether the stale label survives —
    # leaving `qualified` in place on the first strike kept 78 dead sources
    # labelled healthy, which is the exact defect this module exists to remove.
    if source.validation_failures >= DEMOTE_AFTER_FAILURES:
        source.maturity_level = UNREACHABLE
    else:
        source.maturity_level = UNPRODUCTIVE

    return {"source_id": source.id, "level": source.maturity_level,
            "diagnosis": reach["diagnosis"], "recent": 0,
            "failures": source.validation_failures}


# ── Sweep ────────────────────────────────────────────────────────────────────

async def qualify_all(db: Session, country: Optional[str] = None,
                      check_http: bool = True, max_concurrent: int = 8,
                      task=None) -> Dict[str, Any]:
    """
    Validate every active source, optionally scoped to one country.

    `country` is matched against the registry, never against a hardcoded list —
    the same sweep works for Switzerland, the UAE, or anywhere else with sources
    registered (§0.1).

    HTTP probes run concurrently with a bounded semaphore; the database work
    stays on this thread, because a Session is not safe to share across threads.
    """
    q = db.query(JobSource).filter(JobSource.is_active == True,
                                   JobSource.maturity_level != INVALID)
    if country:
        q = q.filter(JobSource.country == country)
    sources = q.all()

    if not sources:
        return {"checked": 0, "country": country, "skipped_reason": "no_active_sources"}

    if task:
        task.set_total(len(sources))
        task.progress(0, f"Validating {len(sources)} sources…")

    # Yield first for everything — pure database work, no network.
    still_unknown: List[JobSource] = []
    results: List[Dict[str, Any]] = []
    productive_ids = set()
    for s in sources:
        y = compute_yield(db, s.id)
        if y["productive"]:
            productive_ids.add(s.id)
            results.append(qualify_source(db, s, check_http=False))
        else:
            still_unknown.append(s)

    # A second registry row for a site another row already reads produces
    # nothing of its own: every posting's URL is credited to the first row.
    # Measured 2026-12-02: 38 of 131 silent Swiss sources were such rows
    # (job-room x4, the Federal Administration x6, Geneva x4, LHH x3 …) and were
    # reported as dead sources. Labelled, never deactivated — that is the admin's.
    dupes = duplicate_rows(sources, productive_ids)
    silent = []
    for s in still_unknown:
        primary = dupes.get(s.id)
        if primary is None:
            silent.append(s)
            continue
        y = compute_yield(db, s.id)
        s.jobs_last_run = y["recent"]
        s.last_productive_at = y["last_productive_at"]
        s.last_validated_at = datetime.utcnow()
        s.maturity_level = UNPRODUCTIVE
        s.diagnosis = DIAG_DUPLICATE
        s.diagnosis_detail = (f"Same site as #{primary.id} ({primary.name}); its postings are "
                              f"credited there. Deactivate this row if it adds no distinct listing.")[:500]
        s.validation_failures = 0
        results.append({"source_id": s.id, "level": UNPRODUCTIVE, "diagnosis": DIAG_DUPLICATE, "recent": 0})
    still_unknown = silent
    db.commit()

    # Only the silent ones need a probe, which keeps a monthly sweep cheap once
    # most sources are healthy.
    probes: Dict[int, Dict[str, Any]] = {}
    if check_http and still_unknown:
        sem = asyncio.Semaphore(max_concurrent)
        loop = asyncio.get_event_loop()
        done = 0

        async def probe(src: JobSource):
            nonlocal done
            async with sem:
                try:
                    out = await loop.run_in_executor(
                        None, check_reachability, src.url
                    )
                except Exception as e:
                    out = {"ok": False, "diagnosis": DIAG_UNREACHABLE,
                           "detail": f"{type(e).__name__}", "status": None}
                done += 1
                if task and done % 10 == 0:
                    task.progress(len(results) + done,
                                  f"Probed {done}/{len(still_unknown)} silent sources")
                return src.id, out

        for sid, out in await asyncio.gather(*[probe(s) for s in still_unknown]):
            probes[sid] = out

    for s in still_unknown:
        out = probes.get(s.id)
        if out is not None:
            s.last_http_status = out.get("status")
            # Reuse the same decision path, with the probe already done.
            _apply_probe(db, s, out)
            results.append({"source_id": s.id, "level": s.maturity_level,
                            "diagnosis": s.diagnosis, "recent": 0})
        else:
            results.append(qualify_source(db, s, check_http=False))
    db.commit()

    summary: Dict[str, int] = {}
    for r in results:
        summary[r["level"]] = summary.get(r["level"], 0) + 1
    diagnoses: Dict[str, int] = {}
    for r in results:
        diagnoses[r["diagnosis"]] = diagnoses.get(r["diagnosis"], 0) + 1

    out = {
        "checked": len(results),
        "country": country,
        "by_level": summary,
        "by_diagnosis": diagnoses,
        "probed": len(probes),
    }
    logger.info(f"Source qualification — {out}")
    return out


def _apply_probe(db: Session, source: JobSource, reach: Dict[str, Any]) -> None:
    """Decide a silent source's fate from an already-performed probe."""
    now = datetime.utcnow()
    source.last_validated_at = now
    y = compute_yield(db, source.id)
    source.jobs_last_run = y["recent"]
    source.last_productive_at = y["last_productive_at"]

    if reach["ok"]:
        created = source.created_at or now
        if (now - created) < timedelta(days=GRACE_PERIOD_DAYS) and y["ever"] == 0:
            source.maturity_level = NEW
            source.diagnosis = DIAG_NEVER_CRAWLED
            source.diagnosis_detail = "Registered recently; not yet crawled."
            return
        source.maturity_level = UNPRODUCTIVE
        source.diagnosis = DIAG_NO_YIELD
        source.diagnosis_detail = (
            f"Reachable ({reach['detail']}) but no jobs in "
            f"{YIELD_WINDOW_DAYS} days. Ever produced: {y['ever']}."
        )[:500]
        source.validation_failures = 0
        return

    source.validation_failures = (source.validation_failures or 0) + 1
    source.diagnosis = reach["diagnosis"]
    source.diagnosis_detail = reach["detail"][:500]
    # See qualify_source(): a non-productive source never keeps `qualified`.
    if source.validation_failures >= DEMOTE_AFTER_FAILURES:
        source.maturity_level = UNREACHABLE
    else:
        source.maturity_level = UNPRODUCTIVE


def registry_health(db: Session, country: Optional[str] = None) -> Dict[str, Any]:
    """
    Honest summary of the registry, for the Job Sources tab and the banner.

    This is the number that was previously unavailable without writing SQL.
    """
    q = db.query(JobSource).filter(JobSource.is_active == True)
    if country:
        q = q.filter(JobSource.country == country)
    sources = q.all()

    by_level: Dict[str, int] = {}
    by_diagnosis: Dict[str, int] = {}
    for s in sources:
        by_level[s.maturity_level or "unknown"] = by_level.get(s.maturity_level or "unknown", 0) + 1
        if s.diagnosis:
            by_diagnosis[s.diagnosis] = by_diagnosis.get(s.diagnosis, 0) + 1

    total = len(sources)
    qualified = by_level.get(QUALIFIED, 0)
    # Duplicate rows are not sites: the honest denominator is distinct sites.
    duplicates = by_diagnosis.get(DIAG_DUPLICATE, 0)
    sites = total - duplicates
    return {
        "country": country,
        "active_sources": total,
        "duplicate_rows": duplicates,
        "distinct_sites": sites,
        "qualified": qualified,
        "qualified_pct": round(100 * qualified / total) if total else 0,
        "qualified_pct_of_sites": round(100 * qualified / sites) if sites else 0,
        "by_level": by_level,
        "by_diagnosis": by_diagnosis,
        "yield_window_days": YIELD_WINDOW_DAYS,
    }
