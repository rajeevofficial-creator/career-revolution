"""
Background workers for the Job Finder pipeline.

Each worker has the signature (handle, db) -> awaitable result, per the
contract in app/services/task_runner.py. They own their own DB session and
report progress as they go, so the UI can show real state instead of an
indefinite spinner.

Kept out of main.py so the endpoints stay thin and the workers stay testable
without an HTTP layer.
"""

import logging
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.database import JobOpportunity, JobMatch, UserProfile
from app.services import system_issues as si

logger = logging.getLogger(__name__)


# ── Stage 1: ingest ──────────────────────────────────────────────────────────

async def ingest_jobs_worker(handle, db: Session, country: str,
                             user_id: Optional[int] = None) -> Dict[str, Any]:
    """Crawl every active source for `country`, then align to the user."""
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.models.database import JobSource

    total_sources = (
        db.query(JobSource)
        .filter(JobSource.is_active == True,
                JobSource.maturity_level != "invalid",
                JobSource.country == country)
        .count()
    )
    handle.set_total(max(total_sources, 1))
    handle.progress(0, f"Crawling {total_sources} sources for {country}…")

    agent = JobFinderAgent(db)
    # `task=handle` lets the detail-capture step report its own progress. That
    # step fetches one page per posting and is the long pole of a first run
    # (~5 postings/second), so without it the UI would sit at "crawl complete"
    # for several minutes with nothing to show.
    try:
        result = await agent.ingest_jobs(country, task=handle)
    except Exception as e:
        # A crawl that dies must say so on the banner. Previously this surfaced
        # only as a stale catalogue and a filter that returned nothing.
        si.raise_issue(
            db,
            code=si.CAPTURE_RUN_FAILED,
            title="Job capture run failed",
            detail=(
                f"The capture run for {country} stopped with "
                f"{type(e).__name__}: {e}. Job data is as old as the last "
                f"successful run."
            ),
            severity=si.CRITICAL,
        )
        raise

    handle.progress(total_sources, "Capture complete — aligning to your profile…")

    # A run that found nothing is not a success: it means every source failed,
    # and the retirement sweep will have correctly declined to retire anything.
    if not result.get("raw_found"):
        si.raise_issue(
            db,
            code=si.CAPTURE_RUN_FAILED,
            title="Job capture returned no listings",
            detail=(
                f"All {total_sources} sources for {country} were crawled but none "
                f"returned a listing. This usually means a network problem or that "
                f"source page structures have changed — not that the market is empty. "
                f"Existing jobs were left untouched."
            ),
            severity=si.CRITICAL,
        )
    else:
        si.resolve_issue(db, si.CAPTURE_RUN_FAILED)
        si.resolve_issue(db, si.CAPTURE_DATA_STALE)

    if user_id:
        align = await agent.align_jobs_to_user(user_id)
        result["alignment"] = align

    return result


# ── Liveness sweep ───────────────────────────────────────────────────────────

async def liveness_sweep_worker(handle, db: Session, user_id: Optional[int],
                                scope: str = "matched",
                                limit: int = 500) -> Dict[str, Any]:
    """Re-validate that stored jobs still accept applications."""
    from app.services.job_liveness import JobLivenessService

    q = db.query(JobOpportunity).filter(JobOpportunity.is_live == True)
    if scope == "matched" and user_id:
        q = (q.join(JobMatch, JobMatch.job_opportunity_id == JobOpportunity.id)
              .filter(JobMatch.user_id == user_id,
                      or_(JobMatch.is_eligible == True,
                          JobMatch.is_eligible.is_(None)))
              .order_by(JobMatch.alignment_score.desc()))
    else:
        q = q.order_by(JobOpportunity.liveness_checked_at.asc().nullsfirst())

    jobs = q.limit(limit).all()
    handle.set_total(len(jobs) or 1)
    handle.progress(0, f"Checking {len(jobs)} postings…")

    if not jobs:
        return {"checked": 0, "retired": 0, "scope": scope}

    svc = JobLivenessService(timeout=10)
    svc = JobLivenessService(timeout=10)
    verdicts = []
    retired = 0
    counts: Dict[str, int] = {}
    batch_size = 25
    for start in range(0, len(jobs), batch_size):
        chunk = jobs[start:start + batch_size]
        chunk_verdicts = await svc.check_many(
            [j.application_url for j in chunk],
            max_concurrent=15,
        )
        for job, verdict in zip(chunk, chunk_verdicts):
            counts[verdict.status] = counts.get(verdict.status, 0) + 1
            if svc.apply_verdict(db, job, verdict):
                retired += 1
        checked_so_far = start + len(chunk)
        handle.progress(checked_so_far, f"Checked {checked_so_far}/{len(jobs)} — {retired} retired")
    return {"checked": len(jobs), "retired": retired, "breakdown": counts, "scope": scope}
    if False:
        verdicts = await svc.check_many([j.application_url for j in jobs],
                                    max_concurrent=10)

        pass
    counts: Dict[str, int] = {}
    for i, (job, verdict) in enumerate(zip(jobs, verdicts), start=1):
        counts[verdict.status] = counts.get(verdict.status, 0) + 1
        if svc.apply_verdict(db, job, verdict):
            retired += 1
        if i % 25 == 0 or i == len(jobs):
            handle.progress(i, f"Checked {i}/{len(jobs)} — {retired} retired")

    return {"checked": len(jobs), "retired": retired,
            "breakdown": counts, "scope": scope}


