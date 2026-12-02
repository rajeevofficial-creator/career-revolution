"""
Career-site capture: an employer's own jobs, read through its platform.

Measured 2026-12-01: 75 of 106 active Swiss employer sources had produced no
job in 35 days (UBS, Swisscom, Roche, Novartis, Julius Bär, Logitech …) — their
listings come from a platform API the link scraper never sees. Each test pins a
defect seen while building the adapters, against live sites.
"""

import asyncio
import json

import pytest

import app.services.career_sites as cs
from app.services.country_resolver import country_from_name, normalize_country


# ── fakes ──────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, data=None, text="", status=200, url=""):
        self.status_code, self._d, self.text, self.url = status, data, text, url
        self.headers = {}

    def json(self):
        if self._d is None:
            raise ValueError("no json")
        return self._d


class _FakeSession:
    def __init__(self, posts=None, gets=None):
        self.posts, self.gets, self.headers = posts or {}, gets or {}, {}
        self.calls = []

    def post(self, url, json=None, timeout=None, **kw):
        self.calls.append(("POST", url))
        h = self.posts.get(url.rsplit("/wday/cxs/", 1)[-1])
        return h(json) if callable(h) else (h or _Resp(status=404))

    def get(self, url, timeout=None, **kw):
        self.calls.append(("GET", url))
        h = self.gets.get(url)
        return h if h is not None else _Resp(status=404)


class _Known:
    def __init__(self, urls=()):
        self.urls = set(urls)

    def preload(self, urls):
        pass

    def __contains__(self, u):
        return u in self.urls


@pytest.fixture
def memory(monkeypatch):
    rows = []
    monkeypatch.setattr(cs, "_remember", lambda r: rows.extend(r))
    monkeypatch.setattr(cs, "_remembered", lambda urls, days: {r[0] for r in rows})
    return rows


def _report():
    return cs.CaptureReport()


# ── countries: a country, never a city ─────────────────────────────────────

def test_a_city_is_not_taken_for_the_country():
    """normalize_country reads "Zurich" as Switzerland; picking a facet with it
    would narrow a capture to one city. "Baden-Wurttemberg" read as Swiss Baden."""
    assert normalize_country("Zurich") == "Switzerland"
    assert country_from_name("Zurich") is None
    assert country_from_name("Baden-Wurttemberg") is None
    assert country_from_name("Switzerland") == "Switzerland"
    assert country_from_name("CHE") == "Switzerland"
    assert country_from_name("CH") == "Switzerland"


def test_workday_country_facet_ignores_city_facets_and_finds_nested_ones():
    facets = [
        {"facetParameter": "Location_Region", "values": [{"descriptor": "Zurich", "id": "city"}]},
        {"facetParameter": "Location_Country", "values": [{"descriptor": "Spain", "id": "es"},
                                                          {"descriptor": "Switzerland", "id": "ch"}]},
    ]
    assert cs._workday_country_facet(facets, "Switzerland") == ("Location_Country", "ch")
    nested = [{"facetParameter": "locationMainGroup", "values": [
        {"facetParameter": "locations", "values": [{"descriptor": "Basel", "id": "b"},
                                                   {"descriptor": "Baden-Wurttemberg", "id": "bw"}]}]}]
    assert cs._workday_country_facet(nested, "Switzerland") is None


def test_workday_url_skips_the_locale_segment():
    p = cs.workday_from_url("https://juliusbaer.wd3.myworkdayjobs.com/en/jobs")
    assert p.params == {"tenant": "juliusbaer", "site": "jobs"}
    p = cs.workday_from_url("https://logitech.wd5.myworkdayjobs.com/logitech?facetCountry=CH")
    assert p.params["site"] == "logitech"


# ── Workday ────────────────────────────────────────────────────────────────

def _wd_detail(country_code, descriptor, loc="X"):
    return _Resp({"jobPostingInfo": {"jobDescription": "<p>" + "Body " * 60 + "</p>", "startDate": "2026-12-01",
                                     "location": loc, "jobRequisitionLocation": {
                                         "country": {"alpha2Code": country_code, "descriptor": descriptor}}}})


