"""
Portal reader — a source is learned from what a browser observes, proved on its
own postings, and replayed. Pages below are served locally; no site is contacted.

Production 2026-12-03: of 187 active Swiss sources 66 had no live job and 19 more
had jobs without their text. The causes were kinds of portal, not single sites.
"""
import json
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.models.database import CareerSiteUrl, JobOpportunity, JobSource, PortalRecipe
from app.services import portal_reader as pr
from app.services import portal_recipes as rec
from app.services.discovery_engine import SearchResult

ROLE = ("Ihre Aufgaben Sie planen und leiten Projekte im Bereich Infrastruktur und beraten die Fachabteilungen. "
        "Ihr Profil Sie verfügen über eine abgeschlossene Ausbildung und mehrere Jahre Erfahrung im Betrieb. ")
TITLES = ["Projektleiterin Infrastruktur", "Systemtechniker Netzwerk", "Leiter Betrieb Anlagen", "Analystin Datenplattform"]


def posting(title):
    return f"<html><body><main><h1>{title}</h1><p>{ROLE}{title} in unserem Team am Standort. {ROLE}</p></main></body></html>"


@pytest.fixture
def site():
    """A local website: {path: (status, content-type, body)}."""
    pages, hits = {}, []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, ctype, body = pages.get(self.path) or pages.get(self.path.split("?")[0]) or (404, "text/html", "none")
            self.send_response(status)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    yield type("S", (), {"pages": pages, "hits": hits, "base": base})
    srv.shutdown()


JOBS = [{"id": f"req{i}77{i}", "jobTitle": t, "city": "Bern", "department": "IT"} for i, t in enumerate(TITLES)]
COOKIES = [{"Name": "session cookie value", "Category": "x", "Country": "y", "url": f"/c/{i}"} for i in range(5)]


# ── JSON lists ─────────────────────────────────────────────────────────────────

def test_a_job_list_is_recognised_and_menus_are_not():
    got = list(pr.json_lists({"data": {"items": JOBS}, "menu": [{"title": "About us all", "url": "/a"}] * 3}))
    assert [(p, k) for p, _, k in got] == [(("data", "items"), "jobTitle")]
    assert not list(pr.json_lists([{"title": t, "url": "/x", "color": "red"} for t in TITLES]))   # a menu
    ids = [{"name": n, "country": "x", "category": "y"} for n in ("lang", "_ga", "JSESSIONID")]
    assert not list(pr.json_lists(ids))          # a cookie table


def test_the_address_comes_from_the_pages_own_links_then_from_its_own_address():
    links = [f"https://x.ch/job/{j['id']}/apply-{i}" for i, j in enumerate(JOBS)]
    assert pr.learn_address(JOBS, links) == {"key": "id", "template": "https://x.ch/job/{}"}
    assert pr.learn_address(JOBS, []) is None
    assert pr.address_from_current(JOBS, "https://x.ch/?job=req1771") == {"key": "id", "template": "https://x.ch/?job={}"}


def test_an_apply_form_or_api_record_is_not_the_postings_page():
    """Syngenta's list offers the SmartRecruiters API record as `ref`, LHH's the form."""
    items = [{"title": t, "applyUri": f"https://f.com/r/{i}x", "ref": f"https://api.f.com/v1/{i}y",
              "page": f"https://f.com/j/{i}z"} for i, t in enumerate(TITLES)]
    assert pr.learn_address(items, [])["key"] == "page"
    for i in items:
        del i["page"]
    assert pr.learn_address(items, []) is None


