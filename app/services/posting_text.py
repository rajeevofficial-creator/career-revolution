"""
Posting text — is the stored text the posting's own body? (D7)

"At least 300 characters" answered this before. It could not tell a posting from
300 characters of search extract, and it hid short postings that were real. The
verdict now names evidence, in any language:

| Verdict | Evidence | Effect |
|---|---|---|
| ``missing``      | no text, or under MIN_BODY_CHARS                       | held, captured |
| ``page_shell``   | a script-required / error / bot-check page, or bare navigation | held, captured |
| ``garbled``      | UTF-8 read as Latin-1 ("fÃ¼r")                         | held, captured |
| ``fragment``     | under FRAGMENT_MAX_CHARS, and starts mid-sentence or ends in "…" (or opens inside a list) | held, captured |
| ``short_no_role``| under MIN_DESCRIPTION_CHARS and nothing about the role | held, captured |
| ``no_role``      | long enough, but no role evidence recognised           | **matched**; captured once if it never was |
| ``None``         | the posting's body                                     | matched |

``no_role`` never holds a job back: headings and phrases are a finite list, and
many of the postings it misses are real (invariant 3 — absence is not evidence).

The verdict is stored in ``JobOpportunity.text_defect`` by an ORM listener
whenever the text changes, so no creation path can skip it, and every reader
(matching, search, retention, market corpus) uses ``has_body()``.
"""
import re
from collections import Counter
from typing import Optional

from sqlalchemy import and_, or_

from app.config import MIN_DESCRIPTION_CHARS

#: Less than this cannot hold a posting; every capture path already drops it.
MIN_BODY_CHARS = 120

#: Verdicts that hold a job back from matching and display.
HELD_DEFECTS = ("missing", "page_shell", "garbled", "fragment", "short_no_role")
NO_ROLE = "no_role"

#: A search extract or teaser is short. Longer text that starts in lower case is
#: usually a page with an icon name in front ("chevron_left Übersicht …").
FRAGMENT_MAX_CHARS = 400
_STARTS_MID_SENTENCE = re.compile(r"[.,;:)/]|[*•-]\s")
_ENDS_CUT = re.compile(r"(?:…|\.\.\.)\W*$")

#: Phrases of pages that are not the posting. Decisive on short text (a bot check
#: is ~500 characters and says "required"); on longer text only when nothing is
#: said about the role, so a posting that mentions JavaScript is never caught.
PAGE_SHELL_MAX_CHARS = 700
NAVIGATION_MAX_CHARS = 1000
PAGE_SHELL = re.compile(
    r"enable\s+javascript|javascript\s+(?:is\s+)?(?:required|disabled|aktivieren)|"
    r"javascript\s+(?:muss|ist)\s+(?:aktiviert|deaktiviert|erforderlich)|activer\s+javascript|abilitare?\s+javascript|"
    r"page\s+(?:not\s+found|introuvable)|seite\s+(?:wurde\s+)?nicht\s+gefunden|pagina\s+non\s+trovata|"
    r"part\s+of\s+this\s+site\s+couldn.t\s+load|access\s+denied|verify\s+(?:that\s+)?you\s+are\s+(?:a\s+)?human|checking\s+your\s+browser|"
    r"unusual\s+traffic|request\s+(?:was\s+)?blocked|service\s+unavailable", re.I)

#: UTF-8 lead bytes read as Latin-1 / Windows-1252, followed by a continuation byte.
_CONT = "\x80-\xbf€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ"
_MOJIBAKE = re.compile(f"[ÃÂ][{_CONT}]|â[{_CONT}]{{2}}|Ã (?=[a-zA-Z ])")


def _has_mojibake(text: str) -> bool:
    return bool(_MOJIBAKE.search(text))


def _bytes(s: str) -> Optional[bytes]:
    out = bytearray()
    for ch in s:
        if ord(ch) < 256:
            out.append(ord(ch))
        else:
            try:
                out += ch.encode("cp1252")
            except UnicodeEncodeError:
                return None
    return bytes(out)