def test_workday_without_a_country_facet_reads_each_postings_country(monkeypatch, memory):
    """Temenos and Roche have no country facet; the first version kept
    "Sao Paulo" and "Johannesburg" because an unsupported country (Brazil)
    read as unknown. A named country that is not the market excludes the job."""
    base = "https://acme.wd3.myworkdayjobs.com"
    listings = [{"title": "Analyst", "externalPath": "/job/Sao-Paulo/A_1", "locationsText": "Sao Paulo"},
                {"title": "Lead", "externalPath": "/job/Basel/B_2", "locationsText": "2 Locations"},
                {"title": "Manager", "externalPath": "/job/Paris/C_3", "locationsText": "Paris"}]
    sess = _FakeSession(
        posts={"acme/ext/jobs": lambda body: _Resp({"total": 3, "facets": [],
                                                    "jobPostings": listings if body["offset"] == 0 else []})},
        gets={f"{base}/wday/cxs/acme/ext/job/Sao-Paulo/A_1": _wd_detail("BR", "Brazil"),
              f"{base}/wday/cxs/acme/ext/job/Basel/B_2": _wd_detail("CH", "Switzerland", "Basel")})
    monkeypatch.setattr(cs, "_session", lambda: sess)
    p = cs.Platform("workday", base, {"tenant": "acme", "site": "ext"})
    out = cs.capture_workday(p, "Switzerland", cs._Deadline(30), _Known(), 100, "Acme", _report(), 7, 30)
    assert [r.title for r in out] == ["Lead"]
    assert out[0].description and out[0].posted_at is not None
    assert ("GET", f"{base}/wday/cxs/acme/ext/job/Paris/C_3") not in sess.calls, \
        "a listing that already names another country needs no detail call"
    assert any(r[0].endswith("A_1") and r[2] == "out_of_market" for r in memory), \
        "an out-of-market posting is remembered, so the next run does not fetch it again"


def test_workday_empty_board_falls_back_to_the_public_site(monkeypatch, memory):
    """Julius Bär's /en/jobs is an empty board; its public site is "External"."""
    base = "https://jb.wd3.myworkdayjobs.com"
    sess = _FakeSession(posts={
        "jb/jobs/jobs": _Resp({"total": 0, "facets": [], "jobPostings": []}),
        "jb/External/jobs": lambda body: _Resp({
            "total": 1, "facets": [{"facetParameter": "Location_Country",
                                    "values": [{"descriptor": "Switzerland", "id": "ch"}]}],
            "jobPostings": [{"title": "PM", "externalPath": "/job/Zurich/PM_1", "locationsText": "Zurich"}]
            if body["offset"] == 0 else []})},
        gets={f"{base}/wday/cxs/jb/External/job/Zurich/PM_1": _wd_detail("CH", "Switzerland")})
    monkeypatch.setattr(cs, "_session", lambda: sess)
    p = cs.Platform("workday", base, {"tenant": "jb", "site": "jobs"})
    out = cs.capture_workday(p, "Switzerland", cs._Deadline(30), _Known(), 100, "JB", _report())
    assert [r.url for r in out] == [f"{base}/External/job/Zurich/PM_1"]


# ── SuccessFactors / SmartRecruiters ───────────────────────────────────────

def test_successfactors_feed_keeps_only_the_market():
    assert cs.sf_country_from_title("Head of ESHA & IGSM (Pratteln, CH)") == ("Head of ESHA & IGSM", "Switzerland")
    assert cs.sf_country_from_title("Technician (Pearland, TX, TX, US, 77047)")[1] == "USA"
    assert cs.sf_country_from_title("Area Sales Manager (Istanbul, TR)")[1] is None


