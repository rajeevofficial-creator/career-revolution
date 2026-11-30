"""
Boilerplate removal — telling the posting apart from the page it arrived on.

Why this exists, measured on 2,583 live postings: the most common decision
keywords in the whole catalogue were `provider, discovered, cookie, switzerland,
opens, companies, consent, analytics, google, linkedin` — cookie banners and
navigation, ranked above anything about the actual roles. Every keyword built on
that text described the website.
"""

import pytest

from app.services import text_boilerplate as tb
from app.services.text_boilerplate import (
    build_line_frequency, strip_boilerplate, trim_consent_header,
)


#: Real postings are mostly body. Keeping the synthetic ones that way matters:
#: `MIN_KEEP_RATIO` correctly refuses to clean a posting whose banner is most of
#: its text, so a toy two-sentence posting exercises the guard rather than the
#: mechanism.
def _body(i: int) -> str:
    """Body text unique to each posting — otherwise the body IS the template."""
    return (f" You will own roadmap {i}, manage a team of {i + 3}, and report to "
            f"division {i}. Project {i} runs until Q{i % 4 + 1}. "
            f"Budget {i} is set annually. Region {i} covers {i * 2} sites. "
            f"Stakeholder group {i} meets weekly to review milestone {i}.") * 3


def _posting(body: str, boiler: str = "", i: int = 0) -> str:
    return (boiler + " " + body + _body(i)).strip()


BOILER = ("We use cookies to improve your experience. Modify cookie preferences "
          "reject all cookies accept all cookies. Skip to main content.")


class TestRepetitionIsTheDiscriminator:
    def test_a_line_repeated_across_postings_is_removed(self):
        # One site's banner inside a wider catalogue — the real shape. The
        # global pass deliberately ignores a line present on EVERY posting,
        # since that is likelier something the capture pipeline introduced than
        # any single site's template.
        corpus = [_posting(f"Your tasks include running project {i}.", BOILER, i)
                  for i in range(12)]
        corpus += [f"Unrelated posting {i} about logistics." for i in range(30)]
        freq, n = build_line_frequency(corpus)
        cleaned, removed = strip_boilerplate(corpus[0], freq, n)
        assert removed > 0
        assert "cookie" not in cleaned.lower()
        assert "project 0" in cleaned

    def test_a_line_unique_to_one_posting_is_kept(self):
        corpus = [_posting(f"Task {i}.", BOILER, i) for i in range(12)]
        corpus[0] += " You will own our Kubernetes migration."
        corpus += [f"Unrelated posting {i} about logistics." for i in range(30)]
        freq, n = build_line_frequency(corpus)
        cleaned, _ = strip_boilerplate(corpus[0], freq, n)
        assert "Kubernetes migration" in cleaned

    def test_two_postings_sharing_a_sentence_is_not_a_template(self):
        """A coincidence must not be treated as furniture — the floor exists
        because losing real job text is worse than keeping a banner."""
        corpus = ["We need a strong communicator.", "We need a strong communicator."]
        freq, n = build_line_frequency(corpus)
        cleaned, removed = strip_boilerplate(corpus[0], freq, n)
        assert removed == 0
        assert "communicator" in cleaned


class TestLengthIsNotTheDiscriminator:
    def test_a_long_repeated_block_is_still_removed(self):
        """
        A 240-character cap blocked the worst offenders in the catalogue: a
        1,259-character cookie-preferences block on 22 postings and a
        2,098-character category nav menu on 22 more.
        """
        # One genuinely long LINE — no sentence breaks inside it — so the
        # length cap is what is under test rather than sentence splitting.
        long_boiler = ("Cookie preferences, "
                       + ", ".join(["provider description enabled"] * 60) + ".")
        assert len(long_boiler) > 1500
        corpus = [long_boiler + f" Your mission is to lead team {i}." + _body(i)
                  for i in range(12)]
        corpus += [f"Unrelated posting {i} about logistics." for i in range(30)]
        freq, n = build_line_frequency(corpus)
        cleaned, removed = strip_boilerplate(corpus[0], freq, n)
        assert removed > 1000, "a long template must not be protected by its length"
        assert "lead team 0" in cleaned


