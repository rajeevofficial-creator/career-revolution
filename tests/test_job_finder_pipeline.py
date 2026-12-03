"""
Regression tests for the Job Finder pipeline:

    Stage 1  ingest      — all jobs, all sources, no user context
    Stage 2  eligibility — is this job a candidate for this person at all?
    Stage 3  ranking     — how good is it, 0-100

Every test here pins a defect that shipped to production and silently
returned an empty or wrong result set. The existing suite
(test_workflow_linkedin_to_apply.py) covers the apply engine and touches none
of this code, so these behaviours were previously unguarded.
"""

import pytest
from datetime import datetime, timedelta

from app.models.database import JobOpportunity, JobSource, JobMatch, UserProfile, LinkedInJob
from app.services.country_resolver import normalize_country, resolve_country
from agents.job_search_agent.job_finder_agent import JobFinderAgent


# ═══════════════════════════════════════════════════════════════════════════
# Country resolution
# ═══════════════════════════════════════════════════════════════════════════


#: A matchable posting carries its own body (posting_text.text_defect).
FULL_BODY = (
    "The office in Basel needs a colleague for its daily work. The team handles invoices, orders and "
    "letters, and keeps the archive in order. A calm manner and tidy notes matter here. The week has "
    "four days, the desk stands by a window, and lunch happens in a shared kitchen on the second floor. "
    "Newcomers get a mentor during spring.")

class TestCountryResolution:
    """
    `_derive_country` used to fall back to the last comma-separated segment of
    the postal address, producing the country "4414 Füllinsdorf". That string
    was written to JobSource.country and used as a join key, hiding the entire
    source registry from ingestion and search.
    """

    @pytest.mark.parametrize("value,expected", [
        ("Switzerland", "Switzerland"),
        ("switzerland", "Switzerland"),
        ("Schweiz", "Switzerland"),
        ("Suisse", "Switzerland"),
        ("CH", "Switzerland"),
        ("ch", "Switzerland"),
        ("Basel, Switzerland", "Switzerland"),
        ("8000 Zürich", "Switzerland"),
        ("CH-4414 Füllinsdorf", "Switzerland"),
        ("Germany", "Germany"),
        ("Deutschland", "Germany"),
        ("Munich", "Germany"),
        ("DE", "Germany"),
        ("United Kingdom", "UK"),
        ("London", "UK"),
        ("New Delhi", "India"),
    ])
    def test_resolves_to_canonical_name(self, value, expected):
        assert normalize_country(value) == expected

    @pytest.mark.parametrize("value", [
        "nonsense xyz", "", None, "   ", "12345",
    ])
    def test_unresolvable_returns_none_not_passthrough(self, value):
        """Never hand back free text — that is what poisoned JobSource.country."""
        assert normalize_country(value) is None

    def test_street_address_never_yields_a_postcode_as_country(self, db, test_user):
        """The exact production regression."""
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.location = "Arisdörferstrasse 7, 4414 Füllinsdorf"
        profile.desired_location = None
        db.commit()

        resolved = resolve_country(profile)
        assert resolved == "Switzerland"
        assert "Füllinsdorf" not in resolved
        assert resolved in ("Switzerland",)

    def test_desired_location_wins_over_home_address(self, db, test_user):
        """Where you want to work beats where you live."""
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.location = "Berlin, Germany"
        profile.desired_location = "Switzerland"
        db.commit()

        assert resolve_country(profile) == "Switzerland"

    def test_falls_through_to_next_candidate_when_unresolvable(self, db, test_user):
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_location = "qwerty nowhere"
        profile.location = "Basel, Switzerland"
        db.commit()

        assert resolve_country(profile) == "Switzerland"

    def test_falls_back_to_default_when_nothing_resolves(self, db, test_user):
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_location = None
        profile.location = None
        db.commit()

        assert resolve_country(profile) == "Switzerland"


# ═══════════════════════════════════════════════════════════════════════════
# Metadata detection
# ═══════════════════════════════════════════════════════════════════════════

