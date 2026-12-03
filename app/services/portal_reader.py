"""
Portal reader — learn how any job portal works once, then read it cheaply.

Portals differ without limit (script-rendered lists, a data API behind the page,
an embedded platform, a moved address, web components). One reader per site does
not scale, so this module learns each site from what a browser can observe:

  observe   open the site, walk at most MAX_PAGES careers links, record the
            links, embedded frames and JSON lists each page loads
  propose   every list that could be the postings: a JSON list with a title, an
            address and job-like fields; links of one repeated shape (listing_links)
  prove     open sample postings; a list is accepted only when their own pages
            read as postings — evidence, in any language, not a word in the URL
  remember  the cheapest way that works, as a recipe (`PortalRecipe`):
            json | html | browser

Every run replays the recipe; a recipe that stops working is learned again. No
model is called and nothing is written per employer.

Boundaries:
- A site that refuses automated access (401/403/429, a bot check) is recorded as
  `refuses_automation`. It is never worked around; `consolidator_fallback`
  captures the same employer's ads from the market's public portal instead.
- The recipe never moves a source to a different organisation's site.
- `JobSource.url` is never rewritten.
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from app.services.country_resolver import country_from_name, normalize_country
from app.services.discovery_engine import SearchResult
from app.services.http_identity import browser_headers, response_text
from app.services.listing_links import (MIN_CLUSTER, anchors_from_html, is_editorial_path,
                                        link_shape, posting_links, title_from)
from app.services.posting_text import NO_ROLE, best_body, has_role_section, is_held, text_defect

logger = logging.getLogger(__name__)

MAX_PAGES = 6               # pages opened while learning one source
LEARN_BUDGET_S = 180
REPLAY_BUDGET_S = 45
MAX_LIST_PAGES = 40
MAX_JOBS = 4000             # Coop publishes 2,751 on one portal
MAX_DETAIL_FETCHES = 120    # new postings examined per run; the rest next run
SAMPLES = 3
RENDER_BUDGET_S = 600
RENDER_WORKERS = 4
ENOUGH_LISTED = 10          # a proved list this long ends the search for a fuller one

WORKING, REFUSED, MOVED, GONE, NO_LISTING = (
    "working", "refuses_automation", "moved_elsewhere", "unreachable", "no_listing_found")

# ── Vocabulary (data, multilingual — §0.1) ─────────────────────────────────────

_TITLE_KEY = re.compile(r"^(?:job|posting|position|vacancy|req(?:uisition)?)?[_-]?"
                        r"(?:title|name|headline|bezeichnung|titel|titre|titolo)$", re.I)
_FIELD_KEYS = {
    "location": re.compile(r"locat|city|^ort$|arbeitsort|place|standort|lieu|country|canton|region|address", re.I),
    "company": re.compile(r"^(?:company|employer|organi[sz]ation|client|firma|arbeitgeber|brand)(?:_?name)?$", re.I),
    "posted": re.compile(r"post(?:ed|ing_?date)|publi|date_?posted|active_?from|created|release|start_?date", re.I),
    "kind": re.compile(r"employment|contract|work_?load|pensum|department|categor|function|seniority|schedule|"
                       r"job_?type|field|division|skills?|technolog|salary|level", re.I),
}
_BODY_KEY = re.compile(r"descri|content|text|body|requirement|qualific|task|dut(?:y|ies)|responsib|mission|aufgaben|profil|anforder", re.I)

#: Link text that leads to open positions, strongest first.
_TO_LISTING = re.compile(
    r"offene\s+stellen|open\s+(?:positions?|roles?|jobs?|vacanc)|stellenangebote|stellenmarkt|vacanc|vakanz|"
    r"offres?\s+d.emploi|postes?\s+(?:vacants|ouverts)|posizioni\s+aperte|job\s*(?:search|suche|board|b[öo]rse|portal)|"
    r"(?:all|alle|search|find|view|browse|see|current|aktuelle)\s+(?:our\s+|the\s+|open\s+)?(?:jobs?|stellen|roles?|positions?|openings?)|"
    r"jobs?\s+(?:finden|suchen)|recherche.{0,12}emploi", re.I)
_TO_CAREERS = re.compile(r"\b(?:jobs?|careers?|karriere|stellen|emplois?|carri[èe]res?|lavora|join\s+us|work\s+with\s+us|"
                         r"arbeiten\s+(?:bei|an)|candidates?|kandidat)", re.I)
_NOT_LISTING = re.compile(r"login|sign\s?in|register|alert|abo\b|newsletter|submit|upload|employers?\b|arbeitgeber\b|preise|"
                          r"advice|ratgeber|guide|tips|blog|news|ferien|feries|event|privacy|datenschutz", re.I)
#: A posting's address, as whole path words in any of the product's languages.
_JOB_ADDRESS = re.compile(r"(?:^|[/_-])(?:jobs?|vacanc(?:y|ies)|vakanz(?:en)?|stellen?|stellenangebote?|stellenanzeigen?|"
                          r"positions?|openings?|offres?|emplois?|postes?|posizion[ei]|requisition|job-?details?)(?=[/_.-])", re.I)
_GENERIC_IN_DOMAIN = re.compile(r"(?:(?:jobs?|careers?|karriere|carriere|stellen|emplois?|recruiting|recruitment|group|gruppe|groupe|"
                                r"holding|global|international|online|ag|sa|swiss|schweiz|suisse|switzerland|ch|com|[-]))*", re.I)
_LOCALE_SWITCH = re.compile(r"[?&](?:locale|lang|language)=[a-z]{2}(?:[-_][a-z]{2})?$", re.I)
_LOAD_MORE = re.compile(r"^\s*(?:(?:load|show|view|see)\s+(?:more|all)|mehr\s+(?:\w+\s+)?(?:laden|anzeigen|jobs|stellen)|weitere\s+\w+|"
                        r"(?:afficher|voir|charger)\s+plus|(?:carica|mostra)\s+altr\w+)\b.{0,30}$", re.I)
_NEXT = re.compile(r"^\s*(?:next(?:\s+page)?|weiter|n[äa]chste(?:\s+seite)?|suivante?|page\s+suivante|avanti|successiva|›|»|>)\s*$", re.I)
#: Markers of a bot check on a page with nothing else on it: the site saying no.
#: Cloudflare's passive "/cdn-cgi/challenge-platform" script is on ordinary pages too (EPFL).
_BOT_CHECK = re.compile(r"challenges\.cloudflare\.com|captcha-delivery|px-cloud\.net|perimeterx|"
                        r"verify (?:that )?you are (?:a )?human|unusual traffic", re.I)
_REFUSAL = (401, 403, 406)
_RATE_LIMITED = 429          # "slow down", not "no": tried again after RELEARN_AFTER days

_PAGE_PARAM = re.compile(r"(?:^|[?&;,{\"])(page|pageNumber|pageNo|pageIndex|currentPage|p|pg|paged|page_number)(\"?\s*[=:]\s*)(\d+)", re.I)
_OFFSET_PARAM = re.compile(r"(?:^|[?&;,{\"])(offset|skip|start|startRow|from|first|range)(\"?\s*[=:]\s*)(\d+)", re.I)


# ── Text a browser can see ─────────────────────────────────────────────────────

#: Visible text including web components (shadow DOM).
_DEEP_TEXT_JS = r"""() => {
  const skip = new Set(['SCRIPT','STYLE','NOSCRIPT','NAV','HEADER','FOOTER','ASIDE','FORM','TEMPLATE','SVG']);
  const out = [];
  const walk = n => {
    if (n.nodeType === 3) { const t = n.textContent.trim(); if (t) out.push(t); return; }
    if (n.nodeType === 1 && skip.has(n.tagName.toUpperCase())) return;
    if (n.shadowRoot) n.shadowRoot.childNodes.forEach(walk);
    n.childNodes.forEach(walk);
  };
  if (document.body) walk(document.body);
  return out.join(' ').replace(/\s+/g, ' ');
}"""

#: Every link with the text that names it (its own, or its card's heading).
_LINKS_JS = r"""() => {
  const out = [];
  const clean = s => (s || '').trim().replace(/\s+/g, ' ');
  const walk = root => {
    for (const e of root.querySelectorAll('*')) {
      if (e.tagName === 'A' && typeof e.href === 'string' && e.href.startsWith('http')) {
        const own = e.querySelector('h1,h2,h3,h4,h5');
        let t = own && clean(own.textContent) || clean(e.innerText || e.textContent);
        let n = e;
        for (let i = 0; i < 4 && t.split(' ').length < 2; i++) {
          n = n.parentElement;
          if (!n) break;
          const h = n.querySelector('h1,h2,h3,h4,h5');
          if (h && clean(h.textContent).length > t.length) { t = clean(h.textContent); break; }
        }
        out.push([e.href, t.slice(0, 200)]);
      }
      if (e.shadowRoot) walk(e.shadowRoot);
    }
  };
  walk(document);
  return out;
}"""


@contextmanager
def browser():
    """One headless browser for a batch of pages. The only place this module opens one.

    It keeps its own identity (HeadlessChrome). Claiming another Chrome version
    contradicted the headers it sends, and EPFL and PSI refused that while serving
    the honest one (2026-12-03). Being open about it also makes a refusal a real one.
    """
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        try:
            yield b
        finally:
            b.close()


def _page_text(page) -> str:
    parts = []
    for f in page.frames:
        try:
            parts.append(f.evaluate(_DEEP_TEXT_JS) or "")
        except Exception:
            continue
    # The main document, unless an embedded frame holds far more (a posting in an iframe).
    main, rest = (parts[0] if parts else ""), parts[1:]
    best = max(rest, key=len, default="")
    return best if len(best) > 600 and len(best) > 3 * max(len(main), 1) else main


def render_texts(urls: List[str], budget_s: float = RENDER_BUDGET_S, titles: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """{address: posting text as a browser shows it, "" when it shows none}.

    An address missing from the answer was not reached in time: the caller must not
    record it as tried (PSI, SwissDevJobs and Geberit jobs were, and would have been
    retired unread). One page at a time per site, small sites first. Two failures on
    one host end the attempts there: a site that shows nothing for two postings
    publishes nothing (jobs.coop.ch shows only the title)."""
    out: Dict[str, str] = {}
    hosts: Dict[str, List[str]] = {}
    for u in urls:
        hosts.setdefault(urlparse(u).netloc, []).append(u)
    todo: "queue.Queue" = queue.Queue()
    for group in sorted(hosts.values(), key=len):
        todo.put(group)
    end = time.monotonic() + budget_s

    def one(b, u: str) -> str:
        ctx = b.new_context()
        try:
            page = ctx.new_page()
            r = page.goto(u, wait_until="domcontentloaded", timeout=20000)
            text = ""
            if r is not None and r.status == 200 and not _BOT_CHECK.search(page.content()):
                for _ in range(4):
                    page.wait_for_timeout(1200)
                    text = _page_text(page)
                    if text_defect(text) is None:
                        break
            # A site's salary page has text too: the role must show, or the page must be a
            # full one at a job's own address (Galenica's pharmacy ads name no section).
            defect = text_defect(text, (titles or {}).get(u))
            good = defect is None or (defect == NO_ROLE and len(text) >= 1000
                                      and _JOB_ADDRESS.search(urlparse(u).path) is not None)
            return text[:20000] if text and good else ""
        except Exception as e:
            logger.debug(f"[portal] render {u}: {e}")
            return ""
        finally:
            ctx.close()

    def work() -> None:
        try:
            with browser() as b:
                while time.monotonic() < end:
                    try:
                        group = todo.get_nowait()
                    except queue.Empty:
                        return
                    misses = 0
                    for u in group:
                        if misses >= 2:
                            out[u] = ""
                            continue
                        if time.monotonic() > end:
                            break
                        out[u] = one(b, u)
                        misses = 0 if out[u] else misses + 1
        except Exception as e:
            logger.warning(f"[portal] browser unavailable: {e}")

    threads = [threading.Thread(target=work, daemon=True) for _ in range(min(RENDER_WORKERS, len(hosts)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


# ── JSON lists ─────────────────────────────────────────────────────────────────

def _flat(v: Any, depth: int = 0) -> str:
    """A field's text, whatever its nesting: {'city': 'Bern', 'country': 'CH'} -> 'Bern, CH'."""
    if v is None or isinstance(v, bool) or depth > 3:
        return ""
    if isinstance(v, (str, int, float)):
        return str(v).strip()
    if isinstance(v, dict):
        v = [x for k, x in v.items() if not re.search(r"id$|lat|lon|url|uuid", k, re.I)]
    if isinstance(v, (list, tuple)):
        return ", ".join(dict.fromkeys(t for t in (_flat(x, depth + 1) for x in list(v)[:6]) if t))
    return ""


