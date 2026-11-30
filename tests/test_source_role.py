"""
Source role — every JobSource is stored as `employer` or `consolidator`.

Production symptom this pins: whether a source was a consolidator (jobs.ch,
job-room.ch, a recruiter) was re-guessed at each call site from `source_type`
plus a host list. `government_portal` covers both job-room (a consolidator) and
the Federal Administration / ETH (employers), so the same source could be
treated differently by different readers, and nothing on the Job Sources tab
told the operator which kind a source was.
"""

from app.models.database import JobSource
from app.services import consolidator_resolver as cr


class TestClassifier:
    def test_host_evidence_beats_the_declared_type(self):
        role, reason = cr.classify_source_role("company_career_page", "https://www.jobs.ch/en/vacancies/")
        assert role == cr.ROLE_CONSOLIDATOR
        assert "jobs.ch" in reason

    def test_government_portal_is_split_by_host(self):
        """job-room is a consolidator; ETH publishes its own vacancies."""
        assert cr.classify_source_role("government_portal", "https://www.job-room.ch/job-search")[0] == cr.ROLE_CONSOLIDATOR
        assert cr.classify_source_role("government_portal", "https://www.jobs.ethz.ch/")[0] == cr.ROLE_EMPLOYER

    def test_recruiter_is_a_consolidator(self):
        assert cr.classify_source_role("boutique_recruiter", "https://www.hays.ch/")[0] == cr.ROLE_CONSOLIDATOR

    def test_linkedin_source_is_a_consolidator_but_linkedin_urls_are_not_redirect_shells(self):
        """Classification counts LinkedIn as a board; the apply path must not."""
        assert cr.classify_source_role("job_board", "https://www.linkedin.com/jobs/")[0] == cr.ROLE_CONSOLIDATOR
        assert cr.is_consolidator_url("https://www.linkedin.com/jobs/view/123") is False

    def test_no_evidence_stays_unknown(self):
        """Unknown is not a reason to guess (§5 invariant 2)."""
        role, reason = cr.classify_source_role(None, "https://example.com/")
        assert role is None
        assert reason.startswith("unclassified")

    def test_host_match_is_by_host_not_substring(self):
        """Invariant 18: 'jobs.ch' in url matched ictjobs.ch-like hosts."""
        assert cr.classify_source_role("company_career_page", "https://notjobs.ch.example.com/")[0] == cr.ROLE_EMPLOYER


class TestStoredOnSave:
    def test_every_new_source_is_classified_on_insert(self, db):
        src = JobSource(name="Jobup", url="https://www.jobup.ch/", source_type="standard_portal")
        db.add(src); db.commit()
        assert src.source_role == cr.ROLE_CONSOLIDATOR
        assert src.source_role_set_by == "auto"
        assert src.source_role_reason

    def test_changing_url_reclassifies(self, db):
        src = JobSource(name="X", url="https://careers.example-employer.com/", source_type="company_career_page")
        db.add(src); db.commit()
        assert src.source_role == cr.ROLE_EMPLOYER
        src.url = "https://www.jobs.ch/en/companies/x"
        db.commit()
        assert src.source_role == cr.ROLE_CONSOLIDATOR

    def test_operator_override_survives_updates(self, db):
        src = JobSource(name="ETH", url="https://www.jobs.ethz.ch/", source_type="government_portal")
        db.add(src); db.commit()
        src.source_role = cr.ROLE_CONSOLIDATOR
        src.source_role_set_by = "operator"
        db.commit()
        src.description = "touched"
        db.commit()
        assert src.source_role == cr.ROLE_CONSOLIDATOR

    def test_stored_role_is_what_readers_use(self, db):
        src = JobSource(name="Hays", url="https://www.hays.ch/", source_type="boutique_recruiter")
        db.add(src); db.commit()
        src.source_role = cr.ROLE_EMPLOYER
        src.source_role_set_by = "operator"
        db.commit()
        assert cr.source_is_consolidator(src) is False


class TestApi:
    def test_role_is_returned_and_filterable(self, client, db):
        db.add_all([
            JobSource(name="Board", url="https://www.jobs.ch/", source_type="standard_portal"),
            JobSource(name="Roche", url="https://careers.roche.com/", source_type="company_career_page"),
        ])
        db.commit()
        rows = client.get("/jobs/sources").json()
        assert {r["name"]: r["source_role"] for r in rows if r["name"] in ("Board", "Roche")} == {
            "Board": "consolidator", "Roche": "employer"}
        only = client.get("/jobs/sources?role=consolidator").json()
        assert only and all(r["source_role"] == "consolidator" for r in only)

    def test_unknown_role_filter_is_rejected_loudly(self, client):
        """A typo must not silently return an empty registry (§0.2)."""
        r = client.get("/jobs/sources?role=consolidators")
        assert r.status_code == 400

    def test_override_requires_admin_and_sticks(self, client, db, test_user):
        src = JobSource(name="ETH", url="https://www.jobs.ethz.ch/", source_type="government_portal")
        db.add(src); db.commit()
        test_user.is_admin = False; db.commit()
        assert client.put(f"/jobs/sources/{src.id}/role", json={"role": "consolidator"}).status_code == 403
        test_user.is_admin = True; db.commit()
        r = client.put(f"/jobs/sources/{src.id}/role", json={"role": "consolidator"})
        assert r.status_code == 200 and r.json()["source_role_set_by"] == "operator"
        r = client.put(f"/jobs/sources/{src.id}/role", json={"role": "auto"})
        assert r.json()["source_role"] == "employer"
        assert client.put(f"/jobs/sources/{src.id}/role", json={"role": "boss"}).status_code == 400
