"""
PF1 — a profile change must reach the user's job matches.

Nothing was cached, so a profile edit was always *visible* to whatever ran next.
The defect was that nothing ran next: alignment happened only on the two manual
buttons, the post-crawl worker, and the weekly capture. A user could change their
target title, look at My Matches, see an identical list ranked against the old
profile, and get no indication anything needed clicking — for up to seven days.
"""

from datetime import datetime, timedelta

import pytest

from app.models.database import BackgroundTask, SystemIssue
from app.services import profile_change as pc
from app.services import system_issues as si


class TestProfileChangeIsRecorded:
    def test_marking_stale_raises_a_banner_issue(self, db, test_user):
        pc.mark_alignment_stale(db, test_user.id, "target title changed")

        codes = [i["code"] for i in si.active_issues(db)]
        assert si.ALIGNMENT_STALE in codes
        issue = db.query(SystemIssue).filter(
            SystemIssue.code == si.ALIGNMENT_STALE
        ).first()
        assert "Target Scoring" in (issue.detail or ""), (
            "the banner must say what to click, not merely that something is wrong"
        )

    def test_stale_marker_is_readable(self, db, test_user):
        assert pc.is_alignment_stale(db, test_user.id) is None
        pc.mark_alignment_stale(db, test_user.id)
        assert pc.is_alignment_stale(db, test_user.id) is not None

    def test_clearing_is_safe_when_nothing_is_stale(self, db, test_user):
        """A completed re-align clears unconditionally; it must not need a check."""
        pc.clear_alignment_stale(db, test_user.id)   # no exception
        assert pc.is_alignment_stale(db, test_user.id) is None

    def test_clearing_removes_the_marker_and_the_issue(self, db, test_user):
        pc.mark_alignment_stale(db, test_user.id)
        pc.clear_alignment_stale(db, test_user.id)

        assert pc.is_alignment_stale(db, test_user.id) is None
        assert si.ALIGNMENT_STALE not in [i["code"] for i in si.active_issues(db)]

    def test_the_marker_is_per_user(self, db, test_user):
        pc.mark_alignment_stale(db, test_user.id)
        assert pc.is_alignment_stale(db, test_user.id) is not None
        assert pc.is_alignment_stale(db, test_user.id + 999) is None


class TestRealignIsDebouncedAndNeverConcurrent:
    def test_marks_stale_even_when_the_launch_is_skipped(self, db, test_user):
        """
        The banner mark happens FIRST and unconditionally. If the launch fails or
        is skipped, the outcome degrades to "you must click Target Scoring" —
        never to "your matches are silently wrong".
        """
        db.add(BackgroundTask(
            user_id=None, task_type="weekly_capture", status="running",
            created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        ))
        db.commit()

        outcome = pc.request_realign(db, test_user.id, "skill added")

        assert outcome["launched"] is False
        assert pc.is_alignment_stale(db, test_user.id) is not None, (
            "a skipped launch must still leave the user informed"
        )

    def test_does_not_run_alongside_a_crawl(self, db, test_user):
        """
        A crawl and an alignment write the same JobMatch rows; the last writer
        would win arbitrarily.
        """
        db.add(BackgroundTask(
            user_id=None, task_type="ingest_jobs", status="running",
            created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        ))
        db.commit()

        outcome = pc.request_realign(db, test_user.id)
        assert outcome["launched"] is False
        assert "ingest_jobs" in outcome["reason"]

    def test_rapid_edits_are_debounced_to_one_run(self, db, test_user):
        """
        Editing five preference fields in a row should cause one re-align, not
        five concurrent ones racing over the same rows.
        """
        db.add(BackgroundTask(
            user_id=test_user.id, task_type="realign_profile", status="completed",
            created_at=datetime.utcnow(), finished_at=datetime.utcnow(),
        ))
        db.commit()

        outcome = pc.request_realign(db, test_user.id)
        assert outcome["launched"] is False
        assert outcome["reason"] == "debounced"

    def test_an_old_realign_does_not_debounce_a_new_one(self, db, test_user):
        db.add(BackgroundTask(
            user_id=test_user.id, task_type="realign_profile", status="completed",
            created_at=datetime.utcnow() - (pc.REALIGN_DEBOUNCE + timedelta(minutes=5)),
            finished_at=datetime.utcnow() - pc.REALIGN_DEBOUNCE,
        ))
        db.commit()

        outcome = pc.request_realign(db, test_user.id)
        # It may or may not launch depending on the task runner's loop, but it
        # must not be refused as a duplicate of a run that finished long ago.
        assert outcome.get("reason") != "debounced"


class TestEndpointsRequestRealignment:
    def test_profile_update_requests_a_realign(self, client, auth_headers, db):
        resp = client.put("/profile", json={"desired_job_title": "CTO"},
                          headers=auth_headers)
        assert resp.status_code == 200

        codes = [i["code"] for i in si.active_issues(db)]
        assert si.ALIGNMENT_STALE in codes, (
            "changing the target title must not leave matches silently stale"
        )

    def test_adding_a_skill_requests_a_realign(self, client, auth_headers, db):
        resp = client.post("/profile/skills",
                           json={"name": "Kubernetes", "category": "technical"},
                           headers=auth_headers)
        assert resp.status_code == 201
        assert si.ALIGNMENT_STALE in [i["code"] for i in si.active_issues(db)]

    def test_a_realign_failure_does_not_break_the_edit(self, client, auth_headers):
        """
        The user asked to change their profile, not to re-rank jobs. A scheduling
        failure must not turn a successful edit into a 500.
        """
        from unittest.mock import patch
        with patch("app.services.profile_change.request_realign",
                   side_effect=RuntimeError("boom")):
            resp = client.put("/profile", json={"desired_job_title": "CIO"},
                              headers=auth_headers)
        assert resp.status_code == 200


class TestDocumentImportCategorisesSkills:
    def test_add_skills_defaults_to_a_real_category(self, db, test_user):
        """
        PD8: `add_skills` wrote `category = NULL`, and the document generator
        filtered `category == 'technical'` — so 0 of 33 technical skills on a real
        profile came from an uploaded CV.
        """
        from app.models.database import UserSkill
        from app.services.profile import ProfileService

        ProfileService().add_skills(db, test_user.id, ["Terraform"], source_doc_id=1)

        row = db.query(UserSkill).filter(
            UserSkill.user_id == test_user.id,
            UserSkill.skill_name == "Terraform",
        ).first()
        assert row is not None
        assert row.category, "a skill written with no category is invisible downstream"

    def test_document_skills_reach_the_writer(self, db, test_user):
        from app.services.profile import ProfileService
        from app.services.profile_context import build_master_context

        ProfileService().add_skills(db, test_user.id, ["Terraform", "Ansible"],
                                    source_doc_id=1)
        ctx = build_master_context(db, test_user.id)
        assert "Terraform" in ctx["skills"] and "Ansible" in ctx["skills"]