def unnest(item: dict) -> dict:
    """An item with the fields of its sub-records beside its own: {'links': {'directlink': u}}
    gains 'links.directlink'. Some platforms keep everything one level down (Prospective)."""
    out = dict(item)
    for k, v in item.items():
        if isinstance(v, dict):
            out.update({f"{k}.{j}": w for j, w in list(v.items())[:60] if isinstance(w, (str, int, float))})
    return out


def _common_keys(items: List[dict]) -> List[str]:
    return [k for k, n in Counter(k for x in items for k in x).items() if n >= 0.7 * len(items)]


def json_lists(obj: Any, path: Tuple = ()) -> Iterable[Tuple[Tuple, List[dict], str]]:
    """Every list in a payload that could be postings: (path, items, title key).

    A posting list has a title that reads as a title (words, not identifiers) and
    at least two kinds of job field. Cookie tables, menus and facets do not."""
    if isinstance(obj, list):
        items = [unnest(x) for x in obj if isinstance(x, dict)]
        if len(items) >= 2:
            common = _common_keys(items)
            titles = [k for k in common if _TITLE_KEY.match(k)]
            kinds = sum(1 for rx in _FIELD_KEYS.values() if any(rx.search(k) for k in common))
            if titles and kinds >= 2:
                tk = max(titles, key=lambda k: ("tit" in k.lower(), sum(len(_flat(x.get(k))) for x in items)))
                vals = [_flat(x.get(tk)) for x in items]
                if sum(1 for v in vals if " " in v or len(v) >= 12) >= 0.5 * len(vals) and len(set(vals)) > 1:
                    yield path, items, tk
        for i, x in enumerate(obj[:3]):
            yield from json_lists(x, path + (i,))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                yield from json_lists(v, path + (k,))


