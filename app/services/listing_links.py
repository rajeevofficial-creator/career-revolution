"""
Which links on a listing page are the postings — decided by structure, not words.

The generic scraper chose links by keyword ("job", "stellen", "detail") and
rejected others by a blocklist ("about", "login" …). Measured 2026-12-02 across
the silent sources: it kept "Update Language", "Forgot password?", "Unternehmen"
and "Jobs teilen" as jobs, and dropped Hays' real postings
(``/jobsuche/stellenangebote-jobs-detail-einkaeufer-zuerich-904207/1``) because
their last path segment is "1". A word list needs an entry per site, per
language, forever.

The discriminator is repetition (as in ``text_boilerplate``): a listing renders
every posting from one template, so posting links share a URL *shape* and each
carries an identifier, while navigation links are one-offs. The largest group of
same-shaped, identified links on the page is the listing. It works in German,
French and Japanese without being told they exist.
"""
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

#: Fewer same-shaped links than this is not evidence of a listing.
MIN_CLUSTER = 3

_DIGITS = re.compile(r"\d")
_ASSET = re.compile(r"\.(?:pdf|jpe?g|png|gif|svg|css|js|zip|docx?|xlsx?)$", re.I)

#: Anchor texts that label a button rather than name a posting, in any of the
#: product's languages. Used only to choose a title, never to judge a link.
GENERIC_LABELS = {
    "apply", "apply now", "view job", "view details", "details", "job details", "read more",
    "learn more", "more", "show more", "click here", "mehr", "mehr erfahren", "zur stelle",
    "jetzt bewerben", "bewerben", "plus", "en savoir plus", "postuler", "voir l'offre",
    "dettagli", "candidati", "scopri di più", "save job", "save", "merken", "view job details",
    "zur stellenanzeige", "stellenanzeige", "mehr anzeigen", "jobdetails anzeigen", "stelle ansehen",
    "job ansehen", "voir le poste", "voir plus", "vedi offerta", "share", "teilen",
}

#: Section names under which a site publishes writing, not postings, in the
#: product's languages. Data, matched against whole path segments. Measured
#: 2026-12-02: ERNI's careers URL lands on its blog, and Zühlke's, NZZ's and
#: Spencer Stuart's pages carry article lists shaped exactly like listings.
EDITORIAL_SEGMENTS = {
    "blog", "blogs", "news", "insights", "insight", "articles", "article", "artikel", "ratgeber",
    "magazine", "magazin", "stories", "story", "press", "presse", "media", "events", "event",
    "podcast", "podcasts", "research-and-insight", "actualites", "actualite", "notizie", "webinars",
    # Drupal's internal address for every kind of page — not evidence of a
    # posting (ge.ch's information page linked ten /node/<id> pages).
    "node",
}


_STRONG_ID = re.compile(
    r"\d{4,}"                                                   # 904207, req-10089048
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"  # UUID
    r"|(?=[A-Za-z0-9_]*\d)(?=[A-Za-z0-9_]*[A-Za-z])[A-Za-z0-9_]{10,}",  # opaque token
    re.I)


def _segment_kind(seg: str) -> str:
    """'{id}' for a segment carrying a posting identifier (4+ digits, a UUID,
    an opaque token); '{n}' for a short number (a page, a filter value);
    '{slug}' for a long hyphenated title slug; else the literal segment."""
    s = seg.lower()
    if _STRONG_ID.search(seg):
        return "{id}"
    if _DIGITS.search(s) and len(s) <= 6:
        return "{n}"
    if s.count("-") + s.count("_") >= 3:
        return "{slug}"
    return s


def link_shape(url: str) -> Tuple[str, str]:
    """(host, path template). Query strings are kept only by key, so
    ?jobId=123456 and ?jobId=456789 share a shape; a short value (?tag=626,
    ?region=101) is a filter, not a posting."""
    u = urlparse(url)
    segs = [_segment_kind(s) for s in u.path.split("/") if s]
    if u.query:
        pairs = [kv.split("=", 1) for kv in u.query.split("&") if kv]
        keys = sorted(kv[0] for kv in pairs)
        strong = any(len(kv) == 2 and _STRONG_ID.search(kv[1]) for kv in pairs)
        segs.append("?" + "&".join(keys) + ("={id}" if strong else ""))
    return u.netloc.lower(), "/" + "/".join(segs)