class TestJobMetadataDetection:
    """
    The detector used to default to Permanent / Hybrid / Mid-Senior Level when
    the text said nothing, so 791 of 800 rows carried an invented "Hybrid" that
    the UI then filtered on as fact. It also matched substrings, so "cto"
    matched inside "director" and "intern" inside "international".
    """

    @pytest.fixture
    def agent(self, db):
        return JobFinderAgent(db)

    def test_no_evidence_yields_none_not_a_default(self, agent):
        meta = agent._detect_job_metadata("Projektmitarbeiter", "")
        assert meta["job_type"] is None
        assert meta["work_mode"] is None

    def test_director_is_not_read_as_executive(self, agent):
        """'cto' is a substring of 'dire-cto-r'. This zeroed 25 rows."""
        meta = agent._detect_job_metadata("Associate Director: Information Management", "")
        assert meta["experience_level"] == "Director"

    def test_international_is_not_read_as_intern(self, agent):
        """'intern' is a substring of 'international'. This mislabelled 22 rows."""
        meta = agent._detect_job_metadata(
            "Senior Project Manager",
            "You will work in a collaborative, international environment.",
        )
        assert meta["experience_level"] == "Mid-Senior Level"

    def test_seniority_comes_from_title_not_description(self, agent):
        """A description mentioning the CTO does not make the role a CTO role."""
        meta = agent._detect_job_metadata(
            "IT Support Specialist",
            "Reports to the CTO. Graduate applicants welcome.",
        )
        assert meta["experience_level"] != "Executive"

    def test_lead_is_senior_ic_not_director(self, agent):
        """Tagging 'Lead Engineer' as Director hid it behind the Mid-Senior filter."""
        assert agent._detect_job_metadata("Lead Java Engineer", "")["experience_level"] == "Mid-Senior Level"
        assert agent._detect_job_metadata("Consulting Lead", "")["experience_level"] == "Mid-Senior Level"

    def test_head_of_is_director(self, agent):
        assert agent._detect_job_metadata("Head of Technology", "")["experience_level"] == "Director"

    def test_employment_contract_wording_is_not_a_contract_role(self, agent):
        """Permanent postings routinely say 'employment contract'."""
        meta = agent._detect_job_metadata(
            "IT Manager", "A permanent employment contract is offered."
        )
        assert meta["job_type"] == "Permanent"

    def test_explicit_contract_wording_is_detected(self, agent):
        meta = agent._detect_job_metadata("IT Manager", "This is a fixed-term engagement.")
        assert meta["job_type"] == "Contract"


# ═══════════════════════════════════════════════════════════════════════════
# Stage 2 / Stage 3 separation
# ═══════════════════════════════════════════════════════════════════════════

class TestEligibilityVersusRanking:
    """
    Scoring used `return 0` as a hidden eligibility gate, so "we could not
    classify this" and "we judged this a bad fit" produced the same value.
    """

    @pytest.fixture
    def profile(self, db, test_user):
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = "IT Director"
        p.industry = "IT Management & Consulting"
        p.location = "Basel, Switzerland"
        db.commit()
        return p

    @pytest.fixture
    def agent(self, db):
        return JobFinderAgent(db)

    def test_german_title_without_english_it_keyword_stays_eligible(self, agent, profile):
        """
        The old gate demanded an English IT token anywhere in title+description
        and returned 0 otherwise, silently eliminating the Swiss/German market.
        """
        eligible, reason = agent._evaluate_eligibility("Leiter Informatik", "", profile)
        assert eligible is True
        assert reason is None

    def test_absence_of_evidence_is_not_grounds_for_rejection(self, agent, profile):
        eligible, _ = agent._evaluate_eligibility("Bereichsleiter Digitalisierung", "", profile)
        assert eligible is True

    def test_unrelated_domain_is_rejected_with_a_reason(self, agent, profile):
        eligible, reason = agent._evaluate_eligibility("Küchenmitarbeiter 60%", "", profile)
        assert eligible is False
        assert reason and "domain" in reason.lower()

    def test_worker_class_role_rejected_for_leadership_target(self, agent, profile):
        eligible, reason = agent._evaluate_eligibility("IT Helpdesk Technician", "", profile)
        assert eligible is False
        assert reason

    @pytest.mark.parametrize("title", [
        "Creative director",
        "Art Director",
        "Sales Director EMEA",
        "Marketing Director",
        "HR Director",
        "Medical Director",
    ])
    def test_non_it_leadership_roles_are_rejected(self, agent, profile, title):
        """
        The dangerous false positive: right seniority, wrong discipline.
        "Creative director" scored 55% against an "IT Director" target because
        'director' earned both the seniority bonus and a partial title match.
        """
        eligible, reason = agent._evaluate_eligibility(title, "", profile)
        assert eligible is False, f"{title!r} must not be eligible for an IT target"
        assert reason

    @pytest.mark.parametrize("title", [
        "IT Director",
        "Director of Information Technology",
        "Head of IT",
        "IT Infrastructure Director",
    ])
    def test_it_leadership_roles_remain_eligible(self, agent, profile, title):
        """The exclusion above must not over-fire onto real targets."""
        eligible, _ = agent._evaluate_eligibility(title, "", profile)
        assert eligible is True, f"{title!r} must stay eligible"

    def test_ineligible_job_is_distinguishable_from_low_score(self, agent, profile):
        """The whole point of the split: a reason, not a silent 0."""
        _, reason = agent._evaluate_eligibility("Küchenmitarbeiter", "", profile)
        eligible_ok, reason_ok = agent._evaluate_eligibility("Leiter Informatik", "", profile)
        assert reason is not None
        assert eligible_ok and reason_ok is None

    def test_exact_target_title_outranks_partial_word_match(self, agent, profile):
        """
        Both used to award 30 points because the intended 15-point fallback
        could never fire — the TITLE_MATCH key always exists.
        """
        exact = agent._calculate_alignment_score("IT Director", "", profile)
        partial = agent._calculate_alignment_score("Creative Director", "", profile)
        assert exact > partial

    def test_score_stays_within_bounds(self, agent, profile):
        for title in ["IT Director", "x", "Head of IT Operations and Digital Transformation"]:
            score = agent._calculate_alignment_score(title, "", profile)
            assert 0 <= score <= 100