def test_successfactors_rss_drops_foreign_items(monkeypatch):
    rss = ("<rss><channel>"
           "<item><title><![CDATA[Controller (Rapperswil-Jona, CH)]]></title>"
           "<link>https://jobs.x.com/job/A/1/?feedId=null</link><description><![CDATA[<p>" + "Text " * 50 +
           "</p>]]></description><pubDate>Mon, 30 Nov 2026 2:00:00 GMT</pubDate></item>"
           "<item><title><![CDATA[Area Sales (Istanbul, TR)]]></title><link>https://jobs.x.com/job/B/2/</link></item>"
           "</channel></rss>")
    sess = _FakeSession(gets={"https://jobs.x.com/services/rss/job/?locale=en_US&keywords=": _Resp(text=rss)})
    monkeypatch.setattr(cs, "_session", lambda: sess)
    out = cs.capture_successfactors(cs.Platform("successfactors", "https://jobs.x.com"), "Switzerland",
                                    cs._Deadline(30), _Known(), 100, "X", _report())
    assert [r.url for r in out] == ["https://jobs.x.com/job/A/1/"]
    assert out[0].title == "Controller" and out[0].posted_at and out[0].description


def test_smartrecruiters_company_without_postings_is_a_bad_url_not_a_zero(monkeypatch):
    """Syngenta's and Swissquote's registry URLs pointed at smartrecruiters
    /karriere and /en/careers; treating that as "0 jobs" would have stopped the
    link scraper that served them (142 and 116 jobs that week)."""
    sess = _FakeSession(gets={"https://api.smartrecruiters.com/v1/companies/karriere/postings?limit=1":
                              _Resp({"totalFound": 0, "content": []})})
    monkeypatch.setattr(cs, "_session", lambda: sess)
    rep = _report()
    out = cs.capture_smartrecruiters(cs.Platform("smartrecruiters", "https://api.smartrecruiters.com",
                                                 {"company": "karriere"}), "Switzerland", cs._Deadline(30),
                                     _Known(), 100, None, rep)
    assert out == [] and rep.tier is None and "needs checking" in rep.stop_reason


# ── sitemap + JobPosting ───────────────────────────────────────────────────

def _ld(address):
    return ('<script type="application/ld+json">' +
            json.dumps({"@type": "JobPosting", "title": "T", "jobLocation": {"address": address}}) + "</script>")


def test_a_named_unsupported_country_is_out_of_market_not_no_data():
    """Novartis and Kuehne+Nagel pages named "CN" and "Philippines"; read as
    "no data" they would count as unknown — and unknown may be kept."""
    assert cs.jsonld_countries(_ld({"addressCountry": "CN", "addressLocality": "Hebi"})) == ["CN"]
    assert cs.jsonld_countries(_ld({"addressCountry": "Philippines"})) == ["Philippines"]
    assert cs.jsonld_countries(_ld([{"addressCountry": "United States"}])) == ["USA"], \
        "Hilti lists address as an array"
    assert cs.jsonld_countries(_ld({"addressCountry": "CH", "addressLocality": "Basel"})) == ["Switzerland"]


def test_one_job_is_read_once_across_locales():
    """Hilti's sitemap lists each job once per locale: 10,231 URLs."""
    urls = ["https://careers.hilti.group/de-li/stellenangebote/19955-en/account-manager/",
            "https://careers.hilti.group/fr-ch/stellenangebote/19955-fr/account-manager/",
            "https://careers.hilti.group/de-ch/stellenangebote/20001-de/engineer/"]
    assert len(cs.dedupe_locales(urls)) == 2


def test_job_urls_are_told_from_listing_pages():
    assert cs.looks_like_job_url("https://jobs.geberit.com/job/Pfullendorf-Anlagenbediener/1360842557/")
    assert cs.looks_like_job_url("https://www.novartis.com/careers/career-search/job/details/req-10074637-x")
    assert not cs.looks_like_job_url("https://jobs.geberit.com/jobs/")
    assert not cs.looks_like_job_url("https://www.example.ch/about/team")


def test_a_local_site_without_structured_data_counts_as_in_market():
    """stadt-zuerich.ch publishes no JobPosting data; a site on the market's own
    domain that never showed a foreign job is not excluded for it (inv. 2)."""
    assert cs.is_local_site("https://www.stadt-zuerich.ch/jobs/de/erz-1.html", "Switzerland")
    assert not cs.is_local_site("https://careers.hilti.group/de-ch/x", "Switzerland")
    assert not cs.is_local_site("https://jobs.dksh.com/job/x", "Switzerland")


