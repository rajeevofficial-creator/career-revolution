"""
Structure extracted from a captured posting body (EX1).

Every test here pins a measured defect or a false positive that a naive version
produced on real Swiss postings. The headline number this work exists to fix:
`salary_range` populated on **0 of 2,583** live jobs while 85% of them held a
real posting body, and `work_mode` on 2.7% for the same reason — the attributes
were derived from the listing teaser in Stage 1 and never re-read once Stage 1b
fetched the real text.
"""

import pytest

from app.services.job_structure import extract_salary


class TestSalaryRanges:
    def test_swiss_apostrophe_thousands(self):
        """`120'000` is how Switzerland writes it, and the first market."""
        assert extract_salary(
            "Salary: CHF 120'000 - 140'000 per year"
        ) == "CHF 120'000 - 140'000"

    def test_german_dot_thousands(self):
        assert extract_salary(
            "Jahresgehalt: EUR 90.000 bis 110.000"
        ) == "EUR 90'000 - 110'000"

    def test_english_comma_thousands(self):
        assert extract_salary(
            "Compensation: USD 150,000 to 180,000 per annum"
        ) == "USD 150'000 - 180'000"

    def test_k_notation(self):
        assert extract_salary("Base salary 90k – 110k GBP") == "GBP 90'000 - 110'000"

    def test_currency_after_the_range(self):
        assert extract_salary(
            "We offer 130'000 - 150'000 CHF annual salary"
        ) == "CHF 130'000 - 150'000"

    def test_a_single_figure_with_a_currency_and_a_salary_word(self):
        assert extract_salary("Annual salary of CHF 130'000") == "CHF 130'000"


class TestFalsePositives:
    """
    A wrong salary is worse than none: the user filters on it and never sees
    what it hid. Each of these produced a bogus salary before its guard existed.
    """

    def test_headcount_is_not_pay_even_beside_a_salary_word(self):
        """
        The disqualifier has to beat the context word, not merely act when no
        context word is present — real postings put "competitive salary" a
        sentence away from the headcount boilerplate.
        """
        assert extract_salary(
            "We offer a competitive salary. Our group employs 5,000 - 6,000 "
            "employees worldwide."
        ) is None

    def test_revenue_is_not_pay(self):
        assert extract_salary(
            "The group reported annual revenue of CHF 480,000 per site in 2024"
        ) is None

    def test_a_company_statistic_too_large_to_be_a_wage_is_ignored(self):
        assert extract_salary(
            "Our annual salary bill across the group is CHF 24,000,000"
        ) is None

    def test_a_founding_year_is_not_pay(self):
        assert extract_salary("Founded in 1998, salary competitive") is None

    def test_two_bare_numbers_are_not_a_range(self):
        """
        No currency and no salary word anywhere near them. A posting is full of
        numbers and only a few are money; without this guard the first pair of
        four-digit figures on the page becomes the advertised pay.
        """
        assert extract_salary(
            "The successful candidate will manage 1200 to 1800 accounts "
            "across the region."
        ) is None

    def test_a_bare_figure_without_a_salary_word_is_ignored(self):
        assert extract_salary("Our office at CHF 5000 Building, Zurich") is None

    def test_a_reversed_range_is_ignored(self):
        assert extract_salary("Salary CHF 140'000 - 120'000") is None

    def test_silence_is_the_common_and_honest_answer(self):
        """
        Most Swiss postings state no salary. None must stay distinguishable
        from "we never looked" — the Inspect view renders the difference.
        """
        assert extract_salary(
            "We are looking for an IT Director to lead our infrastructure team."
        ) is None

    def test_empty_input(self):
        assert extract_salary(None) is None
        assert extract_salary("") is None