# ═══════════════════════════════════════════════════════════════════════════
# Search filters
# ═══════════════════════════════════════════════════════════════════════════

class TestSearchFilters:
    """
    Attribute filters excluded rows whose attribute was unknown, turning
    "show me permanent roles" into "hide everything we could not classify" —
    which buried the highest-scoring matches.
    """

    @pytest.fixture
    def seeded(self, db, test_user, job_source):
        """One job per attribute state, all matched to the user."""
        specs = [
            ("Known Permanent Role", "Permanent", "Hybrid", "Mid-Senior Level"),
            ("Unknown Attributes Role", None, None, None),
            ("Known Contract Role", "Contract", "Remote", "Director"),
        ]
        made = []
        for title, jt, wm, el in specs:
            opp = JobOpportunity(
                source_id=job_source.id,
                title=title,
                company="TestCo",
                location="Zurich",
                application_url=f"https://example.com/{title.replace(' ', '-')}",
                job_type=jt, work_mode=wm, experience_level=el,
                # Full posting text: a job without it is held back from search.
                description=FULL_BODY,
                is_live=True,
                first_seen_at=datetime.utcnow(),
            )
            db.add(opp)
            db.flush()
            db.add(JobMatch(
                user_id=test_user.id, job_opportunity_id=opp.id,
                alignment_score=80, is_eligible=True,
            ))
            made.append(opp)
        db.commit()
        return made

    def _titles(self, client, headers, query):
        r = client.get(f"/jobs/search?{query}", headers=headers)
        assert r.status_code == 200
        return {j["title"] for j in r.json()["jobs"]}

    def test_unknown_job_type_is_not_excluded(self, client, auth_headers, seeded):
        titles = self._titles(client, auth_headers, "filter_type=all&job_types=Permanent")
        assert "Unknown Attributes Role" in titles
        assert "Known Permanent Role" in titles

    def test_known_mismatching_job_type_is_excluded(self, client, auth_headers, seeded):
        titles = self._titles(client, auth_headers, "filter_type=all&job_types=Permanent")
        assert "Known Contract Role" not in titles

    def test_unknown_work_mode_is_not_excluded(self, client, auth_headers, seeded):
        titles = self._titles(client, auth_headers, "filter_type=all&work_modes=Hybrid")
        assert "Unknown Attributes Role" in titles

    def test_unknown_experience_level_is_not_excluded(self, client, auth_headers, seeded):
        titles = self._titles(
            client, auth_headers,
            "filter_type=all&experience_level=Mid-Senior%20Level",
        )
        assert "Unknown Attributes Role" in titles

    def test_experience_level_includes_everything_above(self, client, auth_headers, seeded):
        """
        Selecting Mid-Senior must include Director. Exact equality hid 17 of 21
        Director-level matches from a user whose target title was "IT Director",
        and the frontend re-applies the filter on every page load so it could
        not be cleared manually.
        """
        titles = self._titles(
            client, auth_headers,
            "filter_type=all&experience_level=Mid-Senior%20Level",
        )
        assert "Known Contract Role" in titles, "Director-level job must clear a Mid-Senior preference"

    def test_experience_level_includes_one_level_below(self, client, auth_headers, seeded):
        """
        Seniority is a guide, not a hard cut — a strong role one rung below the
        stated preference should still surface and be judged on its score.
        """
        titles = self._titles(
            client, auth_headers,
            "filter_type=all&experience_level=Director",
        )
        assert "Known Permanent Role" in titles, "Mid-Senior job must surface for a Director preference"

    def test_experience_level_still_excludes_two_levels_below(self, client, auth_headers, seeded):
        """One level of tolerance, not unlimited — otherwise the filter is a no-op."""
        titles = self._titles(
            client, auth_headers,
            "filter_type=all&experience_level=Executive",
        )
        assert "Known Permanent Role" not in titles, "Mid-Senior is two levels below Executive"

    def test_remote_location_filter_uses_work_mode(self, client, auth_headers, seeded):
        """
        'Remote' is a work mode, not a place. Filtering `location` for it
        always returned zero rows.
        """
        titles = self._titles(client, auth_headers, "filter_type=all&location_filter=Remote")
        assert "Known Contract Role" in titles

    def test_area_suffix_is_stripped_as_a_suffix(self, client, auth_headers, seeded):
        """`rstrip(' Area')` strips characters, turning 'Geneva' into 'Genev'."""
        titles = self._titles(client, auth_headers, "filter_type=all&location_filter=Zurich%20Area")
        assert "Known Permanent Role" in titles

    def test_page_size_is_capped(self, client, auth_headers):
        assert client.get("/jobs/search?size=500", headers=auth_headers).status_code == 422

    def test_unrecognised_country_falls_back_instead_of_emptying(self, client, auth_headers, seeded):
        """
        An unrecognised country used to be passed straight into the join,
        matching nothing and rendering a blank page with no explanation.
        """
        r = client.get("/jobs/search?filter_type=all&source_country=Atlantis", headers=auth_headers)
        assert r.status_code == 200
        assert r.json()["total"] > 0