def test_fields_one_level_down_and_split_texts_are_read():
    """Prospective (Coop) keeps the address in links.directlink and the text in szas.*:
    a portal of 2,751 jobs was read as four links."""
    items = [{"id": str(i), "title": t, "start_date": "2026-12-01",
              "links": {"directlink": f"https://jobs.x.ch/offene-stellen/{t[:5]}/{i}"},
              "szas": {"sza_location.city": "Chur", "sza_tasks": "<ul><li>" + ROLE + "</li></ul>",
                       "sza_requirements": "Sie bringen eine abgeschlossene Berufslehre und Erfahrung mit."}}
             for i, t in enumerate(TITLES)]
    path, got, tk = next(iter(pr.json_lists({"jobs": items})))
    addr = pr.learn_address(got, [])
    r = pr.item_to_result(got[0], {"title": tk, "address": addr}, "https://jobs.x.ch/")
    assert r.url.endswith("/0") and "Chur" in r.location
    assert "Berufslehre" in r.description and ROLE[:40] in r.description


def test_a_larger_page_is_asked_for_where_the_request_states_one():
    assert pr.larger_page({"url": "https://a/jobs?offset=0&limit=6", "body": None})["url"].endswith("limit=100")
    assert pr.larger_page({"url": "https://a/jobs", "body": '{"pageSize":20}'})["body"] == '{"pageSize":100}'
    assert pr.larger_page({"url": "https://a/jobs?limit=200", "body": None}) is None


def test_a_recorded_second_page_is_rewound_and_range_is_an_offset():
    assert pr.first_page({"url": "https://a/v?page=2&pageSize=6", "body": None})["url"].endswith("page=1&pageSize=6")
    assert pr.first_page({"url": "https://a/q", "body": '{"first":20}'})["body"] == '{"first":20}'
    assert pr.next_request("https://a/q", '{"range":0,"rows":10}', 10)[1] == '{"range":10,"rows":10}'
    both = pr.larger_page({"url": "https://a", "body": '{"q":"&rows=12&x=1","pageSize":12}'})
    assert both["body"] == '{"q":"&rows=100&x=1","pageSize":100}'


def test_a_name_in_a_path_or_a_proxy_host_is_not_the_organisations_site():
    same = lambda u: pr.same_organisation("EPFL Careers", "https://www.epfl.ch/jobs/", u)
    assert same("https://recruiting.epfl.ch/") and same("https://epfl-jobs.ch/")
    assert not same("https://www.epfl-innovationpark.ch/jobs")            # another organisation's jobs
    assert not same("https://www-epfl-ch.translate.goog/about/") and not same("https://www.instagram.com/epfl.jobs/")


@pytest.mark.real_portal_reader
def test_similar_jobs_on_one_postings_page_are_not_the_list(site):
    """Antal and SpenglerFox were learned from a single posting's page."""
    links = "".join(f'<a href="/job/{10000 + i}">{TITLES[i % 4]} {i}</a>' for i in range(5))
    site.pages["/job/10009"] = (200, "text/html", "<body>" + links + "</body>")
    site.pages["/jobs"] = site.pages["/job/10009"]
    with pr.browser() as b:
        page = b.new_page()
        assert not pr.observe_page(page, site.base + "/job/10009", [])[2]
        assert pr.observe_page(page, site.base + "/jobs", [])[2]


@pytest.mark.real_portal_reader
def test_an_employers_page_leads_only_to_its_own_site_or_a_hiring_platform(site, monkeypatch):
    """TX Group's careers page was followed to Instagram's and to Teamtailor's own."""
    site.pages["/careers"] = (200, "text/html", '<body><a href="https://about.instagram.com/careers">Open positions</a>'
                              '<a href="https://career.teamtailor.com/jobs?utm_source=x">Open jobs</a></body>')
    opened, real = [], pr.observe_page
    monkeypatch.setattr(pr, "observe_page", lambda p, u, c: opened.append(u) or real(p, u, c) if "127.0.0.1" in u or "localhost" in u
                        else opened.append(u) or (200, [], []))
    with pr.browser() as b:
        pr.learn(b, "Muster AG", site.base + "/careers", True, "Switzerland")
    assert opened and not [u for u in opened if "instagram" in u or "teamtailor" in u]


