"""
`rejected` means an employer turned the candidate down; `closed` means the job
closed before anything was submitted.

Production symptom (2026-11-30): nine applications were shown REJECTED with a
Run Auto button although none had been submitted — their jobs had expired or
leaked in from a foreign aggregator, and the batch wrote `rejected` for "the
posting is gone".
"""

from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from app.models.database import JobApplication
from app.services.application_status import JOB_CLOSED, mark_job_closed


def test_a_closed_job_is_not_a_rejection():
    a = NS(status="prepared", intervention_message=None)
    mark_job_closed(a, "Posting closed before apply: HTTP 410")
    assert a.status == JOB_CLOSED
    assert a.intervention_message.startswith("[job_closed]")


@pytest.mark.parametrize("status", ["applied", "interviewing", "offered", "rejected"])
def test_a_submitted_application_keeps_its_status_when_the_job_closes(status):
    a = NS(status=status, intervention_message="Confirmed by email: x")
    mark_job_closed(a, "HTTP 410")
    assert a.status == status


async def test_the_batch_marks_a_dead_posting_closed_not_rejected(db, test_user, job_opportunity):
    from app.services import job_tasks
    from app.services.job_liveness import LivenessVerdict, DEAD

    app_row = JobApplication(user_id=test_user.id, job_opportunity_id=job_opportunity.id, status="prepared",
                             tailored_cv="cv", cover_letter="cl", application_url="https://example.invalid/job/1")
    db.add(app_row); db.commit()

    class _Liveness:
        def check(self, url):
            return LivenessVerdict(DEAD, "HTTP 410 Gone", "T1", 410)

        def apply_verdict(self, *a, **k):
            pass

    handle = NS(progress=lambda *a, **k: None, set_total=lambda *a, **k: None, db=db)
    with patch("app.services.job_liveness.JobLivenessService", lambda *a, **k: _Liveness()):
        await job_tasks.batch_apply_worker(handle, db, test_user.id, limit=1)
    db.refresh(app_row)
    assert app_row.status == "closed", f"a posting that closed before applying was recorded as {app_row.status}"


def test_a_rejection_email_does_not_turn_a_closed_job_into_a_rejection():
    import app.services.inbox_watcher as iw
    assert "closed" not in iw._PRE_SUBMISSION_STATUSES + ("applied",)


def test_auto_apply_refuses_a_closed_application(client, auth_headers, db, test_user):
    app_row = JobApplication(user_id=test_user.id, status="closed", tailored_cv="cv", cover_letter="cl",
                             intervention_message="[job_closed] Vacancy expired")
    db.add(app_row); db.commit()
    r = client.post(f"/applications/{app_row.id}/apply", headers=auth_headers)
    assert r.status_code == 409, r.text
    assert "closed" in r.json()["detail"]


def test_the_backfill_never_touches_a_real_rejection(db, test_user):
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location(
        "reclassify", pathlib.Path(__file__).parent.parent / "scripts" / "reclassify_closed_applications.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    real = JobApplication(user_id=test_user.id, status="rejected", applied_at=datetime(2026, 11, 25),
                          intervention_message="Rejected by email: Your application for IT Team Lead")
    retired = JobApplication(user_id=test_user.id, status="rejected",
                             intervention_message="Retired: Vacancy expired on jobs.ch (HTTP 404/410)")
    db.add_all([real, retired]); db.commit()
    ids = {a.id for a in mod.candidates(db)}
    assert retired.id in ids
    assert real.id not in ids


def test_prepare_spends_nothing_on_a_closed_posting(client, auth_headers, db, test_user, job_opportunity, monkeypatch):
    """EY #23 / #33 (2026-11-30): the liveness check reported the postings dead
    (LinkedIn 404, job-room CANCELLED) and tailoring ran anyway — model calls and
    a browser probe spent on jobs nobody could apply to."""
    import app.main as main

    app_row = JobApplication(user_id=test_user.id, job_opportunity_id=job_opportunity.id, status="draft",
                             application_url="https://example.invalid/job/404")
    db.add(app_row); db.commit()

    class _MustNotRun:
        def __init__(self, *a, **k):
            raise AssertionError("materials were generated for a closed posting")

    monkeypatch.setattr(main, "_check_job_liveness_jit",
                        lambda db, application: {"status": "dead", "reason": "Posting returned HTTP 404", "tier": "T1", "url": "x"})
    monkeypatch.setattr(main, "JobPreparationAgent", _MustNotRun)
    r = client.post(f"/applications/{app_row.id}/prepare", headers=auth_headers, json={})
    assert r.status_code == 409, r.text
    db.refresh(app_row)
    assert app_row.status == "closed"


# ── Same role, same employer, applied to once (2026-12-01 batch validation) ──

