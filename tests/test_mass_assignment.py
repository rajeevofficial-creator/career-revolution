# -*- coding: utf-8 -*-
"""Guards for SEC-3 — mass assignment on the update endpoints.

`PATCH /applications/{id}` took `updates: Dict[str, Any]` and applied it with::

    for key, value in updates.items():
        if hasattr(application, key):
            setattr(application, key, value)

Every column was therefore writable from the request body. Two exploits, both
reproduced against the running app:

* ``{"user_id": 2}`` handed the application — and its tailored CV, which names
  the employer — to another account.
* ``{"status": "prepared", "grounding_flags": null}`` cleared the §0.9
  hallucination gate, marking an unreviewed document ready to send. That gate
  exists because a fabricated claim reaches a real employer and collapses in an
  interview, so a client-side off-switch for it is the most expensive bug in
  `app/main.py`.

`PUT /profile` had the same shape and was not in the original audit: it takes a
bare `dict`, so `{"user_id": 2}` would have reassigned the whole profile row.

Names describe the wrong behaviour, per the conventions in CLAUDE.md §6.
"""

import json

import pytest

from app.models.database import JobApplication, User, UserProfile
from app.services.auth import get_password_hash


@pytest.fixture
def application(db, test_user):
    row = JobApplication(
        user_id=test_user.id,
        status="needs_review",
        tailored_cv="# CV\nGrounded content.",
        cover_letter="Dear Hiring Manager,",
        grounding_flags=json.dumps(["Claims GDPR certification, not in profile"]),
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def other_user(db):
    u = User(
        email="interloper@example.com",
        password_hash=get_password_hash("x"),
        full_name="Interloper",
    )
    db.add(u)
    db.commit()
    return u


# ── PATCH /applications/{id} ────────────────────────────────────────────────

def test_an_application_cannot_be_reassigned_to_another_user(
    client, auth_headers, db, application, other_user
):
    res = client.patch(
        f"/applications/{application.id}",
        json={"user_id": other_user.id},
        headers=auth_headers,
    )
    assert res.status_code == 422, (
        f"the endpoint accepted a user_id reassignment ({res.status_code})"
    )
    db.refresh(application)
    assert application.user_id != other_user.id


def test_grounding_flags_cannot_be_cleared_by_the_client(
    client, auth_headers, db, application
):
    """The §0.9 gate must not have an off-switch reachable from the browser."""
    res = client.patch(
        f"/applications/{application.id}",
        json={"status": "prepared", "grounding_flags": None},
        headers=auth_headers,
    )
    assert res.status_code == 422, (
        f"grounding_flags was writable from the request body ({res.status_code}) — "
        f"that marks an unreviewed, possibly fabricated document ready to send"
    )
    db.refresh(application)
    assert application.grounding_flags, "the flags were cleared"
    assert application.status == "needs_review"


@pytest.mark.parametrize("field,value", [
    ("id", 999),
    ("cv_path", "../../career_revolution.db"),
    ("cl_path", "C:/Windows/win.ini"),
    ("job_opportunity_id", 123456),
    ("applied_at", "2020-01-01T00:00:00"),
    ("auto_apply_log", "[]"),
    ("intervention_message", "resume please"),
])
def test_system_owned_columns_are_not_writable(
    client, auth_headers, application, field, value
):
    """`cv_path` is the one that matters most: it is a *path we later read*.

    A writable `cv_path` turns the authenticated materials route into arbitrary
    file read, which is why that route also verifies the resolved path sits
    under the upload root.
    """
    res = client.patch(
        f"/applications/{application.id}", json={field: value}, headers=auth_headers
    )
    assert res.status_code == 422, f"{field} was accepted ({res.status_code})"


def test_an_unknown_status_is_refused():
    """An unrecognised status would be stored and then filtered on by nobody."""
    from app.main import ApplicationUpdate
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ApplicationUpdate(status="definitely-hired")


def test_a_rejected_field_is_named_rather_than_ignored(client, auth_headers, application):
    """§0.2 rule 3: reject loudly. A silent no-op is a caller that thinks it saved."""
    res = client.patch(
        f"/applications/{application.id}", json={"user_id": 2}, headers=auth_headers
    )
    assert res.status_code == 422
    # The response body of a *successful* PATCH also contains the string
    # "user_id", so asserting on the text alone would pass with the gate
    # removed. Check the error detail names the offending field.
    detail = json.dumps(res.json()["detail"])
    assert "user_id" in detail and "extra" in detail.lower()


def test_the_legitimate_edit_still_works(client, auth_headers, db, application):
    """A gate that blocks everything protects nothing. This is the real payload
    the Applying Engine sends from `saveApplicationChanges()`."""
    res = client.patch(
        f"/applications/{application.id}",
        json={
            "status": "prepared",
            "notes": "Followed up by email.",
            "tailored_cv": "# CV\nRevised by the user.",
            "cover_letter": "Dear Dr Meier,",
        },
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    db.refresh(application)
    assert application.notes == "Followed up by email."
    assert "Revised by the user" in application.tailored_cv


def test_reviewing_a_flagged_application_still_promotes_it(
    client, auth_headers, db, application
):
    """The one path that legitimately clears `grounding_flags` is the server's
    own: the user edited the content of a `needs_review` application."""
    res = client.patch(
        f"/applications/{application.id}",
        json={"status": "prepared", "tailored_cv": "# CV\nFixed by the user."},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    db.refresh(application)
    assert application.status == "prepared"
    assert application.grounding_flags is None


def test_another_users_application_is_not_patchable(
    client, auth_headers, db, other_user
):
    row = JobApplication(user_id=other_user.id, status="draft", notes="theirs")
    db.add(row)
    db.commit()
    res = client.patch(
        f"/applications/{row.id}", json={"notes": "mine now"}, headers=auth_headers
    )
    assert res.status_code == 404
    db.refresh(row)
    assert row.notes == "theirs"


# ── PUT /profile ────────────────────────────────────────────────────────────

def test_a_profile_cannot_be_reassigned_to_another_user(
    client, auth_headers, db, test_user, other_user
):
    """Not in the original audit. `PUT /profile` takes a bare dict."""
    res = client.put(
        "/profile", json={"user_id": other_user.id}, headers=auth_headers
    )
    assert res.status_code == 400, (
        f"the profile accepted a user_id reassignment ({res.status_code})"
    )
    profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
    assert profile is not None, "the profile was moved to another account"


def test_the_profile_picture_path_is_not_client_settable(client, auth_headers):
    """It is read back off disk when a CV is rendered, so a settable value
    points `_get_image_data_uri` at any file we can open."""
    res = client.put(
        "/profile",
        json={"profile_picture_url": "/../../career_revolution.db"},
        headers=auth_headers,
    )
    assert res.status_code == 400


def test_a_legitimate_preference_change_still_works(client, auth_headers, db, test_user):
    res = client.put(
        "/profile",
        json={"desired_job_title": "Head of IT", "desired_location": "Basel, Switzerland"},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
    assert profile.desired_job_title == "Head of IT"