def test_paging_uses_the_requests_own_parameter():
    assert pr.next_request("https://a/api/jobs?page=1&size=24", None, 24)[0].endswith("page=2&size=24")
    assert pr.next_request("https://a/api", '{"offset":0,"limit":20}', 20)[1] == '{"offset":20,"limit":20}'
    assert "limit=25,offset=25,sort" in pr.next_request("https://a/r?finder=f;site=1,limit=25,sort=x", None, 25)[0]
    assert pr.next_request("https://a/api/all", None, 25) is None


# ── Boundaries ─────────────────────────────────────────────────────────────────

def test_a_source_never_moves_to_another_country_or_organisation():
    src = "https://www.teksystems.com/en-gb/careers"
    assert pr.foreign_edition("https://jobs.en-au.teksystems.com/", "Switzerland", src)
    assert not pr.foreign_edition("https://www.psi.ch/de/hr", "Switzerland", "https://www.psi.ch")   # a language
    assert not pr.foreign_edition("https://x.com/de-ch/jobs", "Switzerland", src)
    assert pr.same_organisation("ERNI Careers", "https://www.erni.ch/x", "https://www.betterask.erni/")
    assert not pr.same_organisation("Pharma Jobs CH", "https://www.pharmajobs.ch/", "https://www.stettlerconsulting.ch/jobs/")


def test_a_market_is_read_from_whole_address_parts():
    """"/ch" inside "/sear-ch/" made every global search page look Swiss."""
    assert not pr.market_scoped("https://x.com/search/?q=1", "Switzerland")
    for u in ("https://x.com/en-ch/jobs", "https://x.com/jobs/switzerland", "https://x.com/j?location=Switzerland"):
        assert pr.market_scoped(u, "Switzerland")


def test_market_is_decided_by_the_posting_and_silence_counts_only_on_a_scoped_site():
    r = SearchResult(title="Engineer", url="u", snippet="", source="s", location="Munich, Germany")
    assert not pr.in_market(r, "Switzerland", [], scoped=True)
    r.location = None
    assert pr.in_market(r, "Switzerland", [], scoped=True)
    assert not pr.in_market(r, "Switzerland", [], scoped=False)
    assert not pr.in_market(r, "Switzerland", ["France"], scoped=True)


# ── Learning in a real browser, on local pages ────────────────────────────────

@pytest.mark.real_portal_reader
def test_a_script_rendered_list_is_learned_and_replayed_without_a_browser(site):
    site.pages["/careers"] = (200, "text/html", """<body><div id=l></div><script>
      fetch('/api/jobs?page=1').then(r=>r.json()).then(d=>{document.getElementById('l').innerHTML =
        d.items.map(j=>`<a href="/job/${j.id}">${j.jobTitle}</a>`).join('')})</script></body>""")
    site.pages["/api/jobs?page=1"] = (200, "application/json", json.dumps({"items": JOBS}))
    more = [{"id": "req9999", "jobTitle": "Fachspezialistin Einkauf", "city": "Bern", "department": "X"}]
    site.pages["/api/jobs?page=2"] = (200, "application/json", json.dumps({"items": more}))
    for j in JOBS:
        site.pages[f"/job/{j['id']}"] = (200, "text/html", posting(j["jobTitle"]))
    with pr.browser() as b:
        got = pr.learn(b, "Local", site.base + "/careers", True, "Switzerland")
    assert got.status == pr.WORKING and got.spec["mode"] == "json", got.evidence
    listed = pr.replay(got.spec)
    assert {r.title for r in listed} == set(TITLES) | {"Fachspezialistin Einkauf"}       # the second page too
    assert listed[0].url == f"{site.base}/job/{JOBS[0]['id']}" and listed[0].location == "Bern"


@pytest.mark.real_portal_reader
def test_a_list_whose_pages_are_not_postings_is_refused(site):
    """The shape of a list is not evidence: these links are articles."""
    site.pages["/careers"] = (200, "text/html", "<body>" + "".join(
        f'<a href="/careers/{10000 + i}-story">{t}</a>' for i, t in enumerate(TITLES)) + "</body>")
    for i, t in enumerate(TITLES):
        site.pages[f"/careers/{10000 + i}-story"] = (200, "text/html", f"<body><main><h1>{t}</h1>" +
                                                     "Der Verein feierte sein Jubiläum im Sommer am See. " * 20 + "</main></body>")
    with pr.browser() as b:
        got = pr.learn(b, "Local", site.base + "/careers", True, "Switzerland")
    assert got.status == pr.NO_LISTING and "0/" in got.evidence