# ── Enrichment (B4) ──────────────────────────────────────────────────────────

async def enrich_jobs_worker(handle, db: Session, user_id: int,
                             limit: int = 150,
                             only_eligible: bool = True) -> Dict[str, Any]:
    """
    Fetch the real posting text for jobs that have none, then re-derive
    metadata and re-score from it.

    Bounded and eligibility-scoped on purpose: fetching a detail page per job
    is the expensive part of the pipeline, and it is only worth paying for on
    jobs that already passed Stage 2.
    """
    from app.services.job_enrichment import JobEnrichmentService
    from agents.job_search_agent.job_finder_agent import JobFinderAgent

    profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
    if not profile:
        return {"error": "User profile not found"}

    agent = JobFinderAgent(db)
    gov = agent._get_governance(user_id)

    # Jobs lacking real content, best-scoring first.
    q = (
        db.query(JobOpportunity, JobMatch)
        .join(JobMatch, JobMatch.job_opportunity_id == JobOpportunity.id)
        .filter(
            JobMatch.user_id == user_id,
            JobOpportunity.is_live == True,
            JobOpportunity.enriched_at.is_(None),
        )
    )
    if only_eligible:
        q = q.filter(or_(JobMatch.is_eligible == True,
                         JobMatch.is_eligible.is_(None)))
    pairs = q.order_by(JobMatch.alignment_score.desc()).limit(limit).all()

    handle.set_total(len(pairs) or 1)
    handle.progress(0, f"Fetching {len(pairs)} job descriptions…")

    if not pairs:
        # Same keys as the success path — a caller should never have to guess
        # which shape it got back.
        return {"attempted": 0, "enriched": 0, "rescored": 0,
                "companies_fixed": 0, "dates_found": 0}

    svc = JobEnrichmentService()
    enriched_list = await svc.fetch_many([j.application_url for j, _ in pairs],
                                         max_concurrent=8)

    enriched = rescored = companies_fixed = dates_found = 0

    for i, ((job, match), data) in enumerate(zip(pairs, enriched_list), start=1):
        # Mark as attempted regardless, so a permanently unreadable page is not
        # retried on every run.
        job.enriched_at = datetime.utcnow()

        if data.has_content:
            job.description = data.description
            enriched += 1

            # The employer is often only discoverable on the detail page —
            # portal listings do not expose it, which is why ~a third of rows
            # read "Unknown".
            if data.company and (not job.company or job.company in ("Unknown", "")):
                job.company = data.company
                companies_fixed += 1

            if data.location and (not job.location or job.location in ("Unknown", "")):
                job.location = data.location

            if data.posted_at and not job.posted_at:
                job.posted_at = data.posted_at
                dates_found += 1

            # Re-derive attributes and re-rank now that real text exists.
            meta = agent._detect_job_metadata(job.title, data.description)
            for field in ("job_type", "work_mode", "experience_level"):
                if meta[field]:
                    setattr(job, field, meta[field])

            eligible, reason = agent._evaluate_eligibility(
                job.title, data.description, profile, gov
            )
            match.is_eligible = eligible
            match.eligibility_reason = reason
            # Always scored, eligible or not. `... if eligible else 0` here was
            # one of four sites that re-merged eligibility into the score.
            match.alignment_score = agent._calculate_alignment_score(
                job.title, data.description, profile, gov
            )
            rescored += 1

        if i % 10 == 0 or i == len(pairs):
            db.commit()
            handle.progress(i, f"Enriched {enriched}/{i} fetched")

    db.commit()
    logger.info(
        f"Enrichment — {enriched} descriptions, {companies_fixed} employers, "
        f"{dates_found} posting dates, {rescored} re-scored"
    )
    return {
        "attempted": len(pairs),
        "enriched": enriched,
        "rescored": rescored,
        "companies_fixed": companies_fixed,
        "dates_found": dates_found,
    }


