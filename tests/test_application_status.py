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