@pytest.mark.real_portal_reader
def test_the_fuller_list_wins_over_a_narrowed_one(site):
    """Coop's search page was entered at "?q=metzger": 4 of its jobs."""
    link = lambda i: f'<a href="/job/{10000 + i}">{TITLES[i % 4]} {i}</a>'
    site.pages["/jobs"] = (200, "text/html", "<body>" + "".join(map(link, range(12))) + "</body>")
    site.pages["/jobs?q=x"] = (200, "text/html", "<body>" + "".join(map(link, range(4))) + "</body>")
    for i in range(12):
        site.pages[f"/job/{10000 + i}"] = (200, "text/html", posting(f"{TITLES[i % 4]} {i}"))
    with pr.browser() as b:
        got = pr.learn(b, "Local", site.base + "/jobs?q=x", True, "Switzerland")
    assert got.evidence.startswith("12 postings") and got.spec["mode"] == "html"
    assert len(pr.replay(got.spec)) == 12


@pytest.mark.real_portal_reader
def test_a_refusal_is_recorded_and_no_other_door_is_tried(site):
    site.pages["/jobs"] = (403, "text/html", "<body>no <a href='/other'>open positions</a></body>")
    site.pages["/other"] = (200, "text/html", posting("x"))
    with pr.browser() as b:
        assert pr.learn(b, "Local", site.base + "/jobs", True, "Switzerland").status == pr.REFUSED
    assert "/other" not in site.hits and "/" not in site.hits


@pytest.mark.real_portal_reader
def test_text_inside_web_components_is_read_and_an_empty_site_is_left_after_two(site):
    """Geberit renders its postings in a shadow root; jobs.coop.ch shows only titles."""
    site.pages["/s"] = (200, "text/html", f"""<body><x-job></x-job><script>
      document.querySelector('x-job').attachShadow({{mode:'open'}}).innerHTML = `<p>{ROLE * 2}</p>`</script></body>""")
    assert "Sie planen und leiten Projekte" in pr.render_texts([site.base + "/s"])[site.base + "/s"]
    for i in range(4):
        site.pages[f"/e{i}"] = (200, "text/html", "<body>Titel</body>")
    assert pr.render_texts([f"{site.base}/e{i}" for i in range(4)]) == {f"{site.base}/e{i}": "" for i in range(4)}
    assert pr.render_texts([site.base + "/s"], budget_s=0) == {}                # not reached: not "tried"
    assert "/e1" in site.hits and "/e2" not in site.hits


# ── What capture does with a recipe ────────────────────────────────────────────

@pytest.fixture
def own_session(db, monkeypatch):
    """portal_recipes and career_sites open their own sessions; give them the test one."""
    from sqlalchemy.orm import sessionmaker
    import app.models.database as d
    S = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(rec, "SessionLocal", S)
    monkeypatch.setattr(d, "SessionLocal", S)
    return db


def _source(db, name="Muster AG", url="https://jobs.muster.ch/", **kw):
    s = JobSource(name=name, url=url, source_type="company_career_page", source_role="employer",
                  country="Switzerland", is_active=True, **kw)
    db.add(s)
    db.commit()
    return s


def _job(db, s, n, body=True, seen=None, **kw):
    j = JobOpportunity(source_id=s.id, title=f"Projektleiter {n}", company="Muster", is_live=True,
                       application_url=f"https://jobs.muster.ch/{s.id}/{n}", description=ROLE * 2 if body else "Titel",
                       last_seen_at=seen or datetime.utcnow(), **kw)
    db.add(j)
    db.commit()
    return j