# ── Batch Prepare Top Matches (AA-BATCH-1) ───────────────────────────────────

async def batch_prepare_worker(
    handle,
    db: Session,
    user_id: int,
    min_score: int = 75,
    limit: int = 5,
) -> Dict[str, Any]:
    """
    Find the top eligible live JobMatch records for `user_id` scoring >= `min_score`
    that do not yet have prepared/applied materials, create or reuse a draft
    JobApplication row for each, and run `JobPreparationAgent.prepare_application`
    sequentially with progress reporting.
    """
    from app.models.database import JobApplication
    from app.services.job_liveness import JobLivenessService
    from agents.job_preparation_agent import JobPreparationAgent

    existing_apps = (
        db.query(JobApplication)
        .filter(JobApplication.user_id == user_id)
        .all()
    )
    already_handled_opp_ids = {
        a.job_opportunity_id
        for a in existing_apps
        if a.job_opportunity_id is not None
        and a.status in ("prepared", "needs_review", "applying", "applied", "interviewing", "offered")
        and a.tailored_cv
        and a.cover_letter
    }
    draft_by_opp_id = {
        a.job_opportunity_id: a
        for a in existing_apps
        if a.job_opportunity_id is not None and a.id is not None
    }

    q = (
        db.query(JobMatch, JobOpportunity)
        .join(JobOpportunity, JobMatch.job_opportunity_id == JobOpportunity.id)
        .filter(
            JobMatch.user_id == user_id,
            JobOpportunity.is_live == True,
            or_(JobMatch.is_eligible == True, JobMatch.is_eligible.is_(None)),
            JobMatch.alignment_score >= min_score,
        )
        .order_by(JobMatch.alignment_score.desc())
    )
    candidates = []
    for match, job in q.all():
        if job.id in already_handled_opp_ids:
            continue
        candidates.append((match, job))
        if len(candidates) >= limit:
            break

    handle.set_total(len(candidates) or 1)
    handle.progress(0, f"Preparing {len(candidates)} top match(es) (score >= {min_score}%)…")

    if not candidates:
        return {
            "attempted": 0,
            "prepared": 0,
            "needs_review": 0,
            "skipped_closed": 0,
            "errors": 0,
            "min_score": min_score,
        }

    prep_agent = JobPreparationAgent(db)
    liveness_svc = JobLivenessService()

    prepared = needs_review = skipped_closed = errors = 0

    for i, (match, job) in enumerate(candidates, start=1):
        handle.progress(i - 1, f"[{i}/{len(candidates)}] Checking & preparing {job.title} at {job.company}…")

        # JIT liveness check so we don't spend 4 LLM calls on a dead posting
        if job.application_url:
            try:
                verdict = liveness_svc.check(job.application_url)
                liveness_svc.apply_verdict(db, job, verdict)
                if verdict.is_definitive_dead:
                    skipped_closed += 1
                    handle.progress(i, f"[{i}/{len(candidates)}] Skipped closed posting: {job.title}")
                    continue
            except Exception as e:
                logger.debug(f"Batch prepare liveness check skipped for job {job.id}: {e}")

        app_row = draft_by_opp_id.get(job.id)
        if not app_row:
            app_row = JobApplication(
                user_id=user_id,
                job_opportunity_id=job.id,
                application_url=job.application_url,
                status="draft",
            )
            db.add(app_row)
            db.commit()
            db.refresh(app_row)

        try:
            res = await prep_agent.prepare_application(user_id, app_row.id)
            db.refresh(app_row)
            if res.get("status") == "success":
                if app_row.status == "needs_review":
                    needs_review += 1
                else:
                    prepared += 1
            else:
                errors += 1
                msg = str(res.get("message") or "")
                if "budget" in msg.lower() or "cap" in msg.lower():
                    handle.progress(i, f"Stopped early: LLM daily budget reached ({prepared} prepared).")
                    break
        except Exception as e:
            logger.warning(f"Batch prepare failed for application {app_row.id}: {e}")
            errors += 1
            if "budget" in str(e).lower() or "cap" in str(e).lower():
                handle.progress(i, f"Stopped early: LLM daily budget reached ({prepared} prepared).")
                break

        handle.progress(
            i,
            f"Processed {i}/{len(candidates)} — {prepared} prepared, {needs_review} needs review",
        )

    return {
        "attempted": len(candidates),
        "prepared": prepared,
        "needs_review": needs_review,
        "skipped_closed": skipped_closed,
        "errors": errors,
        "min_score": min_score,
    }


