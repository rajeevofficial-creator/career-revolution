"""
Source rediscovery (JS1.7) — find where a job listing moved, and PROPOSE it.

38 of 231 active sources return HTTP 404, the single largest failure mode. The
sites are alive — every root returns 200 — so the path moved and the source did
not die. Repairing a URL is cheaper than writing a scraper for a page that
relocated.

The load-bearing constraint, and the one most of these tests defend: **nothing
here may change `JobSource.url`.** Rediscovery is inference over a site's
navigation, and inference applied silently to a shared registry turns a
diagnosable dead source into an invisible one.
"""

from datetime import datetime
from unittest.mock import patch

import pytest

from app.models.database import JobSource
from app.services import source_rediscovery as sr


def _source(db, url="https://x.test/old-jobs", country="Switzerland",
            diagnosis="http_404", level="unreachable"):
    s = JobSource(name="S", url=url, source_type="standard_portal",
                  country=country, is_active=True, maturity_level=level,
                  diagnosis=diagnosis, created_at=datetime.utcnow())
    db.add(s)
    db.commit()
    return s


def _html(job_links=0, careers_links=(), text=""):
    parts = [f'<a href="/jobs/{i}">Job {i}</a>' for i in range(job_links)]
    parts += [f'<a href="{href}">{label}</a>' for href, label in careers_links]
    return "<html><body>" + "".join(parts) + text + "</body></html>"


class _Resp:
    def __init__(self, url, status=200, text=""):
        self.url, self.status_code, self.text = url, status, text


# ── Pure signal helpers ──────────────────────────────────────────────────────

class TestSignals:
    def test_job_links_are_counted_distinctly(self):
        html = '<a href="/jobs/1">a</a><a href="/jobs/1">a</a><a href="/jobs/2">b</a>'
        assert sr.count_job_links(html, "https://x.test/") == 2

    def test_a_listing_shaped_path_is_recognised(self):
        """
        The strongest cheap signal. Hays' real page is /jobsuche/... while
        /hayscareer is advice content — and without this the advice page
        outranked the job search.
        """
        assert sr.has_path_signal("https://www.hays.ch/jobsuche/stellenangebote-jobs")
        assert sr.has_path_signal("https://x.test/en/job-search")
        assert not sr.has_path_signal("https://www.hays.ch/hayscareer")

    def test_a_result_count_signals_a_listing_even_with_no_static_links(self):
        """
        A JS-rendered listing exposes almost no links to a static fetch. Judged
        on link count alone the correct replacement would be rejected.
        """
        assert sr.has_listing_signal("<p>1,284 Stellen gefunden</p>")
        assert sr.has_listing_signal("<p>42 jobs</p>")
        assert not sr.has_listing_signal("<p>About our company</p>")

    def test_country_hints_are_data_not_logic(self):
        assert sr.has_country_hint("https://x.test/en-ch/jobs", "Switzerland")
        assert sr.has_country_hint("https://x.test/ae/careers", "UAE")
        assert not sr.has_country_hint("https://x.test/jobs", "Switzerland")
        assert not sr.has_country_hint("https://x.test/en-ch/jobs", None)

    def test_fragments_are_stripped(self):
        """
        A fragment is the same document, so `/#collapse_Jobs` is not a different
        candidate from `/` — proposing it hands the operator a URL that changes
        nothing.
        """
        assert sr.strip_fragment("https://x.test/#collapse_Jobs") == "https://x.test/"

    def test_offsite_careers_links_are_ignored(self):
        """An off-site "jobs" link is usually an aggregator ad, not this employer."""
        html = _html(careers_links=[("https://other.test/jobs", "Jobs"),
                                    ("/careers", "Careers")])
        links = sr.extract_careers_links(html, "https://x.test/")
        assert all("x.test" in l for l in links)


# ── Ranking ──────────────────────────────────────────────────────────────────