_SCRIPT_JSON = re.compile(r'<script[^>]*(?:type="application/json"|id="__NEXT_DATA__")[^>]*>(.*?)</script>', re.S | re.I)


def embedded_json(html: str) -> List[Any]:
    """The data blocks a page carries in its own source (Next.js and similar)."""
    out: List[Any] = []
    for m in _SCRIPT_JSON.finditer(html or ""):
        try:
            out.append(json.loads(m.group(1)))
        except ValueError:
            out.append(None)                 # keep positions: a recipe addresses them by index
    return out


def _at(obj: Any, path: Iterable) -> Any:
    for p in path:
        try:
            obj = obj[p]
        except (KeyError, IndexError, TypeError):
            return None
    return obj


def learn_address(items: List[dict], anchors: List[str]) -> Optional[Dict[str, str]]:
    """How an item becomes a posting address: an identifier that occurs in the
    page's own links ({'key': 'Id', 'template': '…/job/{}'}), or a URL field."""
    common = _common_keys(items)
    for k in sorted(common, key=lambda k: not re.search(r"url|link|href|slug|id", k, re.I)):
        vals = [str(x.get(k)) for x in items[:30] if isinstance(x.get(k), (str, int)) and not isinstance(x.get(k), bool)]
        vals = [v for v in vals if len(v) >= 3 and not v.startswith("http")]
        if len(vals) < 2 or len(set(vals)) < 0.8 * len(vals):
            continue
        whole: Counter = Counter()
        for v in vals:
            for a in anchors:
                i = a.find(v, a.find("://") + 3)
                end = i + len(v)
                if i > 0 and (a[i - 1] in "/=-_" or v[0] == "/") and (end == len(a) or not a[end].isalnum()):
                    whole[a[:i] + "{}" + a[end:]] += 1
                    break
        # A title slug after the identifier varies per job; the part up to it does not.
        stems = Counter()
        for t, n in whole.items():
            stems[t[:t.index("{}") + 2]] += n
        for options in (whole, stems):
            if options and options.most_common(1)[0][1] >= 2:
                return {"key": k, "template": options.most_common(1)[0][0]}
    # A URL field: the posting's page, not its picture, its API record or its form.
    urls = []
    for k in common:
        vals = [x.get(k) for x in items[:10] if isinstance(x.get(k), str)]
        if len(vals) >= 2 and len(set(vals)) == len(vals) \
                and all(v.startswith("http") or (v.startswith("/") and len(v) > 4) for v in vals) \
                and not any(re.search(r"\.(?:png|jpe?g|svg|gif|webp)(?:\?|$)|logo", v, re.I) for v in vals):
            urls.append((sum(bool(re.search(r"apply|//api\.|/api/|/v\d+/", f"{k} {v}", re.I)) for v in vals), k))
    urls = [k for bad, k in sorted(urls) if not bad]
    return {"key": urls[0], "template": "{}"} if urls else None


def address_from_current(items: List[dict], url: str) -> Optional[Dict[str, str]]:
    """The page shows one item and names it in its own address: "…/?job=744000164971444"."""
    for k in sorted(_common_keys(items), key=lambda k: not re.search(r"id|slug|url|ref", k, re.I)):
        for x in items[:40]:
            v = x.get(k)
            if isinstance(v, (str, int)) and not isinstance(v, bool) and len(str(v)) >= 4 and not str(v).startswith("http"):
                m = re.search(rf"(?<=[/=_-]){re.escape(str(v))}(?![\w])", url)
                if m:
                    return {"key": k, "template": url[:m.start()] + "{}" + url[m.end():]}
    return None


def _address_by_click(page, items: List[dict], title_key: str) -> Optional[Dict[str, str]]:
    """No link carries the item: click one and read the address the page moves to."""
    before = page.url
    for x in items[:2]:
        try:
            page.get_by_text(_flat(x.get(title_key)), exact=True).first.click(timeout=2500)
            page.wait_for_timeout(2500)
        except Exception:
            continue
        if page.url != before:
            got = address_from_current([x], page.url)
            try:
                page.go_back(timeout=8000)
                page.wait_for_timeout(1000)
            except Exception:
                pass
            return got
    return None


def _date(v: Any) -> Optional[datetime]:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        v = v / 1000 if v > 1e12 else v
        d = datetime.utcfromtimestamp(v) if 1e9 < v < 4e9 else None
    else:
        from app.services.career_sites import _date as parse
        d = parse(v) if isinstance(v, str) else None
    return d if d and datetime(2015, 1, 1) < d <= datetime.utcnow() + timedelta(days=1) else None


def item_to_result(item: dict, spec: dict, base: str) -> Optional[SearchResult]:
    raw, title = item.get(spec["address"]["key"]), _flat(item.get(spec["title"]))
    if raw in (None, "") or not title:
        return None
    url = urljoin(base, spec["address"]["template"].replace("{}", str(raw)))
    got: Dict[str, Optional[str]] = {}
    for name in ("location", "company"):
        vals = (_flat(item[k]) for k in item if _FIELD_KEYS[name].search(k) and not re.search(r"id$|url|logo|box|geo|coord", k, re.I))
        got[name] = ", ".join(dict.fromkeys(t for t in vals if t and len(t) < 160))[:250] or None
    posted = next((d for d in (_date(item[k]) for k in item if _FIELD_KEYS["posted"].search(k)) if d), None)
    from app.services.ingestion_service import _clean_api_description
    # A posting may be split over fields (tasks, requirements) and repeated in a summary.
    body = ""
    for v in sorted((v for k, v in item.items() if isinstance(v, str) and len(v) > 40 and _BODY_KEY.search(k)
                     and not v.startswith("http")), key=len, reverse=True):
        part = _clean_api_description(v) or (_flat(BeautifulSoup(v, "html.parser").get_text(" ")) if body else "")
        if part and part[:80] not in body:
            body = f"{body}\n{part}".strip()
    return SearchResult(title=title[:300], url=url, snippet=got["location"] or "", source="portal_recipe:json",
                        location=got["location"], company=got["company"], posted_at=posted,
                        description=body if body and not is_held(text_defect(body, title)) else None)