# ── Batch Auto-Apply Prepared (AA-BATCH-2) ───────────────────────────────────

async def batch_apply_worker(
    handle,
    db: Session,
    user_id: int,
    limit: int = 5,
) -> Dict[str, Any]:
    """
    Sequentially run `AutoApplyAgent.run_automation` on applications with
    `status == 'prepared'`. Explicitly skips `needs_review` so ungrounded
    claims are never auto-submitted without human approval.
    """
    from app.models.database import JobApplication
    from app.services.job_liveness import JobLivenessService
    from app.services.consolidator_resolver import is_consolidator_url
    from agents.auto_apply_agent import AutoApplyAgent

    all_prepared = (
        db.query(JobApplication)
        .filter(
            JobApplication.user_id == user_id,
            JobApplication.status == "prepared",
            JobApplication.tailored_cv.isnot(None),
            JobApplication.cover_letter.isnot(None),
        )
        .order_by(JobApplication.generated_at.desc())
        .all()
    )

    # Prioritize direct corporate ATS portals (Workday, SAP SuccessFactors, Softfactors,
    # Refline, SmartRecruiters, Greenhouse, Lever) ahead of job-board consolidators!
    def _app_priority(a: JobApplication) -> tuple:
        u = (a.application_url or (a.job_opportunity.application_url if a.job_opportunity else "") or "").lower()
        is_cons = is_consolidator_url(u)
        return (1 if is_cons else 0, -(a.id or 0))

    all_prepared.sort(key=_app_priority)
    # Never submit a second application for a role already applied to under
    # another listing of the same employer (application_status.find_duplicate_application).
    from app.services.application_status import find_duplicate_application, SUBMITTED_STATUSES
    def _is_duplicate(a: JobApplication) -> bool:
        job = a.job_opportunity
        if job is None:
            return False
        dup = find_duplicate_application(db, user_id, job.company, job.title, exclude_id=a.id)
        return dup is not None and dup.status in SUBMITTED_STATUSES
    all_prepared = [a for a in all_prepared if not _is_duplicate(a)]
    apps = all_prepared[:limit]

    skipped_needs_review = (
        db.query(JobApplication)
        .filter(
            JobApplication.user_id == user_id,
            JobApplication.status == "needs_review",
        )
        .count()
    )

    handle.set_total(len(apps) or 1)
    handle.progress(0, f"Starting Auto-Apply for {len(apps)} prepared application(s)…")

    if not apps:
        return {
            "attempted": 0,
            "applied": 0,
            "intervention": 0,
            "skipped_closed": 0,
            "skipped_needs_review": skipped_needs_review,
            "errors": 0,
        }

    apply_agent = AutoApplyAgent(db)
    liveness_svc = JobLivenessService()

    applied = intervention = skipped_closed = errors = 0
    stopped_reason = None

    for i, app_row in enumerate(apps, start=1):
        title = app_row.job_opportunity.title if app_row.job_opportunity else f"Application #{app_row.id}"
        company = app_row.job_opportunity.company if app_row.job_opportunity else ""
        handle.progress(i - 1, f"[{i}/{len(apps)}] Auto-applying to {title} ({company})…")

        url = app_row.application_url or (
            app_row.job_opportunity.application_url if app_row.job_opportunity else None
        )
        if url:
            try:
                verdict = liveness_svc.check(url)
                if app_row.job_opportunity is not None:
                    liveness_svc.apply_verdict(db, app_row.job_opportunity, verdict)
                if verdict.is_definitive_dead:
                    from app.services.application_status import mark_job_closed
                    mark_job_closed(app_row, f"Posting closed before apply: {verdict.reason}. Nothing was submitted.")
                    db.commit()
                    skipped_closed += 1
                    handle.progress(i, f"[{i}/{len(apps)}] Skipped closed posting: {title}")
                    continue
            except Exception as e:
                logger.debug(f"Batch apply liveness check skipped for app {app_row.id}: {e}")

        try:
            res = await apply_agent.run_automation(app_row.id)
            st = res.get("status")
            msg = str(res.get("message") or "")
            if res.get("llm_refused"):
                # The budget guard refused a call (daily cap OR loop guard). Every
                # further application would be refused too, so stop the batch and
                # put this one back to 'prepared' — a refusal is not a portal failure.
                db.refresh(app_row)
                app_row.status = "prepared"
                app_row.intervention_message = None
                db.commit()
                handle.progress(i, f"Stopped early: LLM budget guard refused a call ({msg[:160]}). {applied} applied; remaining applications kept in Prepared status.")
                stopped_reason = msg
                break
            if st == "applied":
                applied += 1
            elif st == "intervention":
                intervention += 1
            elif st == "closed":
                # Withdrawn at the source, found while resolving (e.g. a
                # job-room or jobs.ch ad whose API status is CANCELLED/410). Not an error.
                skipped_closed += 1
            else:
                errors += 1
        except Exception as e:
            logger.warning(f"Batch auto-apply failed for application {app_row.id}: {e}")
            errors += 1

        handle.progress(
            i,
            f"Processed {i}/{len(apps)} — {applied} applied, {intervention} need intervention",
        )

    return {
        "attempted": len(apps),
        "applied": applied,
        "intervention": intervention,
        "skipped_closed": skipped_closed,
        "skipped_needs_review": skipped_needs_review,
        "errors": errors,
        "stopped_by_llm_guard": stopped_reason,
    }