class TestCandidateRanking:
    def test_more_job_links_wins(self):
        a = sr.Candidate(url="https://x.test/a", job_links=40)
        b = sr.Candidate(url="https://x.test/b", job_links=3)
        assert a.score > b.score

    def test_a_listing_path_beats_a_careers_landing_page(self):
        """The Hays case: /jobsuche/... must outrank /hayscareer."""
        real = sr.Candidate(url="https://x.test/jobsuche", job_links=3,
                            path_signal=True, country_hint=True)
        advice = sr.Candidate(url="https://x.test/career", job_links=2,
                              country_hint=True)
        assert real.score > advice.score

    def test_a_country_hint_breaks_a_tie_but_does_not_override_evidence(self):
        thin_local = sr.Candidate(url="https://x.test/ch/jobs", job_links=2,
                                  country_hint=True)
        rich_global = sr.Candidate(url="https://x.test/jobs", job_links=40)
        assert rich_global.score > thin_local.score, (
            "a country hint must not promote a thin page over a rich one"
        )

    def test_a_marketing_page_with_one_link_is_not_proposable(self):
        assert not sr.Candidate(url="https://x.test/about", job_links=1).is_proposable

    def test_a_js_listing_with_few_links_is_proposable(self):
        c = sr.Candidate(url="https://x.test/jobsuche", job_links=1,
                         listing_signal=True)
        assert c.is_proposable


# ── Discovery ────────────────────────────────────────────────────────────────

class TestDiscovery:
    def test_a_redirect_from_the_dead_url_is_used(self):
        def _get(url, **kw):
            if "old-jobs" in url:
                return _Resp("https://x.test/new-jobs", 200, _html(job_links=8))
            return _Resp(url, 200, _html())

        with patch.object(sr.requests, "get", side_effect=_get):
            cands = sr.discover_candidates("https://x.test/old-jobs", "Switzerland")

        assert cands and cands[0].url == "https://x.test/new-jobs"
        assert cands[0].how == "redirect"

    def test_careers_links_in_the_root_navigation_are_followed(self):
        def _get(url, **kw):
            if url.rstrip("/") == "https://x.test":
                return _Resp(url, 200,
                             _html(careers_links=[("/stellenangebote", "Karriere")]))
            if "stellenangebote" in url:
                return _Resp(url, 200, _html(job_links=12))
            return _Resp(url, 404, "")

        with patch.object(sr.requests, "get", side_effect=_get):
            cands = sr.discover_candidates("https://x.test/dead", "Switzerland")

        assert any("stellenangebote" in c.url for c in cands)

    def test_the_same_final_url_is_not_proposed_twice(self):
        """
        Several navigation links commonly redirect to the same page. An earlier
        version deduped the final URL against the set of REQUESTED urls, which
        rejected every candidate that did not redirect — it matched its own
        request — and discovery silently returned nothing.
        """
        def _get(url, **kw):
            if url.rstrip("/") == "https://x.test":
                return _Resp(url, 200, _html(careers_links=[
                    ("/a", "Jobs"), ("/b", "Careers")]))
            if url.endswith(("/a", "/b")):
                return _Resp("https://x.test/jobs", 200, _html(job_links=9))
            return _Resp(url, 404, "")

        with patch.object(sr.requests, "get", side_effect=_get):
            cands = sr.discover_candidates("https://x.test/dead", "Switzerland")

        urls = [c.url for c in cands]
        assert len(urls) == len(set(urls)), f"duplicate candidates: {urls}"
        assert len(cands) >= 1, "dedup must not reject everything"

    def test_probing_is_bounded(self):
        """One broken source must not turn into a crawl of a whole site."""
        calls = []

        def _get(url, **kw):
            calls.append(url)
            return _Resp(url, 404, "")

        with patch.object(sr.requests, "get", side_effect=_get):
            sr.discover_candidates("https://x.test/dead", "Switzerland",
                                   max_probes=6)

        assert len(calls) <= 8, f"{len(calls)} requests for one source"

    def test_a_site_that_is_entirely_dead_yields_nothing(self):
        with patch.object(sr.requests, "get",
                          side_effect=sr.requests.ConnectionError("boom")):
            assert sr.discover_candidates("https://x.test/dead") == []


# ── Propose, never rewrite ───────────────────────────────────────────────────