def _strength(template: str) -> int:
    """2 = carries a posting identifier, 1 = title slug only, 0 = neither."""
    if "{id}" in template:
        return 2
    if "{slug}" in template:
        return 1
    return 0


@dataclass
class Posting:
    url: str
    title: str


def _slug_words(url: str) -> List[str]:
    segs = [s for s in urlparse(url).path.split("/") if s]
    best = max(segs, key=lambda s: len(re.sub(r"[\d_-]", "", s)), default="")
    best = re.sub(r"\.(?:html?|php|aspx?|cfm)$", "", best, flags=re.I)
    return [w for w in re.split(r"[-_]+", best) if w]


def _names_something(text: str) -> bool:
    t = (text or "").strip()
    return len(t) >= 5 and t.lower().strip(" .›»→") not in GENERIC_LABELS


def is_editorial_path(path: str) -> bool:
    """A path under a section that publishes writing, not postings. The one
    owner of that judgement: the link selector, the sitemap reader and the
    liveness check all ask here."""
    return any(seg in EDITORIAL_SEGMENTS for seg in (path or "").split("?")[0].lower().split("/"))


def _editorial(template: str) -> bool:
    return is_editorial_path(template)


def _trailing_action(template: str) -> bool:
    """A literal word after the identifier — /job/<id>/save_job, /apply."""
    segs = [x for x in template.split("?")[0].split("/") if x]
    return len(segs) >= 2 and segs[-1] not in ("{id}", "{slug}", "{n}") and         any(x in ("{id}", "{slug}") for x in segs[:-1])


def title_from(url: str, text: str, drop: Iterable[str] = ()) -> Optional[str]:
    """The anchor text if it names something; else the most title-like path
    segment, de-slugged, without its identifiers and without the words every
    slug in the listing shares ("stellenangebote-jobs-detail-")."""
    t = " ".join((text or "").split())
    if _names_something(t):
        return t[:160]
    dropped = {d.lower() for d in drop}
    words = [w for w in _slug_words(url) if w.lower() not in dropped and not _STRONG_ID.fullmatch(w)
             and not re.fullmatch(r"\d+", w)]
    phrase = " ".join(words).strip()
    return phrase[:160].title() if len(re.sub(r"\W", "", phrase)) >= 8 else None


def _shared_slug_words(urls: List[str]) -> List[str]:
    """Leading slug words common to every URL in a listing (template text)."""
    lists = [_slug_words(u) for u in urls]
    if len(lists) < 2:
        return []
    shared = []
    for words in zip(*lists):
        if len({w.lower() for w in words}) == 1:
            shared.append(words[0])
        else:
            break
    return shared


def _first_segment(path_or_template: str) -> str:
    parts = [p for p in path_or_template.split("?")[0].split("/") if p]
    return parts[0].lower() if parts else ""


def _coarse(template: str) -> Tuple[str, Optional[str]]:
    """(template with literal segments after the identifier as '{x}', the
    literals replaced). /jobs/{slug}/bern and /jobs/{slug}/zug coarsen alike."""
    path, _, query = template.partition("?")
    segs = path.split("/")
    seen_id, lits = False, []
    for i, seg in enumerate(segs):
        if seg in ("{id}", "{slug}"):
            seen_id = True
        elif seen_id and seg and not seg.startswith("{"):
            lits.append(seg)
            segs[i] = "{x}"
    return "/".join(segs) + ("?" + query if query else ""), "/".join(lits) or None