# ═══════════════════════════════════════════════════════════════════════════
# Alignment window
# ═══════════════════════════════════════════════════════════════════════════

class TestAlignmentScoresEveryLiveJob:
    """
    There is no age window on alignment any more, and reintroducing one would
    bring back the defect it caused.

    History: align_jobs_to_user used 90 days and score_jobs_for_user used 30, so
    Target Scoring silently scored zero jobs once the newest crawl aged past 30
    days — and reported success. Unifying them on one constant fixed the
    disagreement but not the underlying mistake: bounding alignment by AGE
    stranded rows permanently. 679 eligible matches sat outside the window
    holding a score of 0, and the only query that could refresh them excluded
    them by construction. Freshness belongs to capture and retirement;
    `is_live` is the correct bound here.
    """

    def test_no_age_window_is_applied_to_alignment(self):
        import inspect
        import agents.job_search_agent.job_finder_agent as mod

        src = inspect.getsource(mod)
        assert "JOB_ALIGNMENT_WINDOW_DAYS" not in src, (
            "alignment must not filter by age — that is what stranded 679 rows"
        )
        assert "timedelta(days=30)" not in src
        assert "timedelta(days=90)" not in src

    def test_config_no_longer_exposes_an_alignment_window(self):
        """The constant is retired; an import of it should fail loudly."""
        import app.config as cfg
        assert not hasattr(cfg, "JOB_ALIGNMENT_WINDOW_DAYS")
        assert cfg.ALIGNMENT_SCORE_FLOOR > 0

    @pytest.mark.asyncio
    async def test_scoring_reports_eligible_count(self, db, test_user, job_source):
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_job_title = "IT Director"
        db.commit()

        opp = JobOpportunity(
            source_id=job_source.id, title="Head of IT", company="X",
            description=FULL_BODY,
            application_url="https://example.com/a", is_live=True,
            first_seen_at=datetime.utcnow(),
        )
        db.add(opp)
        db.commit()

        result = await JobFinderAgent(db).score_jobs_for_user(test_user.id)
        assert result["status"] == "success"
        assert result["scored_count"] >= 1
        assert "eligible_count" in result

    @pytest.mark.asyncio
    async def test_very_old_but_live_job_is_still_scored(self, db, test_user, job_source):
        """
        THE defect this replaces. A job first seen 100 days ago but still live is
        still a job someone can apply to, and it must be scored. Under the old
        90-day window it was skipped forever, keeping a score of 0 that read as
        "bad fit" and hiding it below the visibility floor for good.
        """
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_job_title = "IT Director"
        db.commit()

        old_but_open = JobOpportunity(
            source_id=job_source.id, title="Head of IT", company="X",
            description=FULL_BODY,
            application_url="https://example.com/stale", is_live=True,
            first_seen_at=datetime.utcnow() - timedelta(days=100),
        )
        db.add(old_but_open)
        db.commit()

        result = await JobFinderAgent(db).score_jobs_for_user(test_user.id)
        assert result["scored_count"] >= 1

        match = db.query(JobMatch).filter(
            JobMatch.job_opportunity_id == old_but_open.id
        ).first()
        assert match is not None
        assert match.alignment_score is not None, "a live job must never be left unscored"
        assert match.alignment_score > 0, "the scorer floors at BASE_SCORE; 0 means unscored"

    @pytest.mark.asyncio
    async def test_retired_job_is_not_scored(self, db, test_user, job_source):
        """
        `is_live` is the bound that replaced the age window. A withdrawn posting
        is not worth scoring — but it must be excluded for being CLOSED, not for
        being old.
        """
        closed = JobOpportunity(
            source_id=job_source.id, title="Head of IT", company="X",
            application_url="https://example.com/closed", is_live=False,
            first_seen_at=datetime.utcnow(),
        )
        db.add(closed)
        db.commit()

        await JobFinderAgent(db).score_jobs_for_user(test_user.id)
        match = db.query(JobMatch).filter(
            JobMatch.job_opportunity_id == closed.id
        ).first()
        assert match is None