class TestProposalsAreNeverApplied:
    def test_a_proposal_does_not_touch_the_source_url(self, db):
        """
        THE constraint. A wrong guess overwriting a working URL converts a
        diagnosable dead source into an invisible one.
        """
        s = _source(db)
        original = s.url

        with patch.object(sr, "discover_candidates", return_value=[
            sr.Candidate(url="https://x.test/new", job_links=20, how="nav_link")
        ]):
            out = sr.propose_replacement(db, s)

        assert out["proposed"] is True
        assert s.url == original, "propose must never rewrite"
        assert s.proposed_url == "https://x.test/new"
        assert s.proposal_evidence

    def test_a_weak_candidate_is_not_proposed(self, db):
        s = _source(db)
        with patch.object(sr, "discover_candidates", return_value=[
            sr.Candidate(url="https://x.test/about", job_links=1)
        ]):
            out = sr.propose_replacement(db, s)

        assert out["proposed"] is False
        assert s.proposed_url is None
        assert "No replacement found" in (s.proposal_evidence or "")

    def test_accepting_applies_the_url_and_keeps_the_old_one(self, db):
        s = _source(db)
        s.proposed_url = "https://x.test/new"
        db.commit()

        out = sr.accept_proposal(db, s)

        assert out["ok"] is True
        assert s.url == "https://x.test/new"
        assert "https://x.test/old-jobs" in (s.validation_notes or ""), (
            "an accepted-in-error repair must be undoable by hand"
        )
        assert s.proposed_url is None

    def test_accepting_does_not_make_a_source_qualified(self, db):
        """
        A corrected URL is not evidence it produces anything. Only yield may set
        `qualified` — the next validation run decides.
        """
        s = _source(db, level="unreachable")
        s.proposed_url = "https://x.test/new"
        db.commit()

        sr.accept_proposal(db, s)

        assert s.maturity_level == "new"
        assert s.diagnosis is None
        assert s.validation_failures == 0

    def test_accepting_with_no_proposal_is_refused(self, db):
        s = _source(db)
        out = sr.accept_proposal(db, s)
        assert out["ok"] is False

    def test_rejecting_clears_the_proposal_and_leaves_the_source(self, db):
        s = _source(db)
        s.proposed_url = "https://x.test/wrong"
        db.commit()
        original = s.url

        sr.reject_proposal(db, s)

        assert s.proposed_url is None
        assert s.url == original


# ── Sweep ────────────────────────────────────────────────────────────────────