def test_the_same_employer_under_another_name_is_recognised():
    from app.services.application_status import employer_core, same_role
    assert employer_core("EY (Ernst & Young AG)") == employer_core("EY Switzerland Jobs") == "ey"
    assert same_role("Senior Manager / Director - Technology Consulting - Supply Chain Planning",
                     "Senior Manager / Director - Technology Consulting - Supply Chain Plann")
    assert not same_role("Head of IT", "Head of IT Strategy & PMO")


def test_a_second_application_for_the_same_role_is_refused(client, auth_headers, db, test_user, job_source):
    from app.models.database import JobOpportunity
    first = JobOpportunity(source_id=job_source.id, title="Senior Manager / Director - Technology Consulting - Supply Chain Planning",
                           company="EY Switzerland Jobs", application_url="https://careers.ey.com/job/1", is_live=True)
    again = JobOpportunity(source_id=job_source.id, title="Senior Manager / Director - Technology Consulting - Supply Chain Plann",
                           company="EY (Ernst & Young AG)", application_url="https://www.job-room.ch/x/2", is_live=True)
    other = JobOpportunity(source_id=job_source.id, title="Head of IT Strategy & PMO",
                           company="EY (Ernst & Young AG)", application_url="https://careers.ey.com/job/3", is_live=True)
    db.add_all([first, again, other]); db.commit()
    db.add(JobApplication(user_id=test_user.id, job_opportunity_id=first.id, status="applied")); db.commit()
    r = client.post("/applications", headers=auth_headers, json={"job_opportunity_id": again.id})
    assert r.status_code == 409, r.text
    assert "already have an application" in r.json()["detail"]
    assert client.post("/applications", headers=auth_headers, json={"job_opportunity_id": other.id}).status_code == 200


def test_prepare_spends_nothing_on_a_listing_with_no_employer_portal(client, auth_headers, db, test_user, job_opportunity, monkeypatch):
    """Three of five listings in one batch stopped as [consolidator_unresolved]
    AFTER ~7 model calls each had written their CV and letter."""
    import app.main as main

    class _Agent:
        def __init__(self, db): self.db = db
        def _resolve_target(self, application, url):
            application.status = "requires_intervention"
            application.intervention_message = "[consolidator_unresolved] no employer link"
            return {"stop": {"status": "intervention", "message": "no employer link"}}

    class _MustNotRun:
        def __init__(self, *a, **k):
            raise AssertionError("materials were generated for a listing that cannot be applied to")

    app_row = JobApplication(user_id=test_user.id, job_opportunity_id=job_opportunity.id, status="draft",
                             application_url="https://www.jobscout24.ch/en/job/abc")
    db.add(app_row); db.commit()
    monkeypatch.setattr(main, "_check_job_liveness_jit", lambda db, application: None)
    monkeypatch.setattr(main, "AutoApplyAgent", _Agent)
    monkeypatch.setattr(main, "JobPreparationAgent", _MustNotRun)
    r = client.post(f"/applications/{app_row.id}/prepare", headers=auth_headers, json={})
    assert r.status_code == 409, r.text
    db.refresh(app_row)
    assert app_row.status == "requires_intervention"


def test_an_email_channel_still_gets_its_documents(client, auth_headers, db, test_user, job_opportunity, monkeypatch):
    """Aartesys (2026-12-01) takes applications by e-mail; the message promised a
    ready CV and letter, but resolve-first had stopped before generating them."""
    import app.main as main

    class _Agent:
        def __init__(self, db): self.db = db
        def _resolve_target(self, application, url):
            application.status = "requires_intervention"
            application.intervention_message = "Aartesys AG takes applications by e-mail to x@example.com"
            return {"stop": {"status": "intervention", "message": "apply by e-mail"}}

    class _Prep:
        def __init__(self, db): self.db = db
        async def prepare_application(self, uid, aid, job_description_override=None):
            a = self.db.get(JobApplication, aid); a.status = "prepared"; a.tailored_cv = "cv"; a.cover_letter = "cl"
            self.db.commit()
            return {"status": "success"}

    app_row = JobApplication(user_id=test_user.id, job_opportunity_id=job_opportunity.id, status="draft",
                             application_url="https://www.job-room.ch/x")
    db.add(app_row); db.commit()
    monkeypatch.setattr(main, "_check_job_liveness_jit", lambda db, application: None)
    monkeypatch.setattr(main, "AutoApplyAgent", _Agent)
    monkeypatch.setattr(main, "JobPreparationAgent", _Prep)
    r = client.post(f"/applications/{app_row.id}/prepare", headers=auth_headers, json={})
    assert r.status_code == 200, r.text
    db.refresh(app_row)
    assert app_row.tailored_cv == "cv" and app_row.status == "requires_intervention"
    assert "e-mail" in app_row.intervention_message