# ═══════════════════════════════════════════════════════════════════════════
# LinkedIn alignment
# ═══════════════════════════════════════════════════════════════════════════

class TestLinkedInAlignment:
    """
    LinkedInJob.alignment_score carried the comment "set during align phase"
    while no such phase existed. Every LinkedIn job sat at 0 and the tab
    listed results in arrival order.
    """

    @pytest.fixture
    def li_jobs(self, db, test_user):
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_job_title = "IT Director"
        profile.industry = "IT Management"
        db.commit()

        rows = [
            LinkedInJob(
                user_id=test_user.id, linkedin_job_id="1",
                title="IT Director", company="BigCo",
                job_url="https://linkedin.com/jobs/view/1/", is_live=True,
            ),
            LinkedInJob(
                user_id=test_user.id, linkedin_job_id="2",
                title="Werkstudent Marketing", company="SmallCo",
                job_url="https://linkedin.com/jobs/view/2/", is_live=True,
            ),
        ]
        db.add_all(rows)
        db.commit()
        return rows

    def test_align_populates_alignment_score(self, db, test_user, li_jobs):
        from app.services.linkedin_browser import LinkedInBrowserService

        result = LinkedInBrowserService().align_jobs(db, test_user.id)
        assert result["scored"] == 2

        scores = [r.alignment_score for r in db.query(LinkedInJob).all()]
        assert any(s > 0 for s in scores), "alignment must actually score something"

    def test_target_role_outranks_unrelated_role(self, db, test_user, li_jobs):
        from app.services.linkedin_browser import LinkedInBrowserService

        LinkedInBrowserService().align_jobs(db, test_user.id)
        by_id = {r.linkedin_job_id: r for r in db.query(LinkedInJob).all()}
        assert by_id["1"].alignment_score > by_id["2"].alignment_score

    def test_get_jobs_returns_best_match_first(self, db, test_user, li_jobs):
        from app.services.linkedin_browser import LinkedInBrowserService

        svc = LinkedInBrowserService()
        svc.align_jobs(db, test_user.id)
        jobs = svc.get_jobs(db, test_user.id)["jobs"]

        scores = [j["alignment_score"] for j in jobs]
        assert scores == sorted(scores, reverse=True)

    def test_search_parameters_derive_country_from_profile(self, db, test_user):
        from app.services.linkedin_browser import LinkedInBrowserService

        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_location = "Germany"
        db.commit()

        _, _, country = LinkedInBrowserService()._search_parameters(db, test_user.id)
        assert country == "Germany", "LinkedIn country must not be pinned to Switzerland"