#: Task types that drive a user's apply browser. They share one persistent
#: Chromium profile per user, so two of them at once corrupt it (MT-3). Any new
#: type that launches the apply browser belongs here.
APPLY_BROWSER_TASK_TYPES = ("auto_apply", "batch_apply", "scheduled_batch_apply")


async def auto_apply_worker(
    handle,
    db: Session,
    user_id: int,
    application_id: int,
) -> Dict[str, Any]:
    """Run one auto-apply in the background (APP-1).

    It used to run inside `POST /applications/{id}/apply` — `await
    agent.run_automation(id)` in the request itself. A real application takes
    minutes; browsers and proxies give up long before that, so the user saw a
    failure for a run that was still going, with no id to check on it. That
    request was also the one place everything else long-running had already
    moved away from (§0.4).

    **The application row must never be left `applying`.** That status is what
    the endpoint uses to refuse a second run, so a worker that died with it set
    locked the application out until someone edited the database — the
    likeliest single cause of "I keep getting stuck". If the agent raises, the
    row is moved to `requires_intervention` with the reason before the task is
    marked failed.
    """
    from app.models.database import JobApplication
    from agents.auto_apply_agent import AutoApplyAgent

    handle.set_total(1)
    handle.progress(0, "Launching the apply browser…")
    try:
        result = await AutoApplyAgent(db).run_automation(application_id)
    except Exception as e:
        logger.exception(f"auto_apply_worker crashed for application {application_id}")
        try:
            db.rollback()
            app = db.query(JobApplication).filter(
                JobApplication.id == application_id,
                JobApplication.user_id == user_id,
            ).first()
            if app and app.status == "applying":
                app.status = "requires_intervention"
                app.intervention_message = (
                    f"Auto-apply stopped with an internal error: {type(e).__name__}: {e}. "
                    "Nothing was submitted. You can run it again."
                )[:2000]
                db.commit()
        except Exception:
            logger.exception("Could not release the application after a worker crash")
        raise

    handle.progress(1, result.get("message") or f"Finished: {result.get('status')}")
    return {
        "application_id": application_id,
        "status": result.get("status"),
        "message": result.get("message"),
    }
