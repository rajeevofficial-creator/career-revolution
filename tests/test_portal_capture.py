"""
Portal capture reads everything published, not a first page.

Measured 2026-12-02: jobs.ch published 40,402 ads in 7 days and capture read one
page of 100 (0.25%), plus a detail-API call per ad; job-room 12,576 and capture
read 80. Both now page newest-first until caught up, bounded by a page cap.
"""

import asyncio

import app.services.ingestion_service as ing


class _Resp:
    def __init__(self, data):
        self.status_code = 200
        self._d = data

    def json(self):
        return self._d


def _docs(n, start=0):
    return [{"id": f"j{start + i}", "title": f"Job {start + i}", "company": {"name": "Acme AG"} if i % 2 else {},
             "place": "Zürich", "publicationDate": "2026-12-01T10:00:00+01:00", "text": "Body " * 30}
            for i in range(n)]


def _run(monkeypatch, pages, known_at=None):
    gets = []

    def fake_get(url, headers=None, timeout=None):
        gets.append(url)
        page = int(url.split("page=")[1].split("&")[0])
        docs = pages[page - 1] if page - 1 < len(pages) else []
        return _Resp({"documents": docs, "numPages": len(pages), "totalHits": sum(map(len, pages))})
    monkeypatch.setattr(ing.requests, "get", fake_get)
    monkeypatch.setattr(ing, "catalogue_page_already_known",
                        lambda results: known_at is not None and len(gets) >= known_at)
    import app.services.consolidator_resolver as cr

    def _no_detail(*a, **k):
        raise AssertionError("a detail-API call per ad at capture time")
    monkeypatch.setattr(cr, "fetch_jobs_ch_ad", _no_detail)
    return asyncio.run(ing.IngestionService()._ingest_jobs_ch()), gets


def test_jobs_ch_pages_until_caught_up(monkeypatch):
    res, gets = _run(monkeypatch, [_docs(100), _docs(100, 100), _docs(100, 200)], known_at=2)
    assert len(gets) == 2 and len(res) == 200


def test_jobs_ch_stops_at_the_last_page(monkeypatch):
    res, gets = _run(monkeypatch, [_docs(100), _docs(40, 100)])
    assert len(gets) == 2 and len(res) == 140


def test_jobs_ch_paging_is_bounded(monkeypatch):
    from app.config import JOBS_CH_MAX_PAGES
    res, gets = _run(monkeypatch, [_docs(100, i * 100) for i in range(JOBS_CH_MAX_PAGES + 5)])
    assert len(gets) == JOBS_CH_MAX_PAGES


def test_jobs_ch_records_the_listing_with_its_text_and_date(monkeypatch):
    res, _ = _run(monkeypatch, [_docs(3)])
    r = res[0]
    assert r.url == "https://www.jobs.ch/en/vacancies/detail/j0/"
    assert r.description and r.posted_at is not None
    assert r.company is None, "an unread employer is empty, never 'Unknown' or the source (invariant 6)"
    assert res[1].company == "Acme AG"


# ── Routing by host, and a capture that keeps what it read ─────────────────

def test_lookalike_boards_are_not_routed_to_the_jobs_ch_api():
    """'"jobs.ch" in url' sent itjobs.ch, financejobs.ch, jobs.chmedia.ch and
    seven other boards to the jobs.ch API: their own listings were never read
    and each run queried jobs.ch ten times (2026-12-01)."""
    for url in ("https://www.itjobs.ch/jobs/", "https://www.ict-jobs.ch/", "https://www.ictjobs.ch",
                "https://www.financejobs.ch/jobs/", "https://www.pharmajobs.ch/jobs/",
                "https://www.publicjobs.ch/jobs", "https://swissdevjobs.ch/", "https://jobs.chmedia.ch/",
                "https://www.tech-jobs.ch/it-jobs", "https://example.com/?ref=jobs.ch"):
        assert ing.portal_api_for(url) is None, url
    assert ing.portal_api_for("https://www.jobs.ch/en/vacancies/?location=Switzerland") == "jobs.ch"
    assert ing.portal_api_for("jobs.ch/en/vacancies/") == "jobs.ch"
    assert ing.portal_api_for("https://www.job-room.ch/home/job-seeker") == "job-room"
    assert ing.portal_api_for("https://www.jobcloud.ch/c/de-ch/") == "jobup"


def test_a_slow_paged_capture_returns_what_it_read(monkeypatch):
    """jobs.ch hit the 60 s per-source limit and the cancellation discarded the
    ~3,000 ads it had read. The loop now stops on its own budget and keeps them."""
    clock = iter(range(0, 10_000, 40))       # each page "takes" 40 s
    monkeypatch.setattr(ing.time, "monotonic", lambda: next(clock))
    import app.config as cfg
    monkeypatch.setattr(cfg, "PAGED_SOURCE_BUDGET_S", 100)
    res, gets = _run(monkeypatch, [_docs(100, i * 100) for i in range(10)])
    assert 0 < len(gets) < 10 and len(res) == 100 * len(gets)


def test_the_run_timeout_leaves_room_for_the_paged_budget(monkeypatch):
    """A paged portal must outlive its own budget, or the outer cancel wins."""
    seen = {}

    async def fake_wait_for(coro, timeout):
        seen[coro.cr_frame.f_locals.get("source_url")] = timeout
        coro.close()
        return []
    monkeypatch.setattr(ing.asyncio, "wait_for", fake_wait_for)
    from app.config import PAGED_SOURCE_BUDGET_S
    from app.services.portal_reader import REPLAY_BUDGET_S
    srcs = [{"name": "Jobs.ch", "url": "https://www.jobs.ch/en/vacancies/"},
            {"name": "ITJobs", "url": "https://www.itjobs.ch/jobs/"}]
    asyncio.run(ing.IngestionService().ingest_all_sources(srcs))
    assert seen["https://www.jobs.ch/en/vacancies/"] > PAGED_SOURCE_BUDGET_S
    assert 2 * REPLAY_BUDGET_S < seen["https://www.itjobs.ch/jobs/"] < PAGED_SOURCE_BUDGET_S
