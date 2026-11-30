"""
Stage 1c refinement — filling blanks without inventing facts.

The defect these tests exist to prevent is documented and expensive: the
attribute detector used to default to Permanent / Hybrid / Mid-Senior whenever
the text was silent, and **791 of 800 rows came out "Hybrid"** — invented values
the UI then filtered on as facts. Refusing to fill anything is the opposite
failure: a user filtering for permanent roles saw 29% of the catalogue.

The resolution is provenance. Every derived value records whether the posting
stated it, whether we inferred it from other evidence in the same posting, or
whether it is a market default with no evidence at all — and only the first two
may ever narrow a result set.
"""

import json

import pytest

from app.services import job_refinement as jr
from app.services.job_refinement import (
    ASSUMED, FILTERABLE, INFERRED, OBSERVED,
    apply_refinement, build_document_frequency, city_in, contract_type,
    decision_keywords, level_from_salary, level_from_years, refine,
    term_frequencies, workload, years_required,
)


class TestProvenanceIsLoadBearing:
    def test_an_assumption_is_never_filterable(self):
        """
        The single rule the whole design rests on. If `assumed` ever becomes
        filterable, the 791-Hybrid defect is back: a value we invented starts
        hiding jobs that do not match it.
        """
        assert ASSUMED not in FILTERABLE
        assert OBSERVED in FILTERABLE and INFERRED in FILTERABLE

    def test_a_market_default_is_recorded_as_assumed_not_observed(self):
        r = refine("IT Manager", "A role in our team.", market_defaults=True)
        assert r.values["job_type"] == "Permanent"
        assert r.provenance["job_type"] == ASSUMED
        assert not r.filterable("job_type")

    def test_evidence_outranks_an_assumption(self):
        r = refine("IT Manager", "This is a fixed-term contract.", market_defaults=True)
        assert r.values["job_type"] == "Contract"
        assert r.provenance["job_type"] == OBSERVED
        assert r.filterable("job_type")

    def test_no_defaults_are_written_when_they_are_switched_off(self):
        r = refine("IT Manager", "A role in our team.", market_defaults=False)
        assert "job_type" not in r.values
        assert "employment_type" not in r.values

    def test_a_weaker_route_cannot_overwrite_a_stronger_one(self):
        """
        Salary is the weakest seniority route. It must not displace what the
        title said, or a well-paid junior posting would be relabelled Director.
        """
        r = jr.Refinement()
        r.set("experience_level", "Associate", OBSERVED, "title")
        r.set("experience_level", "Director", INFERRED, "salary")
        assert r.values["experience_level"] == "Associate"


class TestSeniorityRoutes:
    def test_years_of_experience_is_read_from_the_lowest_of_a_range(self):
        """
        "5-8 years" is a threshold of 5, not 8. Reading the top would move a
        role up a band on the employer's wish list rather than its requirement.
        """
        assert years_required("We need 5-8 years of experience")[0] == 5

    def test_german_word_order_is_a_first_class_input(self):
        assert years_required("Mindestens 7 Jahre Berufserfahrung")[0] == 7

    def test_a_company_age_is_not_an_experience_requirement(self):
        """
        Two separate failures in one line. `\d{1,2}` matched "12" inside "120",
        and "years ago ... experience" is the employer's history, not the
        role's requirement — it scans as a perfect match otherwise.
        """
        assert years_required("Founded 120 years ago, we bring experience") is None
        assert years_required("Celebrating 50 years of experience") is None

    def test_a_companys_own_experience_is_not_the_roles_requirement(self):
        """
        The case only the sentence check catches. "120" is rejected by the
        digit guard and "50 years" by the 30-year ceiling, so both of those
        pass even with this rule deleted — this one does not.
        """
        assert years_required(
            "We have 15 years of experience serving clients, founded in 2010."
        ) is None

    def test_a_real_requirement_beside_company_history_is_still_found(self):
        assert years_required(
            "Founded 120 years ago. The role needs 6 years of experience."
        )[0] == 6

    def test_years_map_to_coarse_bands(self):
        assert level_from_years(1) == "Associate"
        assert level_from_years(5) == "Mid-Senior Level"
        assert level_from_years(12) == "Director"

    def test_salary_only_ever_infers_upward(self):
        """
        A low figure says nothing — it may be part-time, another market, or a
        monthly amount. Inferring "junior" from it would be a guess dressed as
        evidence.
        """
        assert level_from_salary("CHF 60'000 - 70'000") is None
        assert level_from_salary("CHF 160'000") == "Mid-Senior Level"
        assert level_from_salary("CHF 210'000 - 260'000") == "Director"

    def test_a_monthly_figure_is_not_used_for_seniority(self):
        assert level_from_salary("EUR 2'200 / month") is None