def test_sources_are_learned_on_evidence_and_not_again_too_soon(own_session):
    db = own_session
    ok, silent, textless, stale = (_source(db, n, f"https://{n}.ch/") for n in ("ok", "silent", "textless", "stale"))
    _source(db, "jobs", "https://www.jobs.ch/")                           # its own API
    _job(db, ok, 1)
    for i in range(6):
        _job(db, textless, i, body=i == 0)                                # one good job does not excuse five without text
    _job(db, stale, 1, seen=datetime.utcnow() - timedelta(days=9))
    due = lambda: {s.id for s in rec.sources_to_learn(db)}
    assert due() == {silent.id, textless.id, stale.id}
    rec.save([{"id": silent.id, "status": pr.REFUSED, "evidence": "403", "spec": {}},
              {"id": stale.id, "status": pr.WORKING, "evidence": "", "spec": {"mode": "html"}}])
    assert due() == {textless.id}
    for _ in range(rec.REPLAY_FAILURES_TO_RELEARN):
        rec._record_replay(stale.id, 0)
    assert due() == {textless.id, stale.id}                               # a recipe that stopped working


@pytest.mark.real_portal_reader
async def test_a_site_that_refuses_is_left_alone_and_its_ads_come_from_the_public_portal(own_session, monkeypatch):
    from app.services.ingestion_service import IngestionService
    portal, s = _source(own_session, "Jobs.ch", "https://www.jobs.ch/"), _source(own_session)
    rec.save([{"id": s.id, "status": pr.REFUSED, "evidence": "403", "spec": {}}])
    ad = SearchResult(title="Leiterin IT", url="https://www.jobs.ch/en/vacancies/detail/1/", snippet="", source="api_jobs.ch")
    monkeypatch.setattr(pr, "consolidator_fallback", lambda name, market: [ad])
    svc = IngestionService()

    async def touched(*a, **k):
        raise AssertionError("the refusing site was contacted")
    monkeypatch.setattr(svc, "_ingest_with_built_in_readers", touched)
    got = await svc.ingest_from_source(s.name, s.url, s.source_type, "Switzerland", source_role="employer", source_id=s.id)
    assert got == [ad] and ad.source_db_id == portal.id


@pytest.mark.real_portal_reader
def test_the_public_portal_is_asked_for_this_employer_only(monkeypatch):
    class R:
        status_code = 200

        def json(self):
            return {"numPages": 1, "documents": [
                {"id": "1", "title": "Verkäuferin", "company": {"name": "COOP"}, "place": "Chur"},
                {"id": "2", "title": "Verkäufer", "company": {"name": "Denner AG"}, "place": "Wetzikon"}]}
    monkeypatch.setattr(pr.requests, "get", lambda *a, **k: R())
    got = pr.consolidator_fallback("Coop Careers", "Switzerland")
    assert [(r.company, r.url) for r in got] == [("COOP", "https://www.jobs.ch/en/vacancies/detail/1/")]
    assert pr.consolidator_fallback("Coop Careers", "Germany") == []       # no portal for that market


def test_known_postings_stay_listed_and_out_of_market_ones_are_remembered(own_session, monkeypatch):
    s = _source(own_session)
    j = _job(own_session, s, 1)
    monkeypatch.setattr(pr, "_fetch_html", lambda u: posting("Projektleiterin Infrastruktur"))
    mk = lambda n, loc: SearchResult(title=f"Projektleiter {n}", url=f"https://jobs.muster.ch/{s.id}/{n}", snippet="",
                                     source="x", location=loc)
    got = pr.complete([mk(1, None), mk(2, "Bern, Switzerland"), mk(3, "Munich, Germany")],
                      {"page": s.url}, "Switzerland", s.url, s.id, "Muster")
    assert {r.url.rsplit("/", 1)[1] for r in got} == {"1", "2"}
    assert next(r for r in got if r.url.endswith("/2")).description
    assert own_session.query(CareerSiteUrl).one().verdict == "out_of_market" and j.application_url in {r.url for r in got}


# ── Defects found while measuring ──────────────────────────────────────────────