# ═══════════════════════════════════════════════════════════════════════════
# Routing
# ═══════════════════════════════════════════════════════════════════════════

class TestRouting:
    def test_no_duplicate_route_registrations(self):
        """
        POST /jobs/score was declared twice. FastAPI keeps the first, so the
        second was unreachable — and it called a method that does not exist.
        """
        import app.main as main_module

        seen = {}
        for route in main_module.app.routes:
            for method in getattr(route, "methods", []) or []:
                seen.setdefault((method, route.path), []).append(route.name)

        dupes = {k: v for k, v in seen.items() if len(v) > 1}
        assert not dupes, f"duplicate route registrations: {dupes}"


# ═══════════════════════════════════════════════════════════════════════════
# Alignment and eligibility are separate dimensions
# ═══════════════════════════════════════════════════════════════════════════

class TestScoreIsNotAnEligibilityGate:
    """
    `alignment_score = ... if eligible else 0` existed at FOUR call sites
    (align_jobs_to_user, score_jobs_for_user, the deep-check loop, the enrich
    worker) plus a fifth in LinkedIn alignment. Each one re-merged Stage 3 into
    Stage 4, so a stored 0 meant three different things — "we judged this a bad
    fit", "this is not a candidate", and "never scored" — with no way to tell
    them apart. 56 rows were forced to 0 this way and 679 more held 0 from
    never being scored at all.
    """

    def test_no_call_site_suppresses_the_score_for_ineligible_jobs(self):
        import inspect
        import agents.job_search_agent.job_finder_agent as agent_mod
        import app.services.job_tasks as tasks_mod
        import app.services.linkedin_browser as li_mod

        for mod in (agent_mod, tasks_mod, li_mod):
            src = inspect.getsource(mod)
            # Match the code, not the comments that explain its removal.
            for bad in ("if eligible else 0\n", "if ok else 0\n"):
                offending = [
                    line for line in src.splitlines()
                    if bad.strip() in line and not line.strip().startswith("#")
                ]
                assert not offending, (
                    f"{mod.__name__} suppresses the alignment score for "
                    f"ineligible rows: {offending}"
                )

    def test_the_scorer_can_never_return_zero(self):
        """
        0 is the sentinel for "not scored". The scorer floors at BASE_SCORE, so a
        real assessment cannot produce 0 — and must not, or NULL stops being the
        only way to say "unscored".
        """
        from app.config import HEURISTIC_WEIGHTS
        assert HEURISTIC_WEIGHTS["BASE_SCORE"] > 0

        # AST rather than text: the docstring deliberately says "do not add a
        # `return 0` path", and a grep would match its own instruction.
        import ast
        import inspect
        import textwrap
        from agents.job_search_agent.job_finder_agent import JobFinderAgent

        src = textwrap.dedent(inspect.getsource(JobFinderAgent._calculate_alignment_score))
        tree = ast.parse(src)
        zero_returns = [
            n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Return)
            and isinstance(n.value, ast.Constant)
            and n.value.value == 0
        ]
        assert not zero_returns, (
            f"the scorer must not have a zero-return path (lines {zero_returns})"
        )

    @pytest.mark.asyncio
    async def test_ineligible_job_still_receives_an_alignment_score(
        self, db, test_user, job_source
    ):
        """
        An ineligible job keeps its score. The eligibility verdict lives in
        `is_eligible` + `eligibility_reason`; zeroing the score adds nothing and
        destroys the information needed to spot an over-aggressive rule.
        """
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_job_title = "IT Director"
        db.commit()

        # "Creative Director" is positively excluded as an unrelated domain.
        ineligible = JobOpportunity(
            source_id=job_source.id, title="Creative Director", company="AdCo",
            description=FULL_BODY,
            application_url="https://example.com/creative", is_live=True,
            first_seen_at=datetime.utcnow(),
        )
        db.add(ineligible)
        db.commit()

        await JobFinderAgent(db).score_jobs_for_user(test_user.id)

        match = db.query(JobMatch).filter(
            JobMatch.job_opportunity_id == ineligible.id
        ).first()
        assert match is not None
        assert match.is_eligible is False
        assert match.eligibility_reason, "rejection must state a reason"
        assert match.alignment_score is not None, (
            "score must be computed even when the job is ineligible"
        )
        assert match.alignment_score > 0

    @pytest.mark.asyncio
    async def test_unscored_is_null_never_zero(self, db, test_user, job_source):
        """
        After scoring, no live job may hold 0 — the value that used to mean three
        incompatible things.
        """
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_job_title = "IT Director"
        db.commit()

        for i in range(3):
            db.add(JobOpportunity(
                source_id=job_source.id, title=f"Head of IT {i}", company="X",
                description=FULL_BODY,
                application_url=f"https://example.com/z{i}", is_live=True,
                first_seen_at=datetime.utcnow(),
            ))
        db.commit()

        await JobFinderAgent(db).score_jobs_for_user(test_user.id)

        zeros = db.query(JobMatch).filter(JobMatch.alignment_score == 0).count()
        assert zeros == 0, "0 is reserved as an impossible value; unscored is NULL"