class TestCaptureRederivesAttributes:
    """
    The root cause of `work_mode` at 2.7%: Stage 1b fetched the body and threw
    the attributes away. These pin the fix at the level of the rule, since the
    capture loop itself needs the network.
    """

    def test_a_body_states_what_a_teaser_cannot(self, db):
        from agents.job_search_agent.job_finder_agent import JobFinderAgent

        agent = JobFinderAgent(db)
        teaser = agent._detect_job_metadata("IT Director", "Great role in Basel.")
        assert teaser["work_mode"] is None, "a teaser carries no work mode"

        body = agent._detect_job_metadata(
            "IT Director",
            "This is a permanent position with hybrid working from our Basel office.",
        )
        assert body["work_mode"] == "Hybrid"
        assert body["job_type"] == "Permanent"

    def test_capture_fills_only_and_never_clears(self, db, job_opportunity):
        """
        A body that does not mention remote work is not evidence the role is
        not remote. Clearing a known value on re-derivation would delete real
        information (§5 invariant 2).
        """
        from agents.job_search_agent.job_finder_agent import JobFinderAgent

        agent = JobFinderAgent(db)
        job_opportunity.work_mode = "Remote"
        meta = agent._detect_job_metadata(
            job_opportunity.title or "", "A description that mentions nothing."
        )
        assert meta["work_mode"] is None

        for field in ("job_type", "work_mode", "experience_level"):
            if getattr(job_opportunity, field) is None and meta[field] is not None:
                setattr(job_opportunity, field, meta[field])

        assert job_opportunity.work_mode == "Remote"

class TestDefectsFoundOnRealPostings:
    """
    A first pass over 2,979 stored postings produced 301 salaries, and eyeballing
    them exposed four wrong ones. Each is pinned here.
    """

    def test_a_date_is_not_a_salary(self):
        """`Added 24/07/2026` was stored as `EUR 2'026`."""
        assert extract_salary(
            "Added 24/07/2026 — competitive salary in EUR, discussed at interview."
        ) is None

    def test_a_us_decimal_range_is_read_whole(self):
        """
        `$198,800.0 - $345,400.0` stopped at the decimal, so the low figure was
        stored alone and the role looked to pay half what it does.
        """
        assert extract_salary(
            "Compensation $198,800.0 - $345,400.0 annual salary"
        ) == "USD 198'800 - 345'400"

    def test_a_range_without_a_currency_is_refused(self):
        """
        22 rows read `90'000 - 100'000` with no unit — and all of them came
        from a "similar jobs" sidebar, so three unrelated postings were given
        the same figure. An unlabelled number is not an answer.
        """
        assert extract_salary(
            "Zurich 90'000 - 100'000 Lohn, pro Jahr, Vollzeit"
        ) is None

    def test_a_monthly_figure_is_labelled_as_monthly(self):
        """
        A monthly 2,200 sitting in the same column as an annual 120,000 is not
        comparable, and the user filters on that column.
        """
        assert extract_salary(
            "Compensation: from EUR 2200 - monthly salary"
        ) == "EUR 2'200 / month"

    def test_a_day_rate_is_labelled(self):
        assert extract_salary(
            "Contract role, day rate up to CHF 1200 per day"
        ) == "CHF 1'200 / day"

    def test_a_monthly_bonus_does_not_make_an_annual_salary_monthly(self):
        """
        `$65k - $75K base salary plus monthly bonus potential` was stored as
        "/ month", making a six-figure US role look like a wage.
        """
        assert extract_salary(
            "What We Offer: $65k - $75K base salary plus monthly bonus potential"
        ) == "USD 65'000 - 75'000"

    def test_a_currency_between_the_figures_still_reads_as_a_range(self):
        """
        `between 132 000 CHF and 198 000 CHF` is how a Swiss posting writes it.
        The currency sits before the separator, the range failed to match, and
        the low figure was stored alone — halving the advertised offer.
        """
        assert extract_salary(
            "For Switzerland, the base salary range for this position is "
            "between 132 000 CHF and 198 000 CHF for a full-time role."
        ) == "CHF 132'000 - 198'000"

    def test_a_referral_bounty_is_not_the_salary(self):
        """
        `earn up to GBP 1,500 for referring them` was stored as the pay for a
        bar job, because "wage" appeared elsewhere in the same benefits block.
        """
        assert extract_salary(
            "You could earn up to GBP 1,500 for referring them! "
            "Wagestream - access your wage before payday."
        ) is None