def test_the_first_box_is_not_the_posting_when_it_is_a_ticker():
    """akros.ch's <article> held 29 characters; every posting was stored without text."""
    from app.services.job_enrichment import JobEnrichmentService
    html = f"<body><article>JOB-TICKER</article><div><h1>Leiter Betrieb</h1>{ROLE * 2}</div></body>"
    assert "Ihre Aufgaben" in JobEnrichmentService._readable_text(html)


def test_a_source_of_menus_is_not_qualified(db):
    """Indeed, StepStone and Robert Walters read `qualified` on bot checks and menus."""
    from app.services.source_qualification import compute_yield
    s = _source(db)
    _job(db, s, 1, body=False)
    _job(db, s, 2, closed_reason="not_a_posting: editorial page")
    assert not compute_yield(db, s.id)["productive"]
    _job(db, s, 3)
    assert compute_yield(db, s.id)["recent"] == 1


@pytest.mark.real_career_sites
def test_a_sitemap_reports_the_postings_it_still_lists(own_session, monkeypatch):
    """City of Zurich: 462 live jobs struck as absent because known ones were skipped."""
    from app.services import career_sites as cs
    s = _source(own_session)
    j = _job(own_session, s, 1)
    monkeypatch.setattr(cs, "sitemap_job_urls", lambda *a: [j.application_url])
    got = cs.capture_sitemap(s.url, "Switzerland", cs._Deadline(5), cs._KnownSet(), 10, None, s.id, cs.CaptureReport(), 30)
    assert [(r.url, r.title) for r in got] == [(j.application_url, j.title)]


async def test_the_frequent_run_reads_a_learned_source_despite_its_old_label(own_session, monkeypatch):
    from agents.job_search_agent import job_finder_agent as m
    a, b = (_source(own_session, n, f"https://{n}.ch/", maturity_level="unproductive") for n in ("learned", "dead"))
    rec.save([{"id": a.id, "status": pr.WORKING, "evidence": "", "spec": {"mode": "html"}}])
    from app.services.ingestion_service import IngestionService
    agent, read = m.JobFinderAgent(own_session), []

    async def ingest(self, name, *args, **kw):
        read.append(name)
        return []
    monkeypatch.setattr(IngestionService, "ingest_from_source", ingest)
    await agent.ingest_jobs("Switzerland", productive_only=True, capture_details=False)
    assert read == ["learned"]


def test_on_a_shared_platform_only_the_tenant_is_the_organisation():
    """SGS's address fell back to all of SmartRecruiters and was learned as Bertelsmann's board."""
    home = "https://jobs.smartrecruiters.com/karriere"
    same = lambda n, s, u: pr.same_organisation(n, s, u)
    assert not same("SGS SA", home, "https://jobs.smartrecruiters.com/")
    assert not same("SGS SA", home, "https://careers.smartrecruiters.com/Bertelsmann-Jobs")
    assert same("SGS SA", home, "https://careers.smartrecruiters.com/SGS")
    assert not same("Roche", "https://roche.wd3.myworkdayjobs.com/en-US/x", "https://other.wd3.myworkdayjobs.com/en-US/x")
    assert same("ELCA", "https://x.fa.ocs.oraclecloud.com/hcmUI/a", "https://x.fa.ocs.oraclecloud.com/hcmUI/b")


def test_all_the_words_of_a_name_count_in_a_domain():
    assert pr.same_organisation("Robert Half IT Search", "https://www.roberthalf.ch/en/", "https://www.roberthalf.com/ch/en/jobs")
    assert pr.same_organisation("Oliver James", "https://www.oliverjames.ch/jobs", "http://www.oliverjames.com/en/")


