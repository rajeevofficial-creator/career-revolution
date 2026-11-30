"""
Boilerplate removal — separating the posting from the page it arrived on.

Capture stores whatever readable text a posting page yields, and on many sites
that includes the cookie banner, the main navigation, the footer and a block of
"similar jobs". Measured across 2,583 live postings:

  * 25% contain cookie/consent/navigation text
  * 413 jobs share one of just 21 identical 160-character openings — provably a
    site template, not job content
  * 25 postings hit the 20,000-character capture cap, i.e. we stored whole pages

The cost is not cosmetic. The most common decision keywords in the entire
catalogue were `provider, discovered, cookie, switzerland, opens, companies,
consent, analytics, google, linkedin` — page furniture, ranked above anything
about the actual roles. Every keyword built on that text describes the website.

How this works, and why not a blocklist
---------------------------------------
A hand-written list of banner phrases is the wrong shape: it needs a new entry
per site, per language, forever, and it silently rots. The signal that a line is
boilerplate is already in the data — **the same line appears verbatim across
many different postings.** A sentence about this job appears once. "We use
cookies to improve your experience" appears on every posting from that source.

So the primary mechanism is corpus-driven, exactly like the IDF weighting used
for keywords: collect line frequencies across the catalogue, drop lines that
recur across enough distinct postings. It needs no maintenance, works in German
and French without being told they exist, and adapts when a site changes its
template.

A small marker list survives only as a **head trim**, for the case the frequency
rule cannot see: a single-source corpus, or the first capture of a new site
where nothing has repeated yet.

Conservative on purpose
-----------------------
Removing real job text is worse than keeping boilerplate: the description is the
primary alignment signal, so a line wrongly dropped is a signal permanently
lost. Hence `MIN_DOCS_TO_BE_TEMPLATE`, a floor on how short a line must be to be
considered at all, and a refusal to return less than `MIN_KEEP_RATIO` of the
original — if cleaning would gut a posting, the posting is returned untouched
and the caller is told.
"""

import re
from typing import Dict, Iterable, List, Optional, Tuple

#: A line must recur across at least this many DISTINCT postings before it can
#: be called a template. Two jobs sharing a sentence is a coincidence; forty is
#: a footer.
MIN_DOCS_TO_BE_TEMPLATE = 8

#: ...and across no more than this share of the catalogue before we stop
#: trusting the signal. A line on 90% of postings is more likely something the
#: capture pipeline itself introduced than a single site's template.
MAX_DOC_SHARE = 0.60

#: Thresholds for the PER-SOURCE pass, which is where most furniture is caught.
#:
#: A template belongs to a website, so comparing a line against the rest of the
#: same site is far more sensitive than comparing it against the whole
#: catalogue. "Discovered via Michael Page IT" appears on every Michael Page
#: posting — 100% within its source, and 38 of 2,583 globally, which is below
#: any usable global threshold. Same for a WeAreDevelopers video widget and a
#: Jobscout24 advice block.
#:
#: No upper share limit here: within one source, a line on 100% of its postings
#: is exactly what a template is.
MIN_DOCS_PER_SOURCE = 3
MIN_SOURCE_SHARE = 0.45

#: Length is NOT the discriminator, and treating it as one blocked the worst
#: offenders in the catalogue: a 1,259-character cookie-preferences block on 22
#: postings, a 2,098-character category nav menu on another 22, and the
#: "similar jobs" sidebar — the same sidebar that had three unrelated postings
#: sharing one salary figure.
#:
#: Repetition already is the discriminator. Text appearing verbatim in eight
#: different postings is by definition not specific to any of them, however long
#: it is, and `MIN_KEEP_RATIO` protects the one case where length mattered — a
#: 1,848-character body shared by 25 near-identical postings from one employer,
#: where removal would gut the posting and is therefore refused outright.
#:
#: The cap is kept only to bound pathological input.
MAX_TEMPLATE_LINE_CHARS = 4000

#: Never return less than this fraction of the input. A cleaner that empties a
#: posting has destroyed the primary alignment signal, and doing so silently is
#: exactly the failure mode this codebase keeps finding.
MIN_KEEP_RATIO = 0.25

#: Head-trim markers, for the first capture of a site where nothing has repeated
#: yet. Deliberately short: this is the fallback, not the mechanism.
_CONSENT_MARKERS = [
    "we use cookies", "this website uses cookies", "cookie information",
    "cookie settings", "cookie policy", "diese website verwendet cookies",
    "wir verwenden cookies", "ce site utilise des cookies",
    "by continuing to use and navigate this website",
    "installs cookies", "accept all cookies", "manage cookies",
]

#: Where the real posting usually starts, so a head trim knows when to stop.
_CONTENT_RESUMES = [
    "responsibilities", "your tasks", "ihre aufgaben", "deine aufgaben",
    "what you", "about the role", "the role", "job description",
    "your profile", "ihr profil", "dein profil", "we are looking",
    "wir suchen", "nous recherchons", "your mission", "key duties",
    "main duties", "position summary", "about this",
]