class TestWorkload:
    def test_a_swiss_pensum_range_keeps_both_ends(self):
        """
        In "80-100%" only the second figure carries the sign. A single-figure
        pattern matched "100%" and reported the role as though the employer had
        never offered the 80% option.
        """
        kind, pct, _ = workload("pensum: 80-100%")
        assert (kind, pct) == ("Full-time", "80-100%")

    def test_the_top_of_the_band_decides_the_type(self):
        """
        An 80-100% role can be done full-time. Calling it part-time would hide
        it from anyone filtering for full-time work.
        """
        assert workload("80-100%")[0] == "Full-time"
        assert workload("40-60%")[0] == "Part-time"

    def test_workload_is_a_different_axis_from_contract_type(self):
        """
        These were conflated. A Pensum says nothing about permanent vs contract,
        and a contract type says nothing about hours.
        """
        r = refine("Analyst", "Pensum 60%. This is a fixed-term contract.")
        assert r.values["employment_type"] == "Part-time"
        assert r.values["job_type"] == "Contract"


class TestCity:
    def test_a_city_is_recovered_from_the_body(self):
        """
        88% of jobs are located "Switzerland" — the crawl-country fallback,
        which cannot distinguish Basel from Geneva, a two-hour difference.
        """
        assert city_in("our offices in basel and zug", "Switzerland")[0] == "Basel"

    def test_the_longest_name_wins(self):
        assert city_in("based in st. gallen", "Switzerland")[0] == "St. Gallen"

    def test_the_search_is_scoped_to_the_crawled_country(self):
        """Scoping is what stops a Swiss "Bern" matching a US "Berne, Indiana"."""
        assert city_in("dubai marina office", "UAE")[0] == "Dubai"
        assert city_in("dubai marina office", "Switzerland") is None

    def test_partial_words_do_not_match(self):
        assert city_in("we work in bernburg, germany", "Switzerland") is None


class TestDecisionKeywords:
    def test_corpus_common_words_are_dropped(self):
        """
        Without the corpus half, frequency alone returned "their", "through",
        "einem" and "sowie" — words on every posting, which separate nothing.
        A document-frequency cut removes them in every language at once, which
        a hand-written stopword list could never keep up with.
        """
        corpus = ["we are a great team working together in a great environment"] * 40
        corpus.append("kubernetes migration with kubernetes and terraform")
        df, n = build_document_frequency(corpus)
        kws = decision_keywords(corpus[-1], df=df, n_docs=n)
        assert "kubernetes" in kws
        assert "working" not in kws and "together" not in kws

    def test_boilerplate_common_to_half_the_corpus_is_cut(self):
        """
        The document-share cut, isolated. Negative IDF already buries a word
        present in *almost every* posting, so the earlier test passed with the
        cut deleted. A term on half the corpus keeps a positive weight and, in
        a short posting with few candidates, still reaches the list.
        """
        boiler = "wir bieten dir eine spannende herausforderung im team"
        corpus = [boiler] * 50 + ["nichts davon hier drin"] * 50
        target = boiler + " kubernetes"
        corpus.append(target)
        df, n = build_document_frequency(corpus)
        kws = decision_keywords(target, df=df, n_docs=n, limit=20)
        assert "kubernetes" in kws
        assert "herausforderung" not in kws, (
            "a term on half the corpus describes the market, not this job"
        )

    def test_acronyms_keep_their_casing_and_outrank_prose(self):
        kws = decision_keywords("ITIL ITIL governance governance ServiceNow ServiceNow")
        assert "ITIL" in kws and "ServiceNow" in kws

    def test_a_term_said_once_is_not_a_keyword_without_corpus_stats(self):
        assert decision_keywords("a single mention of terraform here") == []

    def test_empty_input(self):
        assert decision_keywords("") == []
        assert term_frequencies("") == {}