class TestSweepScope:
    @pytest.mark.asyncio
    async def test_only_url_shaped_failures_are_rediscovered(self, db):
        """
        A `blocked` source does not need a new URL — it needs different headers.
        Proposing one would be noise.
        """
        _source(db, url="https://a.test/x", diagnosis="http_404")
        _source(db, url="https://b.test/x", diagnosis="blocked")
        _source(db, url="https://c.test/x", diagnosis="no_yield")

        with patch.object(sr, "propose_replacement",
                          return_value={"proposed": False}) as prop:
            out = await sr.rediscover_dead_sources(db)

        assert out["checked"] == 1, "only the 404 should be rediscovered"
        assert prop.call_count == 1

    @pytest.mark.asyncio
    async def test_the_sweep_is_country_scoped(self, db):
        _source(db, url="https://ch.test/x", country="Switzerland")
        _source(db, url="https://ae.test/x", country="UAE")

        with patch.object(sr, "propose_replacement",
                          return_value={"proposed": False}):
            out = await sr.rediscover_dead_sources(db, country="UAE")

        assert out["checked"] == 1
        assert out["country"] == "UAE"

    @pytest.mark.asyncio
    async def test_one_failing_source_does_not_abort_the_sweep(self, db):
        _source(db, url="https://a.test/x")
        _source(db, url="https://b.test/x")

        calls = {"n": 0}

        def _flaky(db_, source, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return {"proposed": False}

        with patch.object(sr, "propose_replacement", side_effect=_flaky):
            out = await sr.rediscover_dead_sources(db)

        assert out["checked"] == 2, "a single failure must not end the run"

    def test_pending_proposals_lists_what_awaits_a_decision(self, db):
        s = _source(db)
        s.proposed_url = "https://x.test/new"
        s.proposal_evidence = "20 job links"
        db.commit()

        pend = sr.pending_proposals(db)
        assert len(pend) == 1
        assert pend[0]["proposed_url"] == "https://x.test/new"
        assert pend[0]["current_url"] == s.url


# ── JS1.11: a repair must not move the source to another country ─────────────

class TestCountryAndDomainGuards:
    """
    A real sweep produced two plausible-looking proposals that were wrong in the
    same way: a Swiss source at `/jobs/switzerland` was offered `/de-de/...`
    (the German site), and a Swiss IT source at `/en-ch/it-jobs` was offered a US
    veterans page. Both scored well on link count. Replacing a country-scoped URL
    with another country's is never a repair.
    """

    @pytest.mark.parametrize("url,own,expected", [
        ("https://x.test/de-de/job-search/", "Switzerland", "Germany"),
        ("https://x.test/united-states/jobs", "Switzerland", "USA"),
        ("https://x.test/ch/jobs", "UAE", "Switzerland"),
        ("https://x.test/ae/careers", "UAE", None),
        ("https://x.test/jobs", "Switzerland", None),
    ])
    def test_a_foreign_country_scope_is_detected(self, url, own, expected):
        assert sr.foreign_country(url, own) == expected

    def test_the_boundary_does_not_fire_inside_a_longer_word(self):
        """
        `/in` must not match inside `/international`. The mirror of §5 invariant
        4 — and an over-strict boundary in the first version made EVERY hint
        fail, because it demanded a non-letter before a slash that normally
        follows a domain name.
        """
        assert sr.foreign_country("https://x.test/international/jobs",
                                  "Switzerland") is None

    def test_a_foreign_scoped_candidate_is_suppressed_entirely(self):
        c = sr.Candidate(url="https://x.test/de-de/jobs", job_links=200,
                         foreign_country_hint="Germany")
        assert c.is_suppressed
        assert not c.is_proposable, (
            "200 job links on the wrong country's site is still the wrong site"
        )

    def test_a_cross_domain_proposal_is_capped_at_low_confidence(self):
        """
        wittigonia.com -> wittigonia.net may be a genuine move, but it is a much
        bigger claim than "the path changed" and needs a human.
        """
        c = sr.Candidate(url="https://other.test/jobs", job_links=50,
                         cross_domain=True)
        assert c.confidence == "low"

    def test_losing_country_scope_is_capped_at_low_confidence(self):
        """TEKsystems: /en-ch/it-jobs replaced by a global /en/ page."""
        c = sr.Candidate(url="https://x.test/en/careers", job_links=50,
                         country_regression=True)
        assert c.confidence == "low"
        assert c.score < sr.Candidate(url="https://x.test/en/careers",
                                      job_links=50).score

    def test_propose_annotates_against_the_source_being_repaired(self, db):
        s = _source(db, url="https://x.test/en-ch/it-jobs", country="Switzerland")

        with patch.object(sr, "discover_candidates", return_value=[
            sr.Candidate(url="https://x.test/en/careers", job_links=40),
        ]):
            out = sr.propose_replacement(db, s)

        assert out["proposed"] is True
        assert out["confidence"] == "low", (
            "dropping /en-ch/ for /en/ must not be presented as high confidence"
        )
        assert "country-scoped" in (s.proposal_evidence or "")

    def test_a_foreign_proposal_is_not_recorded_at_all(self, db):
        s = _source(db, url="https://x.test/jobs/switzerland", country="Switzerland")

        with patch.object(sr, "discover_candidates", return_value=[
            sr.Candidate(url="https://x.test/de-de/job-search/", job_links=80),
        ]):
            out = sr.propose_replacement(db, s)

        assert out["proposed"] is False
        assert s.proposed_url is None, (
            "a German URL must never be offered as a repair for a Swiss source"
        )

    def test_same_registered_domain_ignores_www_and_subdomains(self):
        assert sr.same_registered_domain("https://www.hays.ch/a", "https://hays.ch/b")
        assert sr.same_registered_domain("https://jobs.hays.ch/a", "https://hays.ch/b")
        assert not sr.same_registered_domain("https://a.com/x", "https://a.net/x")

    @pytest.mark.parametrize("url,own,expected", [
        # `de-ch` is GERMAN-LANGUAGE SWITZERLAND, not Germany. Reading the
        # language half suppressed the best proposal in a real sweep: 47 job
        # links on a correct Swiss page at jobcloud.ch/c/de-ch/.
        ("https://www.jobcloud.ch/c/de-ch/stellen/", "Switzerland", None),
        ("https://x.test/fr-ch/emplois", "Switzerland", None),
        ("https://x.test/en-ch/it-jobs", "Switzerland", None),
        # The country half is what counts.
        ("https://x.test/de-de/stellensuche/", "Switzerland", "Germany"),
        ("https://x.test/en-gb/jobs", "Switzerland", "UK"),
        ("https://x.test/ar-ae/jobs", "UAE", None),
        ("https://x.test/en-us/jobs", "UAE", "USA"),
    ])
    def test_a_locale_segment_is_read_as_language_then_COUNTRY(self, url, own, expected):
        assert sr.foreign_country(url, own) == expected

    def test_a_locale_naming_our_own_country_wins_over_other_hints(self):
        """
        `/de-ch/` contains the substring `/de`. The locale segment is
        authoritative, so the generic hint scan must not get a second vote.
        """
        assert sr.foreign_country("https://x.test/c/de-ch/jobs", "Switzerland") is None