#: Sentence boundaries, not line breaks. Capture flattens a page into one run
#: of text — measured: a 6,312-character Avolta posting contains **zero**
#: newlines and zero double spaces — so a newline-based splitter saw each entire
#: posting as a single unique "line" and the frequency rule had nothing to
#: compare. It removed 1.6% of the catalogue and changed no keyword at all.
#:
#: Splitting on `.`/`!`/`?` and on bullet glyphs recovers the units that
#: actually repeat across postings.
_LINE_SPLIT = re.compile(r"[\r\n]+|(?<=[.!?])\s+|\s*[•·▪●]\s*|\s\|\s")


def _lines(text: str) -> List[str]:
    return [ln.strip() for ln in _LINE_SPLIT.split(text or "") if ln.strip()]


def build_line_frequency(texts: Iterable[str]) -> Tuple[Dict[str, int], int]:
    """
    How many distinct postings each line appears in.

    The corpus statistic the whole module rests on. Built once per sweep from
    text already in memory; no fetching, no per-row queries.
    """
    freq: Dict[str, int] = {}
    n = 0
    for text in texts:
        n += 1
        for line in set(_normalise(ln) for ln in _lines(text)):
            if line:
                freq[line] = freq.get(line, 0) + 1
    return freq, n


def _normalise(line: str) -> str:
    """Collapse whitespace and case so a template matches across postings."""
    return re.sub(r"\s+", " ", line).strip().lower()


def trim_consent_header(text: str) -> str:
    """
    Drop a leading cookie/consent block when the posting proper starts later.

    Only ever removes from the START, and only when a recognisable content
    heading appears afterwards — so a posting that merely mentions cookies in
    passing keeps every word.
    """
    if not text:
        return text
    head = text[:2500].lower()
    if not any(m in head for m in _CONSENT_MARKERS):
        return text

    best = None
    for marker in _CONTENT_RESUMES:
        i = head.find(marker)
        if i > 0 and (best is None or i < best):
            best = i
    if best is None:
        return text
    trimmed = text[best:]
    if len(trimmed) < len(text) * MIN_KEEP_RATIO:
        return text
    return trimmed


def _drop_repeated(text: str, line_freq: Dict[str, int], n_docs: int,
                   min_docs: int, max_share: float) -> str:
    kept: List[str] = []
    ceiling = max(min_docs, n_docs * max_share)
    for line in _lines(text):
        if len(line) <= MAX_TEMPLATE_LINE_CHARS:
            seen = line_freq.get(_normalise(line), 0)
            if min_docs <= seen <= ceiling:
                continue
        kept.append(line)
    return "\n".join(kept)


def strip_boilerplate(
    text: Optional[str],
    line_freq: Optional[Dict[str, int]] = None,
    n_docs: int = 0,
    source_line_freq: Optional[Dict[str, int]] = None,
    source_n_docs: int = 0,
) -> Tuple[str, int]:
    """
    The posting with site furniture removed, and how many characters went.

    Returns `(cleaned, removed_chars)`. Two passes: the catalogue-wide frequency
    catches text shared across sites, the per-source frequency catches each
    site's own template — which turns out to be most of it, because a template
    belongs to a website. "Discovered via Michael Page IT" is on 100% of that
    source's postings and 1.5% of the catalogue, so only the second pass can see
    it.

    With no corpus statistics only the head trim applies, which is correct for a
    single ad-hoc call and explicitly not what the catalogue sweep uses.

    Never returns less than `MIN_KEEP_RATIO` of the input. A cleaner that empties
    a posting has destroyed the primary alignment signal, and doing that quietly
    is the failure mode this codebase keeps rediscovering.
    """
    if not text:
        return text or "", 0

    original_len = len(text)
    working = trim_consent_header(text)

    if line_freq and n_docs:
        candidate = _drop_repeated(working, line_freq, n_docs,
                                   MIN_DOCS_TO_BE_TEMPLATE, MAX_DOC_SHARE)
        if len(candidate) >= original_len * MIN_KEEP_RATIO:
            working = candidate

    if source_line_freq and source_n_docs:
        candidate = _drop_repeated(working, source_line_freq, source_n_docs,
                                   MIN_DOCS_PER_SOURCE, 1.0)
        if len(candidate) >= original_len * MIN_KEEP_RATIO:
            working = candidate

    return working, original_len - len(working)


def boilerplate_ratio(text: Optional[str], line_freq: Dict[str, int],
                      n_docs: int) -> float:
    """Share of a posting that is site furniture. A diagnostic, per source."""
    if not text:
        return 0.0
    _cleaned, removed = strip_boilerplate(text, line_freq, n_docs)
    return removed / max(1, len(text))