class TestItRefusesToGutAPosting:
    def test_a_posting_that_is_mostly_shared_text_is_returned_untouched(self):
        """
        25 near-identical postings from one employer shared a 1,848-character
        body. Removing it would delete the posting. The description is the
        primary alignment signal, so a line wrongly dropped is a signal
        permanently lost — the guard refuses rather than gutting.
        """
        shared = "Leitung und Realisierung anspruchsvoller Projekte. " * 20
        corpus = [shared + f" Ort {i}." for i in range(12)]
        corpus += [f"Unrelated posting {i} about logistics." for i in range(30)]
        freq, n = build_line_frequency(corpus)
        cleaned, _removed = strip_boilerplate(corpus[0], freq, n)
        assert len(cleaned) >= len(corpus[0]) * tb.MIN_KEEP_RATIO
        assert "anspruchsvoller Projekte" in cleaned, (
            "the shared body is this posting's content; deleting it deletes the job"
        )


class TestPerSourcePass:
    def test_a_template_invisible_globally_is_caught_within_its_source(self):
        """
        "Discovered via Michael Page IT" is on 100% of that source's postings
        and 1.5% of the catalogue — below any usable global threshold. A
        template belongs to a website, so the comparison has to be too.
        """
        recruiter = [f"Role {i} in Zurich. Discovered via Michael Page IT."
                     for i in range(5)]
        other = [f"Unrelated posting {i} about warehousing." for i in range(200)]
        cat_freq, cat_n = build_line_frequency(recruiter + other)
        src_freq, src_n = build_line_frequency(recruiter)

        global_only, _ = strip_boilerplate(recruiter[0], cat_freq, cat_n)
        assert "Michael Page" in global_only, "the global pass cannot see this"

        both, _ = strip_boilerplate(recruiter[0], cat_freq, cat_n, src_freq, src_n)
        assert "Michael Page" not in both
        assert "Role 0" in both


class TestSentenceSplitting:
    def test_text_with_no_newlines_is_still_split(self):
        """
        Capture flattens a page: a 6,312-character Avolta posting contains zero
        newlines and zero double spaces. A newline-based splitter saw each whole
        posting as one unique line, removed 1.6% of the catalogue and changed no
        keyword at all.
        """
        flat = "First sentence here. Second sentence here. Third one."
        assert len(tb._lines(flat)) == 3

    def test_bullet_glyphs_separate_lines(self):
        assert len(tb._lines("Duties • lead the team • own the budget")) == 3


class TestConsentHeadTrim:
    def test_a_leading_banner_is_dropped_when_content_follows(self):
        text = ("We use cookies to give you the best experience on our site. "
                "Manage cookies. Your tasks: lead the infrastructure team and "
                "own the roadmap for the coming year across all our regions.")
        assert "cookies" not in trim_consent_header(text).lower()
        assert "infrastructure team" in trim_consent_header(text)

    def test_a_posting_that_merely_mentions_cookies_keeps_every_word(self):
        text = "You will build our consent platform. We use cookies responsibly."
        assert trim_consent_header(text) == text

    def test_a_trim_that_would_gut_the_posting_is_refused(self):
        text = "We use cookies. " * 40 + "Your tasks: x"
        assert trim_consent_header(text) == text


class TestNoCorpus:
    def test_without_statistics_only_the_head_trim_runs(self):
        cleaned, removed = strip_boilerplate("Some posting text here.")
        assert cleaned == "Some posting text here."
        assert removed == 0

    def test_empty_input(self):
        assert strip_boilerplate(None) == ("", 0)
        assert strip_boilerplate("") == ("", 0)