def _merge_varying_tails(groups: Dict[Tuple[str, str], List[str]]) -> Dict[Tuple[str, str], List[str]]:
    """A segment after the identifier that VARIES across links is data — Akros'
    city (/jobs/<slug>/bern, /jobs/<slug>/zug) — and splits one listing into
    several groups; merge them. One that is CONSTANT is an action (/save_job)
    and stays apart."""
    coarse: Dict[Tuple[str, str], List[Tuple[str, str]]] = defaultdict(list)
    for (host, tpl) in groups:
        c, lit = _coarse(tpl)
        coarse[(host, c)].append((tpl, lit))
    out: Dict[Tuple[str, str], List[str]] = {}
    for (host, c), members in coarse.items():
        if len({lit for _, lit in members}) > 1 and all(lit for _, lit in members):
            out[(host, c)] = [u for tpl, _ in members for u in groups[(host, tpl)]]
        else:
            for tpl, _ in members:
                out[(host, tpl)] = groups[(host, tpl)]
    return out


def posting_links(anchors: Iterable[Tuple[str, str]], page_url: Optional[str] = None,
                  min_cluster: int = MIN_CLUSTER) -> List[Posting]:
    """The posting links among (absolute_url, anchor_text) pairs.

    Groups links by shape. A group whose links carry a posting identifier wins
    over any group of bare title slugs; a slug-only group counts only when it
    lives under the listing page's own path (article lists elsewhere on a site
    are slugs too). Among the winners the largest is the listing, joined by any
    sibling group on its host and first path segment at least half its size.
    Returns [] when nothing qualifies — a page with no listing yields nothing,
    never its menu.
    """
    texts: Dict[str, str] = {}
    for url, text in anchors:
        if not url or _ASSET.search(urlparse(url).path):
            continue
        t = " ".join((text or "").split())
        # A card often links its title AND its description to the posting; the
        # title is the shortest text that names something.
        cur = texts.get(url)
        if cur is None or (_names_something(t) and (not _names_something(cur) or len(t) < len(cur))):
            texts[url] = t

    page = urlparse(page_url) if page_url else None
    page_first = _first_segment(page.path) if page else ""
    groups: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for url in texts:
        groups[link_shape(url)].append(url)
    groups = _merge_varying_tails(groups)

    def eligible(key: Tuple[str, str], urls: List[str]) -> int:
        host, tpl = key
        strength = _strength(tpl)
        if len(urls) < min_cluster or strength == 0 or _editorial(tpl):
            return 0
        if strength == 1 and page is not None:
            # Bare slugs are trusted only under the listing's own path; a site's
            # home page is not a listing, and its slugs are its pages and posts.
            if host != page.netloc.lower() or not page_first or _first_segment(tpl) != page_first:
                return 0
        return strength

    # Rank: identifier strength, then a template that does not end in an action
    # word (/save_job ties the posting links one for one), then size.
    ranked = [(eligible(k, v), not _trailing_action(k[1]), len(v), k) for k, v in groups.items()]
    ranked = [r for r in ranked if r[0] > 0]
    if not ranked:
        return []
    strength, _, size, (host, tpl) = max(ranked)
    first = _first_segment(tpl)
    chosen = list(groups[(host, tpl)])
    for st, _a, n, (h, t) in ranked:
        if (h, t) != (host, tpl) and st == strength and h == host and _first_segment(t) == first \
                and n * 2 >= size and not _trailing_action(t):
            chosen.extend(groups[(h, t)])

    drop = _shared_slug_words(chosen)
    out = []
    for url in chosen:
        title = title_from(url, texts[url], drop)
        if title:
            out.append(Posting(url=url, title=title))
    return out


def anchors_from_html(soup, page_url: str) -> List[Tuple[str, str]]:
    """(absolute_url, text) for every link on a parsed page. A link labelled
    like a button ("Zur Stellenanzeige") takes the heading of its card instead."""
    from urllib.parse import urljoin
    out = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        text = a.get_text(" ")
        if not _names_something(" ".join(text.split())):
            node = a
            for _ in range(4):
                node = node.parent
                if node is None:
                    break
                h = node.find(["h1", "h2", "h3", "h4", "h5"])
                if h and _names_something(" ".join(h.get_text(" ").split())):
                    text = h.get_text(" ")
                    break
        out.append((urljoin(page_url, href), text))
    return out