def test_the_same_posting_under_two_urls_is_kept_once():
    from app.services.discovery_engine import SearchResult
    a = SearchResult(title="IT Product Owner", company="H", url="u1", snippet="", source="s",
                     location="Buchs", description="Body text")
    b = SearchResult(title="IT Product Owner", company="H", url="u2", snippet="", source="s",
                     location="Buchs", description="Body text")
    c = SearchResult(title="IT Product Owner", company="H", url="u3", snippet="", source="s",
                     location="Buchs", description="A different role body")
    assert [r.url for r in cs.dedupe_results([a, b, c])] == ["u1", "u3"]


def test_source_name_hint_keeps_a_department():
    assert cs.employer_from_source_name("UBS Careers Switzerland") == "UBS"
    assert cs.employer_from_source_name("SBB IT Careers") == "SBB IT", '"IT" is a department, not Italy'
    assert cs.employer_from_source_name("Jobs.zh.ch (Canton Zurich)") is None


# ── wiring ─────────────────────────────────────────────────────────────────

def test_an_empty_career_site_capture_still_runs_the_link_scraper(monkeypatch):
    """A source the scraper served before must never regress to nothing."""
    from app.services import ingestion_service as ing
    monkeypatch.setattr(cs, "capture_career_site",
                        lambda *a, **k: cs.CaptureReport(platform="smartrecruiters", stop_reason="bad URL"))
    called = {}

    async def fake_generic(self, name, url, max_pages, company_hint=None):
        called["generic"] = True
        return []
    monkeypatch.setattr(ing.IngestionService, "_ingest_generic_page", fake_generic)
    asyncio.run(ing.IngestionService().ingest_from_source(
        "Swissquote", "https://careers.smartrecruiters.com/en/careers", "company_career_page",
        source_role="employer"))
    assert called.get("generic")


def test_career_site_results_are_used_and_consolidators_never_go_there(monkeypatch):
    from app.services import ingestion_service as ing
    from app.services.discovery_engine import SearchResult
    seen = []

    def fake_capture(name, url, market, company_hint=None, source_id=None, **k):
        seen.append(name)
        return cs.CaptureReport(platform="workday", tier="workday_cxs", results=[
            SearchResult(title="PM", company="Acme", url="https://a/1", snippet="", source="career_site:workday")])
    monkeypatch.setattr(cs, "capture_career_site", fake_capture)

    async def fake_generic(self, *a, **k):
        return []
    monkeypatch.setattr(ing.IngestionService, "_ingest_generic_page", fake_generic)
    svc = ing.IngestionService()
    out = asyncio.run(svc.ingest_from_source("Acme Careers", "https://acme.wd3.myworkdayjobs.com/ext",
                                             "company_career_page", source_role="employer"))
    assert [r.url for r in out] == ["https://a/1"]
    asyncio.run(svc.ingest_from_source("Jobscout24", "https://www.jobscout24.ch/de/jobs/", "standard_portal",
                                       source_role="consolidator"))
    assert seen == ["Acme Careers"]


def test_the_sitemap_reader_returns_one_url_per_job(monkeypatch):
    """The de-duplication must sit in the reader every capture goes through."""
    xml = ("<urlset>" + "".join(f"<url><loc>https://careers.hilti.group/{loc}/stellenangebote/19955-{l}/account-manager/</loc></url>"
                                for loc, l in (("de-li", "en"), ("fr-ch", "fr"), ("it-ch", "it"))) + "</urlset>")
    sess = _FakeSession(gets={"https://careers.hilti.group/robots.txt": _Resp(text="Sitemap: https://careers.hilti.group/sitemap.xml"),
                              "https://careers.hilti.group/sitemap.xml": _Resp(text=xml)})
    assert len(cs.sitemap_job_urls(sess, "https://careers.hilti.group/", cs._Deadline(30))) == 1