_SIZE_PARAM = re.compile(r"([?&;,{\"](?:limit|size|per_?page|page_?size|hitsPerPage|rows|count)\"?\s*[=:]\s*)(\d+)", re.I)
PAGE_SIZE = 100


def larger_page(req: dict) -> Optional[dict]:
    """The same request asking for PAGE_SIZE items, where it states a smaller size."""
    for part in ("url", "body"):
        sizes = [int(m.group(2)) for m in _SIZE_PARAM.finditer(req.get(part) or "")]
        if sizes and max(sizes) < PAGE_SIZE:         # Adecco states it twice: rows=12 and "pageSize":12
            return {**req, part: _SIZE_PARAM.sub(lambda m: m.group(1) + str(PAGE_SIZE), req[part])}
    return None


def first_page(req: dict) -> dict:
    """The request rewound to its start: a scrolled page records its second call (NZZ: page=2)."""
    out = dict(req)
    for part in ("url", "body"):
        text = out.get(part) or ""
        m = _PAGE_PARAM.search(text)
        if m and int(m.group(3)) > 1:
            out[part] = text[:m.start(3)] + "1" + text[m.end(3):]
        m = None if m else _OFFSET_PARAM.search(text)
        if m and int(m.group(3)) > 0 and m.group(1).lower() != "first":      # GraphQL's "first" is a size
            out[part] = text[:m.start(3)] + "0" + text[m.end(3):]
    return out


def next_request(url: str, body: Optional[str], n_items: int) -> Optional[Tuple[str, Optional[str]]]:
    """The same request for the next page, by its own page or offset parameter."""
    for rx, step in ((_OFFSET_PARAM, n_items), (_PAGE_PARAM, 1)):
        for which, text in (("body", body), ("url", url)):
            m = rx.search(text or "")
            if m:
                new = text[:m.start(3)] + str(int(m.group(3)) + step) + text[m.end(3):]
                return (url, new) if which == "body" else (new, body)
    # A finder with a limit and no offset at zero: "…;siteNumber=X,limit=25,…" (Oracle).
    m = re.search(r"[,;]limit=\d+", url)
    if m:
        return url[:m.end()] + f",offset={n_items}" + url[m.end():], body
    return None


# ── Observation ────────────────────────────────────────────────────────────────

@dataclass
class Candidate:
    mode: str                          # json | html
    url: str                           # the page the list was found on
    results: List[SearchResult]
    spec: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Learned:
    status: str
    evidence: str = ""
    spec: Dict[str, Any] = field(default_factory=dict)


def _links_to_results(anchors: Iterable[Tuple[str, str]], page_url: str,
                      shape: Optional[List[str]] = None) -> List[SearchResult]:
    """The postings among a page's links: by listing_links, or by a proved shape."""
    if shape is None:
        found = [(p.url, p.title) for p in posting_links(anchors, page_url)]
    else:
        found = next((g for sh, g in link_groups(anchors) if sh == list(shape)), [])
    return [SearchResult(title=t, url=u, snippet="", source="portal_recipe:html") for u, t in found]


def link_groups(anchors: Iterable[Tuple[str, str]]) -> List[Tuple[List[str], List[Tuple[str, str]]]]:
    """Every group of same-shaped links that could be a list, largest first.

    Looser than posting_links on purpose ("detail.php?refCode=403KPU",
    "/current-vacancies/<slug>"): a list chosen here must prove every sample."""
    groups: Dict[Tuple[str, str], Dict[str, str]] = {}
    for u, t in anchors:
        u = u.split("#")[0]
        if not _LOCALE_SWITCH.search(u) and not is_editorial_path(urlparse(u).path):
            groups.setdefault(link_shape(u), {}).setdefault(u, "")
            if len(t) > len(groups[link_shape(u)][u]):
                groups[link_shape(u)][u] = t
    out = []
    for shape, links in groups.items():
        named = [(u, title_from(u, t)) for u, t in links.items()]
        named = [(u, t) for u, t in named if t]
        if len(named) >= MIN_CLUSTER:
            out.append((list(shape), named))
    return sorted(out, key=lambda g: -len(g[1]))


def employer_token(name: Optional[str]) -> str:
    from app.services.application_status import employer_core
    from app.services.career_sites import employer_from_source_name
    toks = employer_core(employer_from_source_name(name) or name or "").split()
    return re.sub(r"[^a-z0-9]", "", toks[0]) if toks else ""


def same_organisation(source_name: str, source_url: str, url: str) -> bool:
    """Is `url` still this source's own site? The same registered domain, or the
    organisation's name in the registered domain (erni.ch -> betterask.erni). Elsewhere
    it proves nothing: instagram.com/coop.jobs is Instagram's, and
    www-epfl-ch.translate.goog is a proxy around a site that refused us."""
    from app.services.source_rediscovery import same_registered_domain
    from app.services.source_qualification import site_key
    if is_hiring_platform(url) and is_hiring_platform(source_url):
        # One domain, many employers: only the tenant counts. SGS's address
        # (…/karriere) falls back to every company's jobs on SmartRecruiters.
        if site_key(url) == site_key(source_url) or _tenant(url) == _tenant(source_url):
            return True
    elif same_registered_domain(source_url, url):
        return True
    tok = employer_token(source_name)
    site = site_key(url).lower()
    if "/" in site:                                  # a tenant on a shared hiring platform
        return len(tok) >= 3 and tok in re.sub(r"[^a-z0-9]", "", site)
    # The name alone or with a generic word: coopjobs.ch, holcimgroup.com. Another
    # word is another organisation: epfl-innovationpark.ch.
    words = [w for w in re.findall(r"[a-z0-9]{3,}", source_name.lower()) if w != tok]

    def rest(label):                                 # roberthalf -> "" once its name's words are out
        for w in [tok, *words]:
            label = label.replace(w, "", 1)
        return label.strip("-")
    return len(tok) >= 3 and any(tok in x and _GENERIC_IN_DOMAIN.fullmatch(rest(x)) for x in site.split("."))