def repair_mojibake(text: Optional[str]) -> Optional[str]:
    """Undo UTF-8 read as Latin-1, sequence by sequence; other text is untouched.

    "Ã " is "à" whose second byte (a no-break space) was collapsed to a space; it
    is repaired only in text that shows the fault elsewhere too.
    """
    if not text or not _has_mojibake(text):
        return text

    def fix(m):
        raw = _bytes(m.group(0))
        try:
            return raw.decode("utf-8") if raw else m.group(0)
        except UnicodeDecodeError:
            return m.group(0)
    out = re.sub(f"[ÂÃ][{_CONT}]|[âÅÄ][{_CONT}]{{1,2}}", fix, text)
    return re.sub(r"Ã (?=[a-zA-Z ])", "à ", out) if out != text else out


def _is_navigation(text: str) -> bool:
    """Short text dominated by one repeated phrase: a menu, not a posting.

    jobs.coop.ch publishes only the title; the stored text of 510 "jobs" was
    "Wird auf einer neuen Registerkarte geöffnet." over and over. Repetition needs
    no phrase list and no language.
    """
    words = re.findall(r"\w+", text.lower())
    if len(text) >= NAVIGATION_MAX_CHARS or len(words) < 8:
        return False
    runs = Counter(tuple(words[i:i + 4]) for i in range(len(words) - 3))
    top = runs.most_common(1)[0][1]
    return top >= 4 and 4 * top / len(words) >= 0.15


def has_role_section(text: str, title: Optional[str] = None) -> bool:
    """A recognised tasks / requirements section with something in it."""
    from app.services.job_refinement import ROLE_ZONES, section_spans
    return any(z in ROLE_ZONES and e - s >= 40 for s, e, z in section_spans(text, title or ""))


def has_role_evidence(text: str, title: Optional[str] = None) -> bool:
    """A recognised tasks/requirements section, or a sentence about the role."""
    from app.services.job_refinement import _ROLE_SENTENCE
    return bool(_ROLE_SENTENCE.search(text)) or has_role_section(text, title)


def best_body(structured: Optional[str], page: Optional[str], title: Optional[str] = None) -> Optional[str]:
    """The posting's body from its JobPosting data and its visible page text.

    Structured data is cleaner and wins — unless it is only a summary. Swisslinx,
    Nordwand and Experis publish one sentence there (164 characters against 2,491
    on the page, 2026-12-02), and capture stored the sentence. It is a summary when
    the page is far longer and says what the structured text does not.
    """
    s, p = (structured or "").strip(), (page or "").strip()
    if len(s) < MIN_BODY_CHARS:
        return p if len(p) >= MIN_BODY_CHARS else (s or None)
    if len(s) >= 1000 or len(p) < 2.5 * len(s) or text_defect(p, title) is not None:
        return s
    if len(s) < FRAGMENT_MAX_CHARS or (has_role_section(p, title) and not has_role_section(s, title)):
        return p
    return s


def text_defect(text: Optional[str], title: Optional[str] = None) -> Optional[str]:
    """Why this text is not the posting's body, or None when it is."""
    t = (text or "").strip()
    if len(t) < MIN_BODY_CHARS:
        return "missing"
    if len(_MOJIBAKE.findall(t)) >= 2:
        return "garbled"
    if len(t) < PAGE_SHELL_MAX_CHARS and PAGE_SHELL.search(t):
        return "page_shell"
    if len(t) < FRAGMENT_MAX_CHARS and (
            t[0].islower() or _STARTS_MID_SENTENCE.match(t) or _ENDS_CUT.search(t)):
        return "fragment"
    if has_role_evidence(t, title):
        return None
    if PAGE_SHELL.search(t) or _is_navigation(t):
        return "page_shell"
    return "short_no_role" if len(t) < MIN_DESCRIPTION_CHARS else NO_ROLE


def is_held(defect: Optional[str]) -> bool:
    return defect in HELD_DEFECTS


def has_body():
    """SQL: this job's text is its posting body, so it may be matched and shown."""
    from app.models.database import JobOpportunity as J
    return and_(J.description.isnot(None),
                or_(J.text_defect.is_(None), J.text_defect.notin_(HELD_DEFECTS)))


def lacks_body():
    from app.models.database import JobOpportunity as J
    return or_(J.description.is_(None), J.text_defect.in_(HELD_DEFECTS))