def test_a_category_page_is_not_a_posting():
    """Michael Page's "Engineering Manufacturing jobs in …" and Randstad's
    "<Employer> Jobs & Stellen" pages sat in the sitemap beside the postings and
    were stored as jobs through the local-site rule."""
    assert cs.reads_like_listing("Engineering Manufacturing jobs in Engineering")
    assert cs.reads_like_listing("Franke Kaffeemaschinen AG Jobs & Stellen")
    assert not cs.reads_like_listing("Head of Jobs-to-be-done Research")
    assert not cs.reads_like_listing("Praktikum Modul C Studierende Pflege, 100 %")
    from app.services.job_enrichment import JobEnrichmentService
    html = "<html><head><title>Engineering jobs in Zurich</title></head><body>" + "<p>Lorem ipsum dolor sit amet. </p>" * 40 + "</body></html>"
    assert cs.page_listing(html, "https://x.ch/jobs/eng-1", None, JobEnrichmentService()) is None


def test_the_recruiter_is_never_stored_as_the_employer():
    """Randstad's postings name Randstad as hiringOrganization (§5 invariant 6)."""
    assert cs.is_same_org("Randstad (Schweiz) AG", "Randstad Switzerland")
    assert cs.is_same_org("Michael Page International (Switzerland) SA", "Michael Page Basel")
    assert not cs.is_same_org("Swiss Re", "Swiss IT Recruitment")


@pytest.mark.real_career_sites
def test_capture_blanks_the_recruiter_but_keeps_a_named_client(monkeypatch):
    from app.services.discovery_engine import SearchResult
    rep_results = [SearchResult(title="A", company="Randstad (Schweiz) AG", url="u1", snippet="", source="s", description="x"),
                   SearchResult(title="B", company="Franke AG", url="u2", snippet="", source="s", description="y")]
    monkeypatch.setattr(cs, "detect_platform", lambda url, html: None)
    monkeypatch.setattr(cs, "_get", lambda s, url, **k: None)
    monkeypatch.setattr(cs, "capture_sitemap", lambda *a, **k: list(rep_results))
    rep = cs.capture_career_site("Randstad Switzerland", "https://www.randstad.ch/jobs/", "Switzerland",
                                 recruiter_name="Randstad Switzerland")
    assert [(r.title, r.company) for r in rep.results] == [("A", None), ("B", "Franke AG")]


@pytest.mark.real_career_sites
def test_recruiter_boards_never_use_the_local_site_fallback(monkeypatch):
    seen = {}

    def fake_sitemap(*a, **k):
        seen["allow"] = k.get("allow_local_fallback")
        return []
    monkeypatch.setattr(cs, "detect_platform", lambda url, html: None)
    monkeypatch.setattr(cs, "_get", lambda s, url, **k: None)
    monkeypatch.setattr(cs, "capture_sitemap", fake_sitemap)
    cs.capture_career_site("Hays", "https://www.hays.ch/jobs", "Switzerland", recruiter_name="Hays")
    assert seen["allow"] is False
    cs.capture_career_site("Stadt Zürich", "https://www.stadt-zuerich.ch/jobs", "Switzerland")
    assert seen["allow"] is True


def test_workday_entity_codes_are_not_part_of_the_employer_name():
    """Live: "CH12 Lonza AG", "442 LEU - Logitech Europe SA", "Hilti Careers"."""
    assert cs.clean_employer_name("CH12 Lonza AG") == "Lonza AG"
    assert cs.clean_employer_name("CH10 - BJB Bank Julius Baer & Co. Ltd.") == "Bank Julius Baer & Co. Ltd."
    assert cs.clean_employer_name("442 LEU - Logitech Europe SA") == "Logitech Europe SA"
    assert cs.clean_employer_name("Hilti Careers") == "Hilti"
    assert cs.clean_employer_name("3M Schweiz GmbH") == "3M Schweiz GmbH"


# ── SuccessFactors Career Site Builder (2026-12-02 source audit) ────────────