def _tenant(url: str) -> str:
    """The employer's own part of a shared-platform address: smartrecruiters.com/<Tenant>,
    <tenant>.wd3.myworkdayjobs.com."""
    u = urlparse(url)
    first = next((x for x in u.path.split("/") if x), "").lower()
    generic = not first or re.fullmatch(r"[a-z]{2}([-_][a-z]{2})?|jobs?|careers?|search|hcmui|recruitment", first)
    return u.netloc.lower() if generic else first


def another_boards_postings(source_name: str, urls: Iterable[str]) -> set:
    """The addresses that show an employer source reads a platform's whole directory.

    Postings under three or more tenants, less than half of them this employer's, are
    many companies' jobs: 811 from Domino's, Accor and Sixt worldwide were stored as
    Syngenta's, Swissquote's, SGS's and Avaloq's (2026-12-03). Empty when it is one board."""
    tok = employer_token(source_name)
    tenants = {u: _tenant(u) for u in urls if u and is_hiring_platform(u)}
    foreign = {u for u, t in tenants.items() if not tok or tok not in re.sub(r"[^a-z0-9]", "", t)}
    if len(set(tenants.values())) >= 3 and len(foreign) > 0.5 * len(tenants):
        return foreign
    return set()


def is_hiring_platform(url: str) -> bool:
    """A host many employers hire on; an employer's address may redirect there
    (careers.elca.ch -> its Oracle site)."""
    from app.services.source_qualification import _SHARED_PLATFORM_DOMAINS
    from app.services.source_rediscovery import same_registered_domain
    return any(same_registered_domain(url, "https://" + d) for d in _SHARED_PLATFORM_DOMAINS)


def foreign_edition(url: str, market: Optional[str], source_url: str = "") -> bool:
    """Is this another country's edition of the site — a whole "xx-CC" locale in
    the host or path naming another country? "/de/" alone is a language, "en-us"
    and "en-gb" are international English, and the source's own locale is its own."""
    from app.services.country_resolver import iso2_for
    code = (iso2_for(market) or "").lower()
    if not code:
        return False
    def locales(x):
        u = urlparse(x)
        parts = u.netloc.lower().split(".") + u.path.lower().split("/")
        return {p.replace("_", "-") for p in parts if re.fullmatch(r"[a-z]{2}[-_][a-z]{2}", p)}
    return any(not loc.endswith("-" + code) and loc not in ("en-us", "en-gb")
               for loc in locales(url) - locales(source_url))


def _open(page, url: str) -> Tuple[Any, Optional[str]]:
    """(status or error name, html or None). Waits for scripts and scrolls once."""
    try:
        r = page.goto(url, wait_until="domcontentloaded", timeout=20000)
    except Exception as e:
        m = re.search(r"net::(\w+)", str(e))
        return m.group(1) if m else "TIMEOUT", None
    page.wait_for_timeout(2500)
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:
        pass
    try:
        for _ in range(3):
            page.mouse.wheel(0, 6000)
            page.wait_for_timeout(400)
        return (r.status if r else 200), page.content()
    except Exception:
        return (r.status if r else 200), ""


def _record_json(page, calls: List[dict]) -> None:
    def on_response(resp):
        try:
            if resp.status == 200 and "json" in (resp.headers.get("content-type") or ""):
                q = resp.request
                calls.append({"method": q.method, "url": q.url, "body": q.post_data, "data": resp.json()})
        except Exception:
            pass
    page.on("response", on_response)


def observe_page(page, url: str, calls: List[dict]) -> Tuple[Any, List[Tuple[str, str]], List[Candidate]]:
    """Open one page; return its status, its links and every list that could be postings."""
    calls.clear()
    status, html = _open(page, url)
    if html is None:
        return status, [], []
    try:
        text_len = len(page.evaluate(_DEEP_TEXT_JS) or "")
    except Exception:
        text_len = 0
    if status in _REFUSAL or (_BOT_CHECK.search(html) and text_len < 700):
        return (403 if status not in _REFUSAL else status), [], []
    here = page.url
    frames: List[Tuple[str, List[Tuple[str, str]]]] = []
    for f in page.frames:
        try:
            frames.append((f.url, [tuple(x) for x in f.evaluate(_LINKS_JS)]))
        except Exception:
            continue
    blocks = embedded_json(html)
    if blocks:
        calls.append({"method": "EMBEDDED", "url": here, "body": None, "data": blocks})
    anchors = [a for _, al in frames for a in al]
    hrefs = list(dict.fromkeys(a for a, _ in anchors))
    cands: List[Candidate] = []
    for c in list(calls):
        for path, items, tk in json_lists(c["data"]):
            addr = learn_address(items, hrefs) or address_from_current(items, here) or _address_by_click(page, items, tk)
            if not addr:
                continue
            spec = {"request": {k: c[k] for k in ("method", "url", "body")}, "path": list(path),
                    "title": tk, "address": addr, "page": here, "kind": "json"}
            res = [r for r in (item_to_result(i, spec, here) for i in items) if r]
            if res:
                cands.append(Candidate("json", here, res, spec))
    for furl, al in frames:
        if furl.startswith("http"):
            res = _links_to_results(al, furl)
            if len(res) < 2:
                res = []                         # one link is a cross-reference, not a list
            # "Similar jobs" on one posting's page is not the list (Antal, SpenglerFox).
            if any(x.url == furl.split("#")[0] or ("{id}" in link_shape(furl)[1] and link_shape(x.url) == link_shape(furl)) for x in res):
                continue
            if res:
                cands.append(Candidate("html", furl, res, {"page": furl, "top": here, "kind": "html"}))
            have = {x.url for x in res}
            for shape, named in link_groups(al)[:4]:
                if have and sum(u in have for u, _ in named) > 0.5 * len(named):
                    continue
                cands.append(Candidate("html", furl, _links_to_results(al, furl, shape),
                                       {"page": furl, "top": here, "kind": "html", "shape": shape}))
    return status, anchors, cands


def rank_links(anchors, seen: set, allowed) -> List[str]:
    """Links most likely to lead to the open positions, best first."""
    scored: Dict[str, float] = {}
    for href, text in anchors:
        u = href.split("#")[0]
        path = urlparse(u).path
        if not u.startswith("http") or u in seen or not allowed(u) or re.search(r"\.(?:pdf|jpe?g|png|zip|docx?)$", path, re.I):
            continue
        label = re.sub(r"[-/_]", " ", path)
        s = 3 * bool(_TO_LISTING.search(text)) + 2 * bool(_TO_LISTING.search(label)) \
            + bool(_TO_CAREERS.search(f"{text} {label}"))
        if not s or _NOT_LISTING.search(f"{text} {label}") or is_editorial_path(path):
            continue
        s -= 0.15 * len([x for x in path.split("/") if x])
        scored[u] = max(scored.get(u, -9.0), s)
    return sorted(scored, key=scored.get, reverse=True)


# ── Proof ──────────────────────────────────────────────────────────────────────