async def test_a_platforms_directory_is_never_stored_as_one_employers_board(own_session, monkeypatch):
    """Domino's and Sixt jobs worldwide were stored as Syngenta's."""
    from app.services.ingestion_service import IngestionService
    svc = IngestionService()
    mk = lambda t, i: SearchResult(title=f"Koch {i}", url=f"https://jobs.smartrecruiters.com/{t}/{i}", snippet="", source="direct_x")
    mixed = [mk(t, i) for i, t in enumerate(["Dominos", "SIXT", "AccorHotel", "Syngenta"])]
    board = [mixed]

    async def built_in(*a, **k):
        return board[0]
    monkeypatch.setattr(svc, "_ingest_with_built_in_readers", built_in)
    read = lambda role: svc.ingest_from_source("Syngenta Careers", "https://jobs.smartrecruiters.com/karriere", "company_career_page",
                                               "Switzerland", source_role=role)
    assert [r.url for r in await read("employer")] == [mixed[3].url]
    assert len(await read("consolidator")) == 4
    board[0] = [mk("CERN", i) for i in range(5)]                          # one tenant: the employer's own board
    assert len(await read("employer")) == 5


@pytest.mark.real_portal_reader
async def test_a_moved_source_is_not_read_at_its_new_owners_site(own_session, monkeypatch):
    from app.services.ingestion_service import IngestionService
    s = _source(own_session)
    rec.save([{"id": s.id, "status": pr.MOVED, "evidence": "", "spec": {}}])
    svc = IngestionService()
    monkeypatch.setattr(pr, "consolidator_fallback", lambda *a: [])

    async def touched(*a, **k):
        raise AssertionError("read at the new owner's site")
    monkeypatch.setattr(svc, "_ingest_with_built_in_readers", touched)
    assert await svc.ingest_from_source(s.name, s.url, s.source_type, "Switzerland", source_role="employer", source_id=s.id) == []


def test_a_board_with_a_few_sister_tenants_is_still_the_employers():
    u = lambda t, i: f"https://jobs.smartrecruiters.com/{t}/{i}"
    mostly_own = [u("Syngenta", i) for i in range(5)] + [u("Adama", 9), u("ValagroSpA", 8)]
    assert pr.another_boards_postings("Syngenta Careers", mostly_own) == set()


@pytest.mark.real_portal_reader
async def test_a_page_not_rendered_in_time_is_not_recorded_as_tried(own_session, monkeypatch):
    """Their rows were marked captured without text and retired three days later."""
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.services import posting_capture as pc
    s = _source(own_session)
    late, empty = _job(own_session, s, 1, body=False), _job(own_session, s, 2, body=False)
    monkeypatch.setattr(pr, "render_texts", lambda urls, **k: {empty.application_url: ""})

    async def capture(self, urls, **k):
        return {u: pc.CapturedPosting(url=u, fetched=True, http_status=200) for u in urls}
    monkeypatch.setattr(pc.PostingCaptureService, "capture_many", capture)
    await JobFinderAgent(own_session)._capture_posting_details([late.id, empty.id], country="Switzerland")
    own_session.expire_all()
    assert late.enriched_at is None and empty.enriched_at is not None


@pytest.mark.real_portal_reader
async def test_a_site_proved_by_browser_is_rendered_although_it_refuses_the_plain_request(own_session, monkeypatch):
    """PSI and K2: 34 live jobs, none with text."""
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.services import posting_capture as pc
    a, b = _source(own_session), _source(own_session, "Other", "https://other.ch/")
    rec.save([{"id": a.id, "status": pr.WORKING, "evidence": "", "spec": {"mode": "html", "detail": "browser"}}])
    ja, jb = _job(own_session, a, 1, body=False), _job(own_session, b, 2, body=False)
    asked = []
    monkeypatch.setattr(pr, "render_texts", lambda urls, **k: asked.extend(urls) or {u: ROLE * 3 for u in urls})

    async def capture(self, urls, **k):
        return {u: pc.CapturedPosting(url=u, fetched=False, http_status=403) for u in urls}
    monkeypatch.setattr(pc.PostingCaptureService, "capture_many", capture)
    await JobFinderAgent(own_session)._capture_posting_details([ja.id, jb.id], country="Switzerland")
    assert asked == [ja.application_url] and "Sie planen" in ja.description