def _csb_item(i, loc):
    r = {"id": str(i), "urlTitle": f"Job-{i}", "unifiedStandardTitle": f"Job {i}",
         "unifiedStandardStart": "07.11.26"}
    if loc is not None:
        r["jobLocationShort"] = [loc]
    return {"response": r}


class _CsbSession:
    """Answers POST /services/recruiting/v1/jobs: de_DE has 12 postings on two
    pages; every other locale is empty."""

    def __init__(self, items):
        self.items, self.headers, self.posts = items, {}, []

    def post(self, url, json=None, timeout=None, headers=None):
        self.posts.append((json["locale"], json["pageNumber"]))
        items = self.items if json["locale"] == "de_DE" else []
        page = items[json["pageNumber"] * 10:(json["pageNumber"] + 1) * 10]
        return _Resp({"jobSearchResult": page, "totalJobs": len(items)})


def test_career_site_builder_postings_are_read_from_its_json_api(monkeypatch):
    """Production: SIG's SuccessFactors site renders its results in the browser;
    the classic page had no rows and the source stayed at zero."""
    items = [_csb_item(i, "CH-8212, Neuhausen am Rheinfall, Schweiz") for i in range(11)]
    items.append(_csb_item(99, "5047 SX, Tilburg, Niederlande"))
    monkeypatch.setattr(cs, "_session", lambda: _CsbSession(items))
    rep = cs.CaptureReport()
    got = cs.capture_sf_csb(cs.Platform("successfactors", "https://jobs.sig.biz"), "Switzerland",
                            cs._Deadline(30), 500, "SIG", rep)
    assert len(got) == 11
    assert got[0].url == "https://jobs.sig.biz/job/Job-0/0-de_DE/"
    assert got[0].posted_at.year == 2026 and got[0].company == "SIG"


def test_an_unmappable_last_segment_is_a_named_foreign_country():
    """'Niederlande' is not in our alias table, but the format puts the country
    last: it is named, so it excludes. Only an empty location is unknown."""
    assert cs.sf_location_country("5047 SX, Tilburg, Niederlande") == (None, True)
    assert cs.sf_location_country("CH-8212, Neuhausen am Rheinfall, Schweiz") == ("Switzerland", True)
    assert cs.sf_location_country("AT-5760, Saalfelden, Unbekannt")[0] == "Austria"
    assert cs.sf_location_country("") == (None, False)


def test_classic_successfactors_falls_back_to_the_builder_api(monkeypatch):
    called = {}
    monkeypatch.setattr(cs, "_get", lambda s, url, **k: _Resp(text="<html>no rows</html>") if "/search/" in url else None)
    monkeypatch.setattr(cs, "capture_sf_csb", lambda *a, **k: called.setdefault("csb", []) or [
        cs.SearchResult(title="T", company=None, url="https://x/job/T/1-de_DE/", snippet="", source="t")])
    rep = cs.CaptureReport()
    got = cs.capture_successfactors(cs.Platform("successfactors", "https://x"), "Switzerland",
                                    cs._Deadline(30), set(), 50, None, rep)
    assert "csb" in called and len(got) == 1 and rep.tier.startswith("successfactors_csb")


@pytest.mark.real_career_sites
def test_platform_is_detected_on_the_address_that_answered(monkeypatch):
    """Production: group.schindler.com redirects to job.schindler.com, where
    the SuccessFactors site lives; detection used the registry URL."""
    page = _Resp(text='<a class="jobTitle-link" href="/job/x/1/">x</a> <a href="/services/rss/job/">rss</a>',
                 url="https://job.schindler.com/")
    monkeypatch.setattr(cs, "_get", lambda s, url, **k: page)
    seen = {}

    def fake_sf(p, *a, **k):
        seen["base"] = p.base
        return []
    monkeypatch.setattr(cs, "capture_successfactors", fake_sf)
    monkeypatch.setattr(cs, "capture_sitemap", lambda *a, **k: [])
    monkeypatch.setattr(cs, "_KnownSet", lambda: set())
    cs.capture_career_site("Schindler", "https://group.schindler.com/jobs", "Switzerland")
    assert seen["base"] == "https://job.schindler.com"