def reads_as_posting(html: str, text: str, title: str, url: str = "") -> bool:
    """The page itself is the evidence: JobPosting data; or the title on the page
    with a tasks/requirements section, or — at an address that says it is a job —
    with a sentence about the role (PSI writes postings without headings)."""
    from app.services.career_sites import jsonld_postings, reads_like_listing
    defect = text_defect(text, title)
    if reads_like_listing(title) or is_held(defect):
        return False
    if html and jsonld_postings(html):
        return True
    if defect:
        return False
    words = re.findall(r"\w{4,}", title.lower())[:6]
    named = not words or sum(w in text.lower() for w in words) >= 0.5 * len(words)
    return named and (has_role_section(text, title) or _JOB_ADDRESS.search(urlparse(url).path) is not None)


def prove(results: List[SearchResult], ctx, strict: bool = False) -> Tuple[int, int, str]:
    """Open sample postings: (proved, tried, where the text is: list|plain|browser)."""
    from app.services.job_enrichment import JobEnrichmentService
    parser = JobEnrichmentService()
    sample = results[::max(1, len(results) // SAMPLES)][:SAMPLES]
    if sample and all(r.description and has_role_section(r.description, r.title) for r in sample):
        return len(sample), len(sample), "list"
    ok, via, page = 0, "plain", None
    try:
        for r in sample:
            html = _fetch_html(r.url) or ""
            if html:
                parsed = parser._from_jsonld(html)
                text = best_body(parsed.description, parser._readable_text(html), r.title) or ""
                if reads_as_posting(html, text, r.title, r.url):
                    ok += 1
                    continue
            page = page or ctx.new_page()
            status, html = _open(page, r.url)
            if status == 200 and html and reads_as_posting(html, _page_text(page), r.title, r.url):
                ok += 1
                via = "browser"
            elif strict:
                break
    finally:
        if page is not None:
            page.close()
    return ok, len(sample), via


def _fetch_html(url: str) -> Optional[str]:
    try:
        r = requests.get(url, headers=browser_headers(), timeout=15)
        return response_text(r) if r.status_code == 200 else None
    except requests.RequestException:
        return None


def _call(req: dict, page_url: str) -> Any:
    """The page's own data request, sent plainly; EMBEDDED reads the page's source."""
    if req["method"] == "EMBEDDED":
        html = _fetch_html(req["url"])
        return embedded_json(html) if html else None
    headers = {**browser_headers("application/json, text/plain, */*"), "Referer": page_url}
    body = req.get("body")
    if body:
        headers["Content-Type"] = ("application/json" if body.lstrip()[:1] in ("{", "[")
                                   else "application/x-www-form-urlencoded")
    try:
        r = requests.request(req["method"], req["url"], data=body.encode() if body else None,
                             headers=headers, timeout=15)
        return r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


# ── Learning ───────────────────────────────────────────────────────────────────

def _cheapest_mode(c: Candidate) -> str:
    """json / html when a plain request returns the same list, else browser."""
    if c.mode == "json":
        items = _at(_call(c.spec["request"], c.spec["page"]), c.spec["path"])
        return "json" if isinstance(items, list) and items else "browser"
    html = _fetch_html(c.spec["page"])
    plain = _links_to_results(anchors_from_html(BeautifulSoup(html, "html.parser"), c.spec["page"]),
                              c.spec["page"], c.spec.get("shape")) if html else []
    same = {r.url for r in plain} & {r.url for r in c.results}
    return "html" if len(same) >= 0.6 * len(c.results) else "browser"


def _list_key(c: Candidate) -> str:
    return str(c.spec.get("shape") or sorted(r.url for r in c.results)[:3])


def learn(b, source_name: str, source_url: str, is_employer: bool, market: Optional[str] = None) -> Learned:
    """Find how this source publishes its postings. Never raises for a bad site."""
    from app.services.consolidator_resolver import is_consolidator_url
    from app.services.source_qualification import site_key
    from app.services.source_rediscovery import same_registered_domain
    end = time.monotonic() + LEARN_BUDGET_S
    ctx = b.new_context(viewport={"width": 1366, "height": 900})
    calls: List[dict] = []
    p = urlparse(source_url)
    root = f"{p.scheme or 'https'}://{p.netloc}/"
    to_open, seen, opened = [source_url], set(), 0
    errors: List[str] = []
    weak: List[str] = []
    refused: List[str] = []
    rejected: set = set()
    best: Optional[Tuple[Candidate, int, int, str]] = None
    try:
        page = ctx.new_page()
        _record_json(page, calls)
        while to_open and opened < MAX_PAGES and time.monotonic() < end:
            u = to_open.pop(0)
            if u in seen:
                continue
            seen.add(u)
            opened += 1
            status, anchors, cands = observe_page(page, u, calls)
            if status in _REFUSAL:
                # The source's own host said no: try no other door. Another host of
                # the same employer (geberit.com beside jobs.geberit.com) is simply skipped.
                if urlparse(u).netloc == p.netloc and best is None:
                    return Learned(REFUSED, f"HTTP {status} at {u[:200]}")
                refused.append(u)
                continue
            if not isinstance(status, int):
                errors.append(f"{status} at {u[:150]}")
                to_open.append(root)
                continue
            if status == _RATE_LIMITED:
                if best is not None:
                    break
                return Learned(GONE, f"asked to slow down (HTTP 429) at {u[:200]}")
            here = page.url
            seen.add(here.split("#")[0])
            if opened == 1 and not same_organisation(source_name, source_url, here) \
                    and not (is_employer and is_hiring_platform(here) and not is_hiring_platform(source_url)):
                return Learned(MOVED, f"the address now leads to {here[:200]}")
            proposed = cands
            # A bare link shape is worth proving only on a page that says it lists jobs.
            says_jobs = any(rx.search(re.sub(r"[-/_.]", " ", here)) for rx in (_TO_LISTING, _TO_CAREERS))
            cands = [c for c in cands if not foreign_edition(c.url, market, source_url)
                     and (says_jobs or not is_employer or not c.spec.get("shape"))]
            cands.sort(key=lambda c: (c.mode == "json", not c.spec.get("shape"), len(c.results),
                                      -len(str(c.spec.get("request", "")))), reverse=True)   # the less filtered request
            # A menu refused once is the same menu on every page.
            cands = [c for c in cands if _list_key(c) not in rejected
                     and (best is None or len(c.results) > len(best[0].results)
                          # a data request's true size is known only once it is replayed
                          or (c.mode == "json" and c.spec["request"] != best[0].spec.get("request")))]
            for c in cands[:5] if status < 400 else []:
                if time.monotonic() > end:
                    break
                ok, tried, via = prove(c.results, ctx, strict=bool(c.spec.get("shape")))
                # A list chosen by shape alone must prove every sample.
                if ok and ok >= (tried if c.spec.get("shape") else min(2, tried)):
                    if c.mode == "json" and c.spec["request"]["method"] != "EMBEDDED":
                        # Its true size: the page shows the first few (Coop: 6 of 2,751).
                        c.results = replay_json(c.spec, time.monotonic() + 20) or c.results
                    if best is None or len(c.results) > len(best[0].results):
                        best = (c, ok, tried, via)
                    break
                rejected.add(_list_key(c))
                weak.append(f"{len(c.results)} links at {c.url[:120]}, {ok}/{tried} samples read as postings")

            def allowed(x):
                # An employer's page may lead to the platform it hires on, and nowhere
                # else (TX Group's led to Instagram's careers page); a portal's or
                # recruiter's outbound links are other businesses. Never
                # another country's edition (TEKsystems led to its Australian one).
                # Nor a consolidator: it is a source of its own (zh.ch links to job-room).
                # Nor a platform's advertisement for itself ("Powered by", ?utm_source=teamtailor.com).
                if "utm_" in urlparse(x).query and not same_organisation(source_name, source_url, x):
                    return False
                if foreign_edition(x, market, source_url) or (is_employer and is_consolidator_url(x)):
                    return False
                if is_employer:
                    # On a shared platform every tenant is a different employer: only the one
                    # the employer's own page links to (SmartRecruiters' own directory led SGS
                    # to Bertelsmann's board), then never from that tenant to another.
                    return same_organisation(source_name, source_url, x) or (is_hiring_platform(x) and (
                        not is_hiring_platform(here) or site_key(x) == site_key(here)))
                return same_registered_domain(source_url, x) or same_registered_domain(here, x)
            if status >= 400:
                to_open.append(root)
            # Postings are for proof, not for walking: they crowded out the way to the list.
            listed = {r.url for c in proposed for r in c.results}
            ranked = rank_links([a for a in anchors if a[0].split("#")[0] not in listed], seen, allowed)
            # An address with an identifier is most often one more posting: tried last.
            named = {a[0].split("#")[0] for a in anchors if _TO_LISTING.search(a[1]) or _TO_CAREERS.search(a[1])}
            posting_like = [x for x in ranked if "{id}" in link_shape(x)[1] and x not in named]
            to_open = [x for x in ranked if x not in posting_like][:4] + to_open
            if opened == 1 and root not in to_open and not is_hiring_platform(root):
                to_open.append(root)
            to_open += posting_like[:2]
            if best is not None:
                # A short list may be a teaser, or a page narrowed by its own query
                # (Coop: "?q=metzger", 4 jobs): try it without one, then look further.
                wide = best[0].url.split("?")[0]
                if "?" in best[0].url and wide not in seen:
                    to_open.insert(0, wide)
                elif len(best[0].results) >= ENOUGH_LISTED:
                    break
        if best is not None:
            c, ok, tried, via = best
            mode = _cheapest_mode(c)
            return Learned(WORKING, f"{len(c.results)} postings at {c.url[:160]}; {ok}/{tried} samples read as postings "
                                    f"(list: {mode}, text: {via})", {**c.spec, "mode": mode, "detail": via})
        if errors and len(errors) >= opened:
            return Learned(GONE, "; ".join(errors[:2]))
        seen_nothing = "; ".join(weak[:3]) or f"no list of postings on {opened} page(s)"
        return Learned(NO_LISTING, seen_nothing + (f"; refused at {refused[0][:150]}" if refused else ""))
    finally:
        ctx.close()


# ── Replay ─────────────────────────────────────────────────────────────────────

def replay_json(spec: dict, end: float) -> List[SearchResult]:
    req, out, seen = first_page(spec["request"]), [], set()
    first = _at(_call(req, spec["page"]), spec["path"])
    big = larger_page(req)
    if big and isinstance(first, list):
        more = _at(_call(big, spec["page"]), spec["path"])
        if isinstance(more, list) and len(more) > len(first):
            req, first = dict(big), more
    for n in range(MAX_LIST_PAGES):
        items = first if n == 0 else _at(_call(req, spec["page"]), spec["path"])
        if not isinstance(items, list):
            break
        fresh = [r for r in (item_to_result(unnest(i), spec, spec["page"]) for i in items if isinstance(i, dict))
                 if r and r.url not in seen]
        if not fresh:
            break
        out += fresh
        seen |= {r.url for r in fresh}
        nxt = next_request(req["url"], req.get("body"), len(items))
        if not nxt and req["method"] == "EMBEDDED":
            # Data inside the page: its next page is usually ?page=2. If not, nothing new comes back.
            nxt = (req["url"] + ("&" if "?" in req["url"] else "?") + "page=2", None)
        if not nxt or len(out) >= MAX_JOBS or time.monotonic() > end:
            break
        req["url"], req["body"] = nxt
    return out


def next_page_url(soup, page_url: str) -> Optional[str]:
    """The listing's next page: rel=next or a link labelled next, on the same host."""
    for a in soup.find_all(["a", "link"], href=True):
        label = a.get("aria-label") or a.get("title") or " ".join(a.get_text(" ").split())
        if "next" in (a.get("rel") or []) or _NEXT.match(label or ""):
            u = urljoin(page_url, a["href"]).split("#")[0]
            if urlparse(u).netloc == urlparse(page_url).netloc:
                return u
    return None


def replay_html(spec: dict, end: float) -> List[SearchResult]:
    url, out, seen, pages = spec["page"], [], set(), set()
    while url and url not in pages and len(pages) < MAX_LIST_PAGES and len(out) < MAX_JOBS and time.monotonic() < end:
        pages.add(url)
        html = _fetch_html(url)
        if not html:
            break
        soup = BeautifulSoup(html, "html.parser")
        fresh = [r for r in _links_to_results(anchors_from_html(soup, url), url, spec.get("shape")) if r.url not in seen]
        if not fresh:
            break
        out += fresh
        seen |= {r.url for r in fresh}
        url = next_page_url(soup, url)
    return out


def replay_browser(b, spec: dict) -> List[SearchResult]:
    ctx = b.new_context(viewport={"width": 1366, "height": 900})
    calls: List[dict] = []
    try:
        page = ctx.new_page()
        _record_json(page, calls)
        _status, _anchors, cands = observe_page(page, spec.get("top") or spec["page"], calls)
        best = max((c for c in cands if c.mode == spec["kind"] and c.spec.get("shape") == spec.get("shape")), key=lambda c: len(c.results), default=None)
        found = {r.url: r for r in best.results} if best else {}
        if found and spec["kind"] == "html":
            for _ in range(8):                       # "load more" lists
                btn = next((x for x in page.get_by_role("button").all()[:80]
                            if _LOAD_MORE.match((x.text_content() or "").strip()) and x.is_visible()), None)
                if btn is None:
                    break
                btn.click(timeout=3000)
                page.wait_for_timeout(1500)
                more = _links_to_results([tuple(a) for a in page.evaluate(_LINKS_JS)], page.url, spec.get("shape"))
                if len(more) <= len(found):
                    break
                found = {r.url: r for r in more}
        return list(found.values())
    except Exception as e:
        logger.debug(f"[portal] browser replay {spec.get('page')}: {e}")
        return []
    finally:
        ctx.close()


def replay(spec: dict) -> List[SearchResult]:
    end = time.monotonic() + REPLAY_BUDGET_S
    if spec["mode"] == "json":
        return replay_json(spec, end)
    if spec["mode"] == "html":
        return replay_html(spec, end)
    with browser() as b:
        return replay_browser(b, spec)


# ── Market and text of each posting ────────────────────────────────────────────

def named_country(location: Optional[str]) -> Optional[str]:
    """The country a location names; its last named part wins ("Zug, Switzerland")."""
    for part in reversed([x.strip() for x in re.split(r"[,;|/()]", location or "") if x.strip()]):
        c = country_from_name(part)
        if c:
            return c
    return normalize_country(location) if location else None


def market_scoped(url: str, market: str) -> bool:
    """Does the list's own address name the market? Whole path segments and query
    values only: "/en-ch/", "/jobs/switzerland", "?country=ch" — never "sear-ch/"."""
    from app.services.country_resolver import iso2_for
    code = (iso2_for(market) or "").lower()
    u = urlparse(url)
    parts = [x for x in u.path.split("/") if x] + [v for _, v in parse_qsl(u.query)]
    return any(x.lower() == code or re.fullmatch(rf"[a-z]{{2}}[-_]{code}", x.lower())
               or any(country_from_name(w) == market for w in re.split(r"[-_+ ,]", x) if len(w) > 3)
               for x in parts)


def in_market(r: SearchResult, market: str, page_countries: List[str], scoped: bool, text: str = "") -> bool:
    """Does this posting belong to the market? Its own data decides. A list scoped
    to the market, or a site on the market's own domain, may be silent about
    place (§5 invariant 2); a global site's silent posting must name the market."""
    if page_countries:
        return market in page_countries
    named = named_country(r.location)
    if named:
        return named == market
    return scoped or normalize_country(f"{r.title} {r.location or ''} {text[:1500]}") == market


def complete(results: List[SearchResult], spec: dict, market: str, source_url: str, source_id: Optional[int],
             company_hint: Optional[str], budget_s: float = REPLAY_BUDGET_S) -> List[SearchResult]:
    """Give each new posting its text and decide its market. Known postings pass
    through (they are still listed); remembered out-of-market ones are skipped."""
    from app.config import CAREER_SITE_RECHECK_DAYS
    from app.services.career_sites import (_Deadline, _known_urls, _remember, _remembered, CaptureReport,
                                           is_local_site, jsonld_countries, parallel_until)
    from app.services.job_enrichment import JobEnrichmentService
    parser = JobEnrichmentService()
    by_url = {r.url: r for r in results}
    known = _known_urls(list(by_url))
    todo = [u for u in by_url if u not in known]
    skip = _remembered(todo, CAREER_SITE_RECHECK_DAYS)
    scoped = is_local_site(source_url, market) or market_scoped(spec["page"], market)
    out, memory, need = [by_url[u] for u in known], [], []
    for u in todo:
        r = by_url[u]
        if u in skip:
            continue
        if (named_country(r.location) or market) != market:
            memory.append((u, source_id, "out_of_market", named_country(r.location)))
        elif r.description:
            if in_market(r, market, [], scoped, r.description):
                out.append(r)
            else:
                memory.append((u, source_id, "out_of_market", None))
        else:
            need.append(u)
    for u, html in parallel_until(lambda u: (u, _fetch_html(u)), need[:MAX_DETAIL_FETCHES],
                                  _Deadline(budget_s), CaptureReport()):
        r, countries = by_url[u], []
        if html:
            e = parser._from_jsonld(html)
            countries = jsonld_countries(html)
            r.description = best_body(e.description, parser._readable_text(html), r.title)
            r.location, r.company = r.location or e.location, r.company or e.company
            r.posted_at = r.posted_at or e.posted_at
        if in_market(r, market, countries, scoped, r.description or ""):
            if is_held(text_defect(r.description, r.title)):
                r.description = None                # detail capture renders it
            out.append(r)
        elif html:
            memory.append((u, source_id, "out_of_market", (countries or [None])[0]))
    _remember(memory)
    for r in out:
        r.company = r.company or company_hint
    return out


# ── Public-portal fallback for employers we cannot read ───────────────────────

def _jobs_ch_by_employer(employer: str) -> List[SearchResult]:
    """jobs.ch ads of one employer (all ages), by the employer the ad names."""
    from app.services.career_sites import is_same_org
    from app.services.ingestion_service import _clean_api_description, _parse_api_date
    out: List[SearchResult] = []
    for page_no in range(1, 11):
        try:
            r = requests.get("https://job-search-api.jobs.ch/search",
                             params={"rows": 100, "term": employer, "page": page_no},
                             headers=browser_headers("application/json"), timeout=15)
            data = r.json() if r.status_code == 200 else {}
        except (requests.RequestException, ValueError):
            break
        hits = 0
        for d in data.get("documents") or []:
            name = (d.get("company") or {}).get("name")
            if not d.get("id") or not name or not is_same_org(name, employer):
                continue
            hits += 1
            out.append(SearchResult(
                title=d.get("title") or "Unknown", company=name, snippet=d.get("place") or "",
                url=f"https://www.jobs.ch/en/vacancies/detail/{d['id']}/", source="api_jobs.ch",
                location=d.get("place"), description=_clean_api_description(d.get("text") or d.get("description")),
                posted_at=_parse_api_date(d.get("publicationDate"))))
        if not hits or page_no >= (data.get("numPages") or 1):
            break
    return out


#: The public portal that can be asked for one employer's ads, per market (data):
#: the portal's registered host and its lookup.
EMPLOYER_LOOKUP = {"Switzerland": ("jobs.ch", _jobs_ch_by_employer)}


def consolidator_fallback(source_name: str, market: str) -> List[SearchResult]:
    """An employer whose own site refuses us or publishes no text: the same
    employer's ads on the market's public portal, stored as that portal's ads."""
    from app.services.career_sites import employer_from_source_name
    employer = employer_from_source_name(source_name)
    if market not in EMPLOYER_LOOKUP or not employer or len(employer_token(source_name)) < 3:
        return []
    return EMPLOYER_LOOKUP[market][1](employer)