class TestApplyRefinement:
    def test_an_assumption_never_replaces_an_existing_value(self, db, job_opportunity):
        job_opportunity.job_type = "Contract"
        r = jr.Refinement()
        r.set("job_type", "Permanent", ASSUMED, "market default")
        apply_refinement(job_opportunity, r)
        assert job_opportunity.job_type == "Contract"

    def test_better_evidence_upgrades_an_assumption(self, db, job_opportunity):
        """
        Re-running with an improved parser must be able to replace a market
        default with a fact — that is the point of refinement being re-runnable.
        """
        job_opportunity.job_type = "Permanent"
        job_opportunity.field_provenance = json.dumps({"job_type": ASSUMED})
        r = jr.Refinement()
        r.set("job_type", "Contract", OBSERVED, "fixed-term")
        apply_refinement(job_opportunity, r)
        assert job_opportunity.job_type == "Contract"
        assert json.loads(job_opportunity.field_provenance)["job_type"] == OBSERVED

    def test_a_value_from_before_provenance_tracking_is_labelled_observed(
            self, db, job_opportunity):
        """
        745 jobs held a job_type written before this column existed. Every
        writer of these columns sets them only on a positive keyword hit, so
        the value is an observation — but unlabelled it renders as "we do not
        know how we know this", and the filter cannot reason about it.
        """
        job_opportunity.job_type = "Contract"
        job_opportunity.field_provenance = None
        r = jr.Refinement()
        r.set("job_type", "Permanent", ASSUMED, "market default")
        apply_refinement(job_opportunity, r)
        assert job_opportunity.job_type == "Contract", "the value must not change"
        assert json.loads(job_opportunity.field_provenance)["job_type"] == OBSERVED

    def test_provenance_is_persisted_for_every_field_written(self, db, job_opportunity):
        job_opportunity.job_type = None
        job_opportunity.experience_level = None
        r = refine("IT Director", "8+ years of experience required. Based in Basel.")
        apply_refinement(job_opportunity, r)
        prov = json.loads(job_opportunity.field_provenance)
        for name in r.values:
            assert name in prov, f"{name} was written with no provenance recorded"

    def test_keywords_do_not_land_in_skills_required(self, db, job_opportunity):
        """
        `skills_required` means "skills this job requires", which is a semantic
        judgement nobody has made. Putting generic keywords there would mislabel
        them as skills — one field, one owner.
        """
        job_opportunity.skills_required = None
        r = jr.Refinement()
        r.set("keywords", ["ITIL", "SAP"], OBSERVED, "")
        apply_refinement(job_opportunity, r)
        assert job_opportunity.skills_required is None
        assert json.loads(job_opportunity.decision_keywords) == ["ITIL", "SAP"]


class TestSourceIntegrity:
    def test_no_control_characters_survive_in_the_source(self):
        """
        A guard against a bug that has now shipped twice in this codebase: a
        `\\b` written through a shell heredoc becomes a literal 0x08 backspace,
        which is invisible in an editor, invisible in grep, and turns a word
        boundary into a character that never matches. The first time, a date
        pattern silently matched nothing; the second, this module's keyword
        extractor returned an empty dict for every input.
        """
        import inspect
        src = inspect.getsource(jr)
        bad = {c for c in src if ord(c) < 32 and c not in "\n\t"}
        assert not bad, f"control characters in source: {[hex(ord(c)) for c in bad]}"


class TestAssumptionsNeverNarrowResults:
    """
    The end-to-end consequence, and the reason the provenance column exists.

    Refinement fills 1,805 of 2,583 silent postings with "Permanent" so the UI
    can show a best guess instead of a blank. If the search filter treats those
    as facts, asking for Contract roles drops the result set from 2,037 to 245 —
    1,792 jobs hidden behind a value nobody observed. Measured on the real
    catalogue before the filter was made assumption-tolerant.
    """

    def _jobs(self, db, job_source):
        from app.models.database import JobOpportunity
        rows = []
        for i, (jt, how) in enumerate([
            ("Permanent", ASSUMED),     # silent posting, market default
            ("Permanent", OBSERVED),    # the posting says permanent
            ("Contract", OBSERVED),     # the posting says contract
            (None, None),               # nothing derived at all
        ]):
            j = JobOpportunity(
                user_id=None, source_id=job_source.id, title=f"Role {i}",
                company="X", application_url=f"https://x.test/{i}",
                is_live=True, job_type=jt,
                field_provenance=json.dumps({"job_type": how}) if how else None,
            )
            db.add(j)
            rows.append(j)
        db.commit()
        return rows

    def test_an_assumed_value_does_not_hide_a_job(self, db, job_source):
        from sqlalchemy import func, or_
        from app.models.database import JobOpportunity

        self._jobs(db, job_source)

        def not_asserted(col, name):
            return or_(
                col.is_(None),
                func.json_extract(
                    JobOpportunity.field_provenance, f"$.{name}") == ASSUMED,
            )

        got = db.query(JobOpportunity).filter(or_(
            JobOpportunity.job_type.in_(["Contract"]),
            not_asserted(JobOpportunity.job_type, "job_type"),
        )).all()
        titles = {j.title for j in got}

        assert "Role 2" in titles, "the observed Contract role must be included"
        assert "Role 0" in titles, "an ASSUMED Permanent must not hide a job"
        assert "Role 3" in titles, "an unclassified job must not be hidden"
        assert "Role 1" not in titles, (
            "a job the posting positively states is Permanent should be excluded"
        )