# ═══════════════════════════════════════════════════════════════════════════
# AL1 — the alignment score must be about the job, and explainable
# ═══════════════════════════════════════════════════════════════════════════

class TestTitleMatchingActuallyFires:
    """
    Measured on 1,919 live jobs, the exact-phrase title match fired on **one**.
    `tier1` holds contiguous phrases like "IT Director", so "IT Infrastructure
    Director", "Director of IT" and "Chief Technology Officer" all missed — and
    the single most heavily weighted signal contributed nothing to the ranking.
    """

    def _profile(self, db, test_user, title="IT Director", location="Switzerland"):
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = title
        p.desired_location = location
        db.commit()
        return p

    @pytest.mark.parametrize("title", [
        "IT Infrastructure Director",
        "Director of IT",
        "Chief Technology Officer",
        "Head of Information Technology",
        "Head of Digital Transformation",
    ])
    def test_real_world_phrasings_of_the_target_role_match(self, db, test_user, title):
        agent = JobFinderAgent(db)
        p = self._profile(db, test_user)
        e = agent.explain_alignment_score(title, "", p)
        assert e["title_matched"], f"{title!r} should match an IT Director target"

    @pytest.mark.parametrize("title", [
        "Creative Director", "Marketing Director", "HR Director",
    ])
    def test_same_seniority_wrong_discipline_does_not_match(self, db, test_user, title):
        """
        S4.1. "Creative director" scored 98 against an IT Director target on the
        strength of the word "director" alone. Requiring the DISCIPLINE is what
        separates it from "IT Infrastructure Director".
        """
        agent = JobFinderAgent(db)
        p = self._profile(db, test_user)
        e = agent.explain_alignment_score(title, "", p)
        assert not e["title_matched"], f"{title!r} is not an IT role"

    def test_seniority_is_not_paid_for_twice(self, db, test_user):
        """
        A title matching the role already accounts for its level. Awarding the
        seniority bonus as well double-counts one fact.
        """
        agent = JobFinderAgent(db)
        p = self._profile(db, test_user)
        e = agent.explain_alignment_score("IT Infrastructure Director", "", p)
        assert "title_role" in e["components"]
        assert "seniority" not in e["components"]


class TestGenericOverlapCannotOutrankRelevance:
    def test_an_unrelated_role_cannot_reach_the_top(self, db, test_user):
        """
        Measured before this rule: "HR manager", "Junior communications manager"
        and "Strategy consultant" all scored 98 against an IT Director target.
        base (25) + location + skills + description (15+20+25) reaches exactly
        100, so the title was not NECESSARY to max out.
        """
        agent = JobFinderAgent(db)
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = "IT Director"
        p.desired_location = "Switzerland"
        db.commit()

        rich = ("Switzerland based role. " + "governance stakeholder migration "
                "infrastructure transformation " * 20)
        unrelated = agent.explain_alignment_score("HR Manager", rich, p)
        relevant = agent.explain_alignment_score("IT Infrastructure Director", rich, p)

        assert unrelated["score"] < relevant["score"], (
            "generic overlap must not tie with a genuine title match"
        )
        assert unrelated["corroboration_scaled"] is True

    def test_ordering_inside_the_no_title_band_is_preserved(self, db, test_user):
        """
        A flat ceiling was tried first and collapsed 1,150 jobs onto exactly 55,
        destroying every distinction between them. Scaling must keep them ordered.
        """
        agent = JobFinderAgent(db)
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = "IT Director"
        p.desired_location = "Switzerland"
        db.commit()

        thin = agent.explain_alignment_score("HR Manager", "A role.", p)
        thick = agent.explain_alignment_score(
            "HR Manager",
            "Switzerland. " + "governance stakeholder migration platform " * 20, p)
        assert thick["score"] > thin["score"], (
            "more corroboration must still rank higher within the band"
        )


class TestScoreIsExplainable:
    def test_the_explanation_and_the_score_are_one_implementation(self, db, test_user):
        """
        An explanation that can drift from the number it explains is worse than
        none, because it is trusted.
        """
        agent = JobFinderAgent(db)
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = "IT Director"
        db.commit()

        for title in ["IT Director", "Creative Director", "Nurse"]:
            e = agent.explain_alignment_score(title, "some text", p)
            assert agent._calculate_alignment_score(title, "some text", p) == e["score"]

    def test_every_contributing_component_is_named(self, db, test_user):
        agent = JobFinderAgent(db)
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = "IT Director"
        db.commit()

        e = agent.explain_alignment_score("IT Director", "", p)
        assert "base" in e["components"]
        assert sum(e["components"].values()) == e["raw"] or e["corroboration_scaled"]

    def test_location_reads_the_desired_location_not_the_home_address(self, db, test_user):
        """
        Location scored `profile.location`, a home postal address. The first
        comma-separated part of "Arisdörferstrasse 7, 4414 Füllinsdorf" is a
        street name, so the signal never fired for the one real profile.
        """
        agent = JobFinderAgent(db)
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = "IT Director"
        p.desired_location = "Zurich"
        p.location = "Arisdörferstrasse 7, 4414 Füllinsdorf"
        db.commit()

        e = agent.explain_alignment_score("IT Director", "Role based in Zurich", p)
        assert "location" in e["components"], (
            "the place the user wants to WORK is what should score"
        )


class TestAlignmentFetchesNothing:
    """REG-1. `LinkedInBrowserService.align_jobs()` called LinkedIn's guest API
    for up to 20 rows, retired any job that answered 404, skipped its scoring —
    and still returned `{"scored": len(rows)}`. Jobs were reported as scored
    with `alignment_score = NULL`, and a scoring stage was retiring jobs on a
    single HTTP response with none of Stage 2's guards.

    Exposed by accident: `TestLinkedInAlignment` uses fake job ids that 404 on
    the real API, so its jobs were retired mid-alignment and the suite went red.
    """

    @pytest.fixture
    def li_rows(self, db, test_user):
        rows = [
            LinkedInJob(user_id=test_user.id, linkedin_job_id=str(i),
                        title=t, company="Co", job_url=f"https://linkedin.com/jobs/view/{i}/",
                        is_live=True, description_snippet="")
            for i, t in ((11, "IT Director"), (12, "Head of IT"), (13, "Barista"))
        ]
        db.add_all(rows)
        db.commit()
        return rows

    def test_alignment_makes_no_network_call(self, db, test_user, li_rows, monkeypatch):
        from app.services.linkedin_browser import LinkedInBrowserService
        import requests

        def _boom(*a, **k):
            raise AssertionError("alignment made a network request")

        monkeypatch.setattr(requests, "get", _boom)
        monkeypatch.setattr(LinkedInBrowserService, "_inspect_guest_posting_fast", _boom)
        LinkedInBrowserService().align_jobs(db, test_user.id)

    def test_alignment_never_retires_a_job(self, db, test_user, li_rows, monkeypatch):
        """Retirement is Stage 2's job, with its guards. A re-rank run after a
        profile edit must not shrink the catalogue."""
        from app.services.linkedin_browser import LinkedInBrowserService

        monkeypatch.setattr(
            LinkedInBrowserService, "_inspect_guest_posting_fast",
            lambda self, jid: {"is_live": False, "closed_reason": "404", "description": None},
        )
        LinkedInBrowserService().align_jobs(db, test_user.id)
        assert all(r.is_live for r in db.query(LinkedInJob).all())

    def test_scored_count_matches_the_scores_actually_written(self, db, test_user, li_rows):
        from app.services.linkedin_browser import LinkedInBrowserService

        result = LinkedInBrowserService().align_jobs(db, test_user.id)
        written = [r.alignment_score for r in db.query(LinkedInJob).all()]
        assert result["scored"] == sum(s is not None for s in written)
        assert None not in written, "a live LinkedIn job was left unscored"
