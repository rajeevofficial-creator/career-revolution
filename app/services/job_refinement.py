"""
Stage 1c — Refinement. What the posting body *implies* but never states outright.

Stage 1 records the listing. Stage 1b fetches the body. This stage reads that
body a second time and derives everything the source did not put in a field:
seniority from a years-of-experience requirement, a workload from a Swiss
Pensum, a city from an address line, the terms that actually decide whether a
role fits.

Why a separate stage
--------------------
Capture answers "what does this posting say?". Refinement answers "what does
that mean?". They fail differently and are re-run on different occasions — a
parser improvement should be re-runnable over the whole catalogue without
re-fetching 2,583 pages, which is the entire point of storing the body once
(§0.5). `scripts/refine_jobs.py` does exactly that.

The provenance rule, which is the load-bearing part
---------------------------------------------------
This codebase has already been burned by filling blanks. `_detect_job_metadata`
used to default to Permanent / Hybrid / Mid-Senior whenever the text was silent,
and **791 of 800 rows came out "Hybrid"** — invented values that the UI then
filtered on as though they were facts. The lesson recorded in §5 invariant 2 is
that unknown must stay distinguishable from known.

But refusing to fill anything is its own failure: a user filtering for permanent
roles sees 29% of the catalogue, and the 71% that are silent are almost all
permanent. Both behaviours are wrong.

So every derived value carries **how we know it**:

    observed   the posting states it explicitly
    inferred   derived from other evidence IN THIS POSTING
    assumed    a market default, with no evidence in this posting at all

That single field is what makes filling a blank safe. A filter counts `observed`
and `inferred` as real and treats `assumed` exactly like NULL — so an assumption
can never hide a job. The Inspect view shows the value with its status attached,
so "Permanent (assumed — the posting does not say)" is legible rather than a
confident lie.

An `assumed` value therefore only ever helps display and never narrows a result
set. If that stops being true, the 791-Hybrid defect is back.

What this can and cannot reach
------------------------------
Measured over 2,583 live postings, using every evidence route available:

    experience_level   23.2% observed by title
                     + 10.3% inferred from a years-of-experience requirement
                     +  3.1% inferred from a stated salary
                     = 36.6% — and 63.4% of postings carry no seniority
                       evidence of any kind.

That ceiling is a property of what employers publish, not of the parser. It is
the strongest argument for scoring that normalises over present signals rather
than assuming a fixed denominator: no extraction effort will make these fields
dense, so the scorer must stop needing them to be.
"""

import json
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Provenance levels, strongest first. Order matters: a later route must never
# downgrade a field an earlier one settled on better evidence.
OBSERVED = "observed"
INFERRED = "inferred"
ASSUMED = "assumed"

_RANK = {OBSERVED: 3, INFERRED: 2, ASSUMED: 1}

#: Provenance levels a filter may act on. `assumed` is deliberately absent —
#: see the module docstring. Anything that filters on a refined field must
#: import this rather than writing its own list.
FILTERABLE = (OBSERVED, INFERRED)


# ─────────────────────────────────────────────────────────────────────────────
# Vocabularies. All module-level data, extensible without touching control flow
# (§0.1). Non-English postings are first-class inputs, not edge cases.
# ─────────────────────────────────────────────────────────────────────────────

#: Years of experience required. Two patterns because German puts the noun
#: first ("5 Jahre Berufserfahrung") and English puts it last ("5+ years of
#: relevant experience").
#: The `(?<!\d)...(?!\d)` guards are not decoration: without them `\d{1,2}`
#: matched "12" inside "Founded 120 years ago" and reported a 12-year
#: requirement for a company's age.
_YEARS_EN = re.compile(
    r"(?<!\d)(\d{1,2})(?!\d)\s*\+?\s*(?:-|–|to|bis)?\s*(?:(\d{1,2})(?!\d))?\s*(?:\+\s*)?"
    r"(?:years?|yrs?|ans|anni|años)\b[^.;]{0,45}?"
    r"(?:experience|exp\b|expérience|esperienza|experiencia)",
    re.I,
)
_YEARS_DE = re.compile(
    r"(?<!\d)(\d{1,2})(?!\d)\s*(?:-|–|bis)?\s*(?:(\d{1,2})(?!\d))?\s*\+?\s*jahr\w*\s+"
    r"(?:einschlägige\s+)?(?:berufs)?erfahrung",
    re.I,
)

#: Phrases that turn a years-of-experience match into the employer's own
#: history rather than the role's requirement. "Founded 120 years ago, we bring
#: experience" reads as a perfect match without these.
_NOT_A_REQUIREMENT = [
    "ago", "founded", "gegründet", "since 1", "since 2", "seit 1", "seit 2",
    "our history", "unsere geschichte", "anniversary", "jubiläum",
    "we have been", "wir sind seit", "celebrating",
]

#: Years → level. Deliberately coarse: the boundary between 6 and 8 years is not
#: a real distinction, and pretending otherwise would invent precision.
_YEARS_TO_LEVEL: List[Tuple[int, str]] = [
    (2, "Associate"),
    (7, "Mid-Senior Level"),
    (999, "Director"),
]

#: A Swiss Pensum: "80-100%", "60 %", "Pensum 100%". Far more commonly stated
#: than a contract type — 44% of live postings versus 30%.
#: Tried before the single-figure form: in "80-100%" only the SECOND number
#: carries the sign, so a single-figure pattern matches "100%" and reports a
#: full-time role as though the employer had not offered the 80% option.
_PENSUM_RANGE = re.compile(
    r"(\d{2,3})\s*(?:%|prozent)?\s*(?:-|–|—|bis|to)\s*(\d{2,3})\s*(?:%|prozent)",
    re.I,
)
_PENSUM = re.compile(r"(?:pensum[:\s]*)?(\d{2,3})\s*(?:%|prozent)", re.I)

_FULLTIME_WORDS = [
    "full-time", "full time", "fulltime", "vollzeit", "temps plein",
    "tempo pieno", "jornada completa", "100%",
]
_PARTTIME_WORDS = [
    "part-time", "part time", "parttime", "teilzeit", "temps partiel",
    "tempo parziale", "jornada parcial",
]

#: Cities, per market. Data, not logic — a new market is a new key.
#: Ordered longest-first at match time so "st. gallen" beats "gallen".
CITIES_BY_COUNTRY: Dict[str, List[str]] = {
    "Switzerland": [
        "Zurich", "Zürich", "Basel", "Bern", "Berne", "Geneva", "Genève",
        "Genf", "Lausanne", "Lugano", "Winterthur", "Luzern", "Lucerne",
        "St. Gallen", "St.Gallen", "Sankt Gallen", "Zug", "Biel", "Bienne",
        "Aarau", "Baden", "Olten", "Thun", "Chur", "Sion", "Neuchâtel",
        "Neuchatel", "Fribourg", "Freiburg", "Schaffhausen", "Solothurn",
        "Kaiseraugst", "Allschwil", "Pratteln", "Liestal", "Rotkreuz",
        "Wallisellen", "Opfikon", "Glattbrugg", "Dübendorf", "Kloten",
        "Vevey", "Montreux", "Yverdon", "Nyon", "Morges", "Rapperswil",
        "Frauenfeld", "Wil", "Uster", "Horgen", "Baar", "Cham", "Wädenswil",
        "Schlieren", "Regensdorf", "Muttenz", "Reinach", "Arlesheim",
        "Bülach", "Zollikofen", "Ostermundigen", "Köniz", "Sursee",
    ],
    "UAE": [
        "Dubai", "Abu Dhabi", "Sharjah", "Ajman", "Ras Al Khaimah",
        "Fujairah", "Umm Al Quwain", "Al Ain",
    ],
}

#: Contract-type wording. `bare "contract"` stays excluded here for the reason
#: recorded in `_detect_job_metadata`: permanent postings routinely say
#: "employment contract", which flipped real permanent roles to Contract.
_PERMANENT_WORDS = [
    "permanent", "unbefristet", "festanstellung", "dauerstelle", "cdi",
    "open-ended", "indefinite", "durée indéterminée", "feste anstellung",
]
_CONTRACT_WORDS = [
    "fixed-term", "fixed term", "befristet", "temporary contract",
    "contract role", "contract position", "interim", "freelance",
    "contractor", "temporär", "cdd", "durée déterminée", "limited duration",
    "maternity cover", "temporary assignment",
]

#: Terms that are never decision-critical however often they appear. Extracted
#: keywords exist to discriminate between jobs, and a word on every posting
#: discriminates nothing.
_KEYWORD_STOPWORDS = {
    "experience", "team", "work", "working", "role", "position", "company",
    "business", "management", "manager", "years", "skills", "ability",
    "knowledge", "strong", "good", "excellent", "including", "within",
    "across", "support", "development", "environment", "opportunity",
    "candidate", "applicants", "responsibilities", "requirements", "office",
    "customer", "client", "service", "services", "project", "projects",
    "solutions", "solution", "please", "apply", "application", "contact",
    "benefits", "salary", "german", "english", "french", "erfahrung",
    "kenntnisse", "aufgaben", "profil", "unternehmen", "bereich", "arbeiten",
}

# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Refinement:
    """
    Everything Stage 1c derived, with the provenance of each field.

    Values and provenance travel together deliberately. Returning a bare dict
    of values would let a caller persist an assumption indistinguishably from
    an observation, which is precisely the defect this stage exists to avoid.
    """

    values: Dict[str, Any] = field(default_factory=dict)
    provenance: Dict[str, str] = field(default_factory=dict)
    evidence: Dict[str, str] = field(default_factory=dict)

    def set(self, name: str, value: Any, how: str, why: str = "") -> None:
        """Record a value, unless something better already claimed the field."""
        if value in (None, "", []):
            return
        existing = self.provenance.get(name)
        if existing and _RANK[existing] >= _RANK[how]:
            return
        self.values[name] = value
        self.provenance[name] = how
        if why:
            self.evidence[name] = why[:200]

    def filterable(self, name: str) -> bool:
        return self.provenance.get(name) in FILTERABLE


def _kw(text: str, words: List[str]) -> Optional[str]:
    """Whole-token match, returning the term that hit (§5 invariant 4)."""
    for w in words:
        if re.search(r"(?<!\w)" + re.escape(w.lower()) + r"(?!\w)", text):
            return w
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Individual derivations
# ─────────────────────────────────────────────────────────────────────────────


_SENTENCE_END = re.compile(r"[.!?\n\r;•]")


def _sentence_around(text: str, index: int) -> str:
    """
    The sentence containing `index`, lowercased.

    A claim belongs to its sentence. Judging a match on a fixed character window
    instead lets an adjacent sentence veto it — "Founded 120 years ago. The role
    needs 6 years of experience" has both claims within 40 characters of each
    other, and only one of them is about the job.
    """
    start = 0
    for m in _SENTENCE_END.finditer(text[:index]):
        start = m.end()
    end_m = _SENTENCE_END.search(text, index)
    end = end_m.start() if end_m else len(text)
    return text[start:end].lower()


def years_required(text: str) -> Optional[Tuple[int, str]]:
    """
    The years of experience a posting asks for, and the phrase that said so.

    Takes the LOWEST number in a range: "5-8 years" is a threshold of 5, not 8.
    Reading the top of the range would move roles up a seniority band on the
    strength of the employer's wish list rather than its requirement.
    """
    for pattern in (_YEARS_EN, _YEARS_DE):
        for m in pattern.finditer(text):
            try:
                low = int(m.group(1))
            except (TypeError, ValueError):
                continue
            # 30+ years is a typo or a company age, not a requirement.
            if not 0 < low <= 30:
                continue
            # "Founded 120 years ago, we bring experience" is the company's
            # history, not the role's requirement, and scans as a perfect match
            # otherwise. Scoped to the SENTENCE around the match rather than a
            # character window: a fixed window straddles the full stop, so a
            # genuine requirement in the next sentence was suppressed by the
            # company's founding date in the previous one.
            if any(w in _sentence_around(text, m.start()) for w in _NOT_A_REQUIREMENT):
                continue
            return low, m.group(0)[:120]
    return None


def level_from_years(years: int) -> str:
    for threshold, level in _YEARS_TO_LEVEL:
        if years <= threshold:
            return level
    return "Director"


def level_from_salary(salary_range: Optional[str]) -> Optional[str]:
    """
    Seniority implied by pay — the weakest of the three routes, and bounded.

    Only the clearly-high band is used. A low salary says very little (it may be
    part-time, another market, or a monthly figure), so inferring "junior" from
    a small number would be guessing dressed as evidence. A CHF/EUR/USD figure
    above 150,000 does reliably indicate a senior role in every market here.
    """
    if not salary_range:
        return None
    if "/" in salary_range:      # per month / per day — not comparable
        return None
    numbers = [int(n.replace("'", "")) for n in re.findall(r"\d[\d']{3,}", salary_range)]
    if not numbers:
        return None
    top = max(numbers)
    if top >= 200_000:
        return "Director"
    if top >= 150_000:
        return "Mid-Senior Level"
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Seniority Calibration (L1–L4), Action Verb Altitude & Section Multipliers
# ─────────────────────────────────────────────────────────────────────────────

#: Section Priority Multipliers for Capability Weighting:
#: W_i = sum_s(Section_Multiplier_s * (1 + ln(f_{i,s})))
SECTION_MULTIPLIERS: Dict[str, float] = {
    "mission": 2.5,         # Role Purpose / Mission statement / Job Title
    "core": 1.8,            # Key Responsibilities / Mandatory Qualifications
    "nice_to_have": 0.7,    # Nice-to-Have / Desired / Plus
    "boilerplate": 0.5,     # Company intro / benefits footer
}

#: Seniority Tier Mapping (L1 -> L4)
LEVEL_TO_TIER: Dict[str, str] = {
    "Associate": "L1",
    "Mid-Senior Level": "L2",
    "Director": "L3",
    "Executive": "L4",
}

TIER_LABELS: Dict[str, str] = {
    "L1": "L1: Specialist / Analyst",
    "L2": "L2: Manager / Principal",
    "L3": "L3: Director / Head of",
    "L4": "L4: VP / C-Suite",
}

#: L3/L4 Senior / Leadership Action Verbs & Executive Scope Signals (Multilingual EN/DE/FR)
_LEADERSHIP_VERB_PATTERNS = re.compile(
    r"\b("
    r"spearhead\w*|govern\w*|author\w*|architect\w*|steer\w*|champion\w*|"
    r"orchestrat\w*|direct\w*|sponsor\w*|transform\w*|shape\s+the\s+strategy|"
    r"define\s+(?:the\s+)?(?:strategy|vision|roadmap|operating\s+model)|"
    r"p&l(?:\s+accountability|\s+responsibility|\s+ownership)?|"
    r"budget\s+(?:responsibility|accountability|ownership)|budgetverantwortung|"
    r"board-level|c-suite|c-level|executive\s+committee|exco|steering\s+committee|"
    r"geschäftsleitung|vorstand|gesamtverantwortung|strategische\s+steuerung|"
    r"verantworten|steuern|weiterentwickeln\s+der\s+strategie|pilotage\s+stratégique"
    r")\b",
    re.I,
)

#: L1/L2 Junior / Mid Hands-on Execution Action Verbs (Multilingual EN/DE/FR)
_EXECUTION_VERB_PATTERNS = re.compile(
    r"\b("
    r"execute|executing|configure|configuring|code|coding|debug\w*|support\w*|"
    r"assist\w*|test|testing|troubleshoot\w*|maintain\w*|bug\s*fix\w*|"
    r"1st\s+level|2nd\s+level|helpdesk|ticket\s+handling|patch\w*|"
    r"hands-on\s+coding|routine\s+maintenance|mitarbeiten|unterstützen|"
    r"testen|fehlerbehebung|wartung|konfigurieren"
    r")\b",
    re.I,
)

#: Section headings, per zone, as data — extend a list, never the control flow.
#:
#: Zones: the role (mission, core, nice_to_have — scored) and the employer
#: (company = "about us", offer = benefits, contact and how to apply — not
#: scored). D8, 2026-12-02: with only the three role zones, "Über uns" and
#: "Wir bieten" fell into whichever zone preceded them, and an intro at the top
#: landed in *mission*, weighted 2.5×: the employer's self-description was being
#: read as the job's requirements.
SECTION_HEADINGS: Dict[str, List[str]] = {
    "mission": ["role purpose", "your mission", "the mission", "about the role", "about the job",
                "about the position", "position summary", "role overview", "purpose of the role",
                "the role", "your role", "ziel der stelle", "ihre mission", "über die rolle", "die stelle",
                "ihre rolle", "deine rolle", "votre mission", "le poste", "votre rôle", "il ruolo",
                "job description", "stellenbeschreibung", "description du poste", "descrizione del lavoro",
                "how you will contribute", "das erwartet dich", "das erwartet sie"],
    "core": ["key responsibilities", "responsibilities", "your responsibilities", "your tasks", "tasks",
             "what you'll do", "what you will do", "your job", "mandatory qualifications", "requirements",
             "must-haves", "must have", "your profile", "qualifications", "what you bring", "who you are",
             "your skills", "your experience", "ihre aufgaben", "deine aufgaben", "aufgaben", "hauptaufgaben",
             "ihre hauptaufgaben", "deine hauptaufgaben", "ihr aufgabengebiet", "dein aufgabengebiet",
             "anforderungen", "ihr profil", "dein profil", "das bringen sie mit", "das bringst du mit",
             "was sie mitbringen", "was du mitbringst", "ihre kompetenzen", "vos responsabilités",
             "vos missions", "vos tâches", "votre profil", "exigences", "profil recherché", "vos compétences",
             "i tuoi compiti", "il tuo profilo", "requisiti", "mansioni", "about you", "your qualifications",
             "what we're looking for", "what we are looking for", "was wir erwarten", "wir erwarten",
             "das zeichnet sie aus", "das zeichnet dich aus", "ce que vous apportez"],
    "nice_to_have": ["nice to have", "nice-to-have", "preferred qualifications", "desired experience",
                     "desirable", "what counts as a plus", "bonus points", "wünschenswert", "von vorteil",
                     "pluspunkte", "atout", "souhaité", "bonus skills", "nice-to-haves"],
    "company": ["about us", "about the company", "who we are", "our company", "company description",
                "company overview", "über uns", "wir über uns", "das sind wir", "wer wir sind",
                "unser unternehmen", "das unternehmen", "unternehmensprofil", "qui sommes-nous",
                "qui sommes nous", "à propos de nous", "l'entreprise", "notre entreprise", "chi siamo",
                "l'azienda", "our culture", "unsere kultur", "culture and values", "our values"],
    "offer": ["what we offer", "we offer", "our offer", "benefits", "your benefits", "why join us",
              "why us", "why join", "what's in it for you", "wir bieten", "wir bieten ihnen", "wir bieten dir",
              "was wir bieten", "das bieten wir", "das bieten wir dir", "das bieten wir ihnen",
              "unser angebot", "ihre vorteile", "deine vorteile", "warum wir", "nous offrons",
              "ce que nous offrons", "nous vous offrons", "avantages", "vos avantages", "offriamo",
              "contact", "kontakt", "interested?", "interessiert?", "haben wir ihr interesse geweckt",
              "haben wir dein interesse geweckt", "how to apply", "bewerbung", "apply now",
              "jetzt bewerben", "intéressé", "intéressé(e)", "additional information", "zusätzliche informationen"],
}

#: Zones that describe the role — the only text scoring reads.
ROLE_ZONES = ("mission", "core", "nice_to_have")
#: Zones that describe the employer.
EMPLOYER_ZONES = ("company", "offer")


def _heading_alternative(phrase: str) -> str:
    """A heading starts with a capital letter in the text; the same words in the
    middle of a sentence ("… our requirements engineer …") are not a heading."""
    first, rest = phrase[0], phrase[1:]
    body = re.escape(rest).replace(r"\ ", r"\s+")
    if first.isalpha():
        return f"(?:{re.escape(first.upper())}(?i:{body}))"
    return f"(?i:{re.escape(phrase)})"


# Captured text is flattened (no newlines), so a heading is recognised by what
# surrounds it: the start, a line break, sentence punctuation, a bullet or
# markdown before it; a colon, bullet, line break or a capitalised word after it.
_HEADING_LEAD = (r"(?:(?<=^)|(?<=[\n.!?;:)•*])|(?<=[.!?;:)•*]\s)|(?<=\s{2}))"
                 r"\s*(?:#{1,4}\s*|\*\*|__)?")
_HEADING_TRAIL = r"(?=\s*(?:[:•*–\-]|\*\*|__|\n|$)|\s+[A-ZÄÖÜÀÂÉÈÊÎÔÛÇ0-9•*–\-])"

SECTION_HEADING_RES: Dict[str, "re.Pattern"] = {
    zone: re.compile(_HEADING_LEAD + "(" + "|".join(
        _heading_alternative(p) for p in sorted(phrases, key=len, reverse=True)) + ")" + _HEADING_TRAIL)
    for zone, phrases in SECTION_HEADINGS.items()
}

#: Untitled text (no heading above it) is assigned sentence by sentence: a
#: sentence about the employer or the package is employer text unless it also
#: speaks about the role ("Wir sind ein kleines Team und suchen …").
_COMPANY_SENTENCE = re.compile(
    r"\b(?:wir\s+sind\s+(?:ein|eine|der|die|das)|we\s+are\s+(?:a|an|the)\b|we['’]re\s+(?:a|an)\b|"
    r"unser\s+unternehmen|das\s+unternehmen|gegründet|founded\s+in|seit\s+(?:über\s+)?\d{2,4}|"
    r"since\s+\d{4}|mitarbeitende[n]?\s+(?:weltweit|an\s+\d+)|employees\s+(?:worldwide|in\s+\d+|across)|"
    r"leading\s+(?:provider|company|manufacturer|supplier)|führende[rn]?\s+(?:anbieter|unternehmen|hersteller)|"
    r"nous\s+sommes\s+(?:un|une|le|la)|fondée?\s+en|leader\s+(?:mondial|suisse|européen)|siamo\s+(?:un|una)|"
    r"ist\s+(?:ein|eine)\s+(?:\w+\s+){0,3}?\w*(?:unternehmen|konzern|gruppe|firma|anbieter|hersteller|organisation|institution|spital|bank)\b|"
    r"is\s+(?:a|an|one\s+of\s+the)\s+(?:\w+\s+){0,3}?(?:company|group|provider|manufacturer|firm|organisation|organization|employer|bank|leader)s?\b|"
    r"est\s+(?:un|une|l['’]un)\s+(?:\w+\s+){0,3}?(?:entreprise|société|groupe|fournisseur|leader|employeur)s?\b)",
    re.I)
_OFFER_SENTENCE = re.compile(
    r"\b(?:wir\s+bieten|we\s+offer|nous\s+(?:vous\s+)?offrons|offriamo|ferientage|wochen\s+ferien|"
    r"ferienwochen|weeks?\s+of\s+(?:paid\s+)?(?:vacation|holiday)|vacation\s+days|jours\s+de\s+(?:vacances|congé)|"
    r"attraktive\s+(?:anstellungsbedingungen|sozialleistungen|vergütung)|attractive\s+(?:salary|benefits|compensation)|"
    r"fringe\s+benefits|weitere\s+auskünfte|further\s+information|bewerbungsunterlagen|application\s+documents|"
    r"apply\s+online|jetzt\s+online\s+bewerben)",
    re.I)
_ROLE_SENTENCE = re.compile(
    r"\b(?:suchen\s+wir|wir\s+suchen|we\s+are\s+(?:looking|seeking|hiring)|we['’]re\s+(?:looking|hiring)|"
    r"recherchons|cerchiamo|in\s+dieser\s+(?:funktion|rolle|position)|in\s+this\s+role|you\s+will|"
    r"sie\s+werden|du\s+wirst|your\s+role|ihre\s+aufgabe|deine\s+aufgabe|vous\s+serez|"
    r"you\s+(?:have|bring|hold)|experience\s+(?:in|with|of)|degree\s+in|responsible\s+for|required|"
    r"sie\s+(?:haben|verfügen|bringen)|du\s+(?:hast|verfügst|bringst)|erfahrung\s+(?:in|im|mit)|"
    r"abgeschlossene\s+(?:ausbildung|lehre|berufslehre|studium)|verantwortlich\s+für|"
    r"vous\s+(?:avez|disposez|êtes\s+titulaire)|expérience\s+(?:en|dans)|responsable\s+de|"
    r"essential|mandatory|erforderlich|vorausgesetzt|zwingend|requis|indispensable)",
    re.I)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\s+(?=[•*]\s)")


def compute_action_verb_altitude(title: str, body: str) -> Dict[str, Any]:
    """
    Analyze a job description for Action Verb Weighting (Junior/Mid execution verbs
    vs. Senior/Leadership governance verbs) to calibrate seniority depth.

    Returns:
      - leadership_hits: list of matched senior/leadership verbs & scope phrases
      - execution_hits: list of matched junior/mid execution verbs
      - altitude_score: float in [-1.0, +1.0] (+1.0 = pure executive/strategic, -1.0 = pure hands-on execution)
      - implied_level: Optional["Director" | "Mid-Senior Level" | "Associate"] when verb evidence is strong
    """
    full_text = f"{title or ''}\n{body or ''}"
    lead_matches = [m.group(0).lower() for m in _LEADERSHIP_VERB_PATTERNS.finditer(full_text)]
    exec_matches = [m.group(0).lower() for m in _EXECUTION_VERB_PATTERNS.finditer(full_text)]

    lead_count = len(lead_matches)
    exec_count = len(exec_matches)
    total = lead_count + exec_count

    if total == 0:
        altitude = 0.0
    else:
        # Leadership phrases carry 1.35x weight because "support" or "execute" can appear
        # once in corporate prose even in senior roles
        weighted_lead = lead_count * 1.35
        altitude = round((weighted_lead - exec_count) / (weighted_lead + exec_count), 2)
        altitude = max(-1.0, min(1.0, altitude))

    implied_level: Optional[str] = None
    if lead_count >= 3 and altitude >= 0.35:
        implied_level = "Director"
    elif lead_count >= 1 and altitude >= 0.10:
        implied_level = "Mid-Senior Level"
    elif exec_count >= 4 and lead_count == 0 and altitude <= -0.60:
        implied_level = "Associate"

    return {
        "leadership_count": lead_count,
        "execution_count": exec_count,
        "leadership_verbs": list(dict.fromkeys(lead_matches))[:8],
        "execution_verbs": list(dict.fromkeys(exec_matches))[:8],
        "altitude_score": altitude,
        "implied_level": implied_level,
    }


# ── Title seniority: one rule, read by calibration, scoring and eligibility ──
#
# Ordered levels, from the TITLE only (§5 invariant 5). Before this, entry-level
# words were checked last and "graduate", "absolvent" and "berufseinsteiger" were
# not recognised at all: EY "Tax Consultant (Graduate)" calibrated as Mid-Senior
# and was prepared — and submitted — with an executive CV for a Director-level
# candidate. Scoring and eligibility had their own, different token sets, and
# treated "manager" or "lead" as the same level as "director".
#
# It produces the SAME standard vocabulary as everything else — LinkedIn's
# experience levels, mapped to the L1–L4 tiers by LEVEL_TO_TIER — so there is one
# seniority scale in the system, not a second one beside it. Rules are checked
# in the order listed; the first that matches decides.
_TITLE_LEVEL_RULES: List[Tuple[str, "re.Pattern"]] = [
    ("Executive", re.compile(r"(?<![a-z])(chief|cio|cto|cdo|ciso|coo|ceo|cfo|chro|vp|vice[\s-]+president|svp|evp|"
                             r"managing\s+director|geschäftsführer\w*|vorstand\w*|directeur\s+général)(?![a-z])", re.I)),
    ("Director", re.compile(r"(?<![a-z])(director|direktor\w*|directeur|direttore|head(?:\s+of)?|global\s+head|"
                            r"bereichsleiter\w*|abteilungsleiter\w*|leiter\w*|leitung|responsable)(?![a-z])", re.I)),
    # Entry words outrank manager/senior: "Junior Project Manager" is junior.
    ("Associate", re.compile(r"(?<![a-z])(junior|jr\.?|intern|internship|trainee|graduate|graduates|apprentice\w*|"
                             r"working\s+student|werkstudent\w*|praktik\w*|absolvent\w*|berufseinsteiger\w*|"
                             r"lehrling|lehrstelle|stagiaire|entry[\s-]+level|einsteiger\w*)(?![a-z])", re.I)),
    ("Mid-Senior Level", re.compile(r"(?<![a-z])(manager\w*|principal|lead|leader|teamleiter\w*|architect|partner|"
                                    r"senior|sr\.?)(?![a-z])", re.I)),
    # LinkedIn's own "Associate" level — after Mid-Senior, so "Senior Associate"
    # stays Mid-Senior, as it did before this rule was consolidated.
    ("Associate", re.compile(r"(?<![a-z])associate(?![a-z])", re.I)),
]


def title_seniority_level(title: Optional[str]) -> Optional[str]:
    """The experience level the TITLE states, in the standard vocabulary
    (Associate / Mid-Senior Level / Director / Executive). None when the title
    states no level — never a guess (§5 invariant 2)."""
    t = (title or "").lower()
    if not t:
        return None
    # An assistant TO an executive is not one: "Executive Assistant to CFO",
    # "Assistant CFO", "Direktionsassistent/in des Geschäftsführers" all read as
    # L4 on the word they name. Measured on the catalogue, 2026-11-30.
    supports_a_leader = _ASSISTANT_ROLE.search(t) is not None
    # A deputy to an executive is a director-level role, not the executive.
    deputy = _DEPUTY_ROLE.search(t) is not None
    for level, pat in _TITLE_LEVEL_RULES:
        if supports_a_leader and level in ("Executive", "Director"):
            continue
        if deputy and level == "Executive":
            if pat.search(t):
                return "Director"
            continue
        if pat.search(t):
            return level
    return None


_DEPUTY_ROLE = re.compile(
    r"(?<![a-z])(deputy|stellvertret\w*|stv\.?|adjoint\w*|vice[\s-]+(?!president))(?![a-z])", re.I)

_ASSISTANT_ROLE = re.compile(
    r"(?<![a-z])(assistant|assistent\w*|assistenz\w*|direktionsassist\w*|sekretär\w*|secretary|"
    r"secrétaire|office\s+manager|pa\s+to)(?![a-z])", re.I)


#: Tier ordinal -> level, the inverse of LEVEL_TO_TIER (L1..L4 -> 1..4).
TIER_TO_LEVEL: Dict[int, str] = {int(tier[1:]): level for level, tier in LEVEL_TO_TIER.items()}


def title_seniority_rank(title: Optional[str]) -> Optional[int]:
    """The title's standard tier as an ordinal: 1 (L1) .. 4 (L4), or None."""
    level = title_seniority_level(title)
    return int(LEVEL_TO_TIER[level][1:]) if level else None


def calibrate_seniority_tier(
    title: str,
    body: str,
    experience_level: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Combine Title Seniority Tags (L1–L4) + Action Verb Weighting to produce a
    calibrated seniority tier for any job posting.
    """
    inferred_title_level = title_seniority_level(title)

    verb_info = compute_action_verb_altitude(title, body)
    eff_level = experience_level or inferred_title_level or verb_info.get("implied_level") or "Mid-Senior Level"
    tier = LEVEL_TO_TIER.get(eff_level, "L2")

    # Guard against "Title-Inflated" Manager roles that are 85%+ hands-on execution
    # with zero governance/budget/strategy signals
    is_execution_heavy = (
        verb_info["execution_count"] >= 4
        and verb_info["leadership_count"] == 0
        and verb_info["altitude_score"] <= -0.5
    )
    if tier == "L3" and is_execution_heavy:
        tier = "L2"

    return {
        "seniority_tier": tier,
        "seniority_label": TIER_LABELS.get(tier, "L2: Manager / Principal"),
        "experience_level": eff_level,
        "verb_altitude_score": verb_info["altitude_score"],
        "leadership_verbs": verb_info["leadership_verbs"],
        "execution_verbs": verb_info["execution_verbs"],
        "is_execution_heavy": is_execution_heavy,
    }


def section_spans(body: str, title: str = "") -> List[Tuple[int, int, str]]:
    """(start, end, zone) spans covering `body`, in order.

    Headed text takes its heading's zone. Untitled text — before the first
    heading, or the whole posting when it has none — is split into sentences:
    employer sentences go to `company` / `offer`, the rest is role text, marked
    `untitled` for the caller to place. A sentence naming the job's own
    `title` is never employer text (a page header often runs into the
    company's first sentence with no full stop between them).
    """
    # Captured text often carries escaped markdown ("\*\*Why Join us?\*\*"),
    # which hides bullets and headings. Same-length substitution, so every
    # offset found in `work` is an offset in `body`.
    text = (body or "").replace("\\*", " *").replace("\\-", " -")
    title_l = " ".join((title or "").lower().split())
    marks: List[Tuple[int, str]] = []
    for zone, rx in SECTION_HEADING_RES.items():
        marks.extend((m.start(1), zone) for m in rx.finditer(text))
    marks.sort()
    heads: List[Tuple[int, str]] = []
    for pos, zone in marks:
        if heads and pos - heads[-1][0] < 3:      # one heading matched by two zones
            continue
        heads.append((pos, zone))

    spans: List[Tuple[int, int, str]] = []
    untitled_end = heads[0][0] if heads else len(text)
    pos = 0
    for piece in _SENTENCE_SPLIT.split(text[:untitled_end]):
        start = text.find(piece, pos)
        if start < 0 or not piece.strip():
            continue
        end = start + len(piece)
        if _ROLE_SENTENCE.search(piece) or (title_l and title_l in piece.lower()):
            zone = "untitled"
        elif _COMPANY_SENTENCE.search(piece):
            zone = "company"
        elif _OFFER_SENTENCE.search(piece):
            zone = "offer"
        else:
            zone = "untitled"
        spans.append((start, end, zone))
        pos = end
    for i, (start, zone) in enumerate(heads):
        end = heads[i + 1][0] if i + 1 < len(heads) else len(text)
        if zone not in EMPLOYER_ZONES:
            spans.append((start, end, zone))
            continue
        # An employer section ends at the first sentence about the role: a
        # heading list never covers every site, and an unrecognised "Job
        # description" after "Company description" must not be swallowed.
        cut = end
        p = start
        for piece in _SENTENCE_SPLIT.split(text[start:end]):
            at = text.find(piece, p)
            if at < 0:
                continue
            if at > start and _ROLE_SENTENCE.search(piece):
                cut = at
                break
            p = at + len(piece)
        spans.append((start, cut, zone))
        if cut < end:
            spans.append((cut, end, "untitled"))

    # Degrade safely: employer text never takes more than half a posting. Past
    # that, the headings are more likely misread than the posting mostly about
    # the employer — keep only sentence-level employer text.
    employer = sum(b - a for a, b, z in spans if z in EMPLOYER_ZONES)
    if text and employer > 0.5 * len(text):
        spans = [(a, b, z if (z not in EMPLOYER_ZONES or not any(a == h for h, _ in heads)) else "untitled")
                 for a, b, z in spans]
    return sorted(spans)


def segment_job_sections(title: str, body: str) -> Dict[str, str]:
    """
    Segment a posting into zones (lower-cased text per zone):
      - mission (2.5x): title + role purpose
      - core (1.8x): responsibilities and mandatory qualifications
      - nice_to_have (0.7x): desired experience
      - company / offer (not scored): about the employer; benefits, contact,
        how to apply
    Multilingual headings (`SECTION_HEADINGS`) first; untitled employer
    sentences are recognised by content; remaining untitled text is role text —
    the intro when the posting has headings, otherwise split by position
    (top 20% mission, middle 65% core, last 15% nice-to-have).
    """
    clean_body = (body or "").strip()
    sections: Dict[str, List[str]] = {z: [] for z in ROLE_ZONES + EMPLOYER_ZONES}
    sections["mission"].append(title or "")
    if not clean_body:
        return {k: "\n".join(v).lower() for k, v in sections.items()}

    spans = section_spans(clean_body, title)
    untitled = " ".join(clean_body[a:b] for a, b, z in spans if z == "untitled").strip()
    for a, b, z in spans:
        if z in sections:
            sections[z].append(clean_body[a:b])

    has_role_heading = any(z in ROLE_ZONES for _, _, z in spans)
    if untitled:
        if has_role_heading:
            sections["mission"].append(untitled)   # the intro before the first role heading
        else:
            n = len(untitled)
            p1 = max(150, int(n * 0.20))
            p2 = max(p1 + 100, int(n * 0.85))
            sections["mission"].append(untitled[:p1])
            sections["core"].append(untitled[p1:p2])
            sections["nice_to_have"].append(untitled[p2:])

    return {k: "\n".join(v).lower() for k, v in sections.items()}


def role_text(body: str, title: str = "") -> str:
    """The posting without its employer text (company, offer) — what scoring
    and eligibility read. Original case; the whole body when nothing is
    recognised as employer text."""
    text = body or ""
    keep = [text[a:b] for a, b, z in section_spans(text, title) if z not in EMPLOYER_ZONES]
    keep = [k.replace("\\*", "*") for k in keep]
    out = " ".join(p.strip() for p in keep if p.strip())
    return out or text


def score_capability_in_sections(
    sections: Dict[str, str],
    patterns: List[str],
    idf: float = 1.0,
) -> Dict[str, Any]:
    """
    Calculate Priority Weight W_i for a capability across a job's sections:
      W_i = sum_{s in {mission, core, nice_to_have}} Section_Multiplier_s * (1 + ln(f_{i,s})) * idf
      - Role Purpose / Mission statement: Multiplier = 2.5x
      - Key Responsibilities / Mandatory Qualifications: Multiplier = 1.8x
      - Nice-to-Have / Desired Experience: Multiplier = 0.7x
    """
    compiled = []
    for p in patterns:
        try:
            compiled.append(re.compile(p, re.I))
        except re.error:
            continue

    if not compiled:
        return {"matched": False, "weight": 0.0, "primary_section": None, "section_hits": {}}

    section_hits: Dict[str, int] = {}
    raw_weight = 0.0
    primary_section: Optional[str] = None
    best_mult = 0.0

    for sec_name in ("mission", "core", "nice_to_have"):
        sec_text = sections.get(sec_name) or ""
        if not sec_text:
            continue
        freq = sum(len(pat.findall(sec_text)) for pat in compiled)
        if freq > 0:
            section_hits[sec_name] = freq
            mult = SECTION_MULTIPLIERS[sec_name]
            # Dampened log frequency so 10 mentions in footer never beat 1 mention in Mission
            tf_factor = 1.0 + math.log(freq)
            raw_weight += mult * tf_factor
            if mult > best_mult:
                best_mult = mult
                primary_section = sec_name

    if not section_hits:
        return {"matched": False, "weight": 0.0, "primary_section": None, "section_hits": {}}

    final_weight = round(raw_weight * max(0.5, idf), 2)
    return {
        "matched": True,
        "weight": final_weight,
        "primary_section": primary_section,
        "section_multiplier": best_mult,
        "section_hits": section_hits,
    }


def workload(text: str) -> Optional[Tuple[str, str, str]]:
    """
    (employment_type, workload_pct, evidence) from a Swiss Pensum or an
    explicit full/part-time statement.

    A Pensum is a different axis from permanent-vs-contract, and conflating them
    is why work mode looked mysteriously sparse: a posting saying "80-100%" is
    telling you the workload, not the contract type and not whether it is hybrid.
    """
    m = _PENSUM_RANGE.search(text) or _PENSUM.search(text)
    if m:
        low = int(m.group(1))
        high = int(m.group(2)) if m.lastindex and m.lastindex >= 2 and m.group(2) else low
        if low > high:
            low, high = high, low
        if 10 <= low <= 100 and 10 <= high <= 100:
            pct = f"{low}-{high}%" if high != low else f"{low}%"
            # The band's TOP decides the type: an "80-100%" role can be done
            # full-time, and calling it part-time would hide it from anyone
            # filtering for full-time work.
            kind = "Full-time" if high >= 90 else "Part-time"
            return kind, pct, m.group(0)[:60]

    hit = _kw(text, _PARTTIME_WORDS)
    if hit:
        return "Part-time", "", hit
    hit = _kw(text, _FULLTIME_WORDS)
    if hit:
        return "Full-time", "", hit
    return None


def city_in(text: str, country: Optional[str]) -> Optional[Tuple[str, str]]:
    """
    The city this role sits in, searched within the country we crawled.

    `location` is 88% the bare crawl country, which cannot distinguish Basel
    from Geneva — a two-hour difference that decides whether a job is worth
    applying for. The city is usually in the body; nothing was reading it.

    Restricting the search to the crawl country's list is what stops "Bern"
    matching a German "Bernburg" or a US "Berne, Indiana".
    """
    names = CITIES_BY_COUNTRY.get(country or "", [])
    if not names:
        # Unknown market: search every list rather than returning nothing, but
        # a cross-market hit is weaker evidence and the caller sees `inferred`.
        names = [c for lst in CITIES_BY_COUNTRY.values() for c in lst]
    for name in sorted(names, key=len, reverse=True):
        if re.search(r"(?<!\w)" + re.escape(name.lower()) + r"(?!\w)", text):
            return name, name
    return None


def contract_type(text: str) -> Optional[Tuple[str, str]]:
    """Permanent or Contract, only where the posting says so."""
    hit = _kw(text, _CONTRACT_WORDS)
    if hit:
        return "Contract", hit
    hit = _kw(text, _PERMANENT_WORDS)
    if hit:
        return "Permanent", hit
    return None


def term_frequencies(text: str) -> Dict[str, int]:
    """
    Candidate terms in one posting, with their counts and original casing kept
    for acronyms and product names.

    Two token shapes, both open-ended on purpose. Matching against a closed
    vocabulary of known skills could only ever find what someone already thought
    of, which is the brittleness the whole matching rework exists to remove.
    """
    tf: Dict[str, int] = {}
    if not text:
        return tf

    # Acronyms and product names, from the ORIGINAL casing: ITIL, SAP, GDPR,
    # ServiceNow, S4HANA, HF/FH.
    for tok in re.findall(r"\b[A-Z][A-Za-z0-9+#./-]{1,24}\b", text):
        if len(tok) < 3:
            continue
        if tok.isupper() or re.search(r"[A-Z0-9]", tok[1:]):
            tf[tok] = tf.get(tok, 0) + 1

    for tok in re.findall(r"\b[a-zà-ÿ][a-zà-ÿ0-9+#.-]{4,24}\b", text.lower()):
        tf[tok] = tf.get(tok, 0) + 1

    return tf


def build_document_frequency(texts) -> Tuple[Dict[str, int], int]:
    """
    How many postings each term appears in — the corpus statistic that makes a
    keyword list discriminating instead of merely frequent.

    Built once over the catalogue, then reused for every job. Cheap: one pass
    over text already in memory.
    """
    df: Dict[str, int] = {}
    n = 0
    for text in texts:
        n += 1
        for term in set(t.lower() for t in term_frequencies(text)):
            df[term] = df.get(term, 0) + 1
    return df, n


#: A term appearing in more than this share of ALL postings describes the job
#: market, not this job. Set here rather than tuned per language: function words
#: ("einem", "through", "sowie") saturate the corpus in every language at once,
#: which is why a corpus statistic beats a hand-written stopword list — it never
#: needs a new entry when a French source is added.
MAX_DOCUMENT_SHARE = 0.14


def decision_keywords(
    text: str,
    df: Optional[Dict[str, int]] = None,
    n_docs: int = 0,
    limit: int = 20,
) -> List[str]:
    """
    The terms in a posting that actually discriminate between roles.

    Scored as term frequency against inverse document frequency: common in THIS
    posting, uncommon across the catalogue. Without the corpus half, a purely
    frequency-based list returned "their", "through", "einem", "sowie" and
    "unserer" alongside the real signal — words that appear in every posting and
    therefore separate nothing.

    Falls back to frequency-only when no corpus statistics are supplied, which
    is adequate for a single ad-hoc call and explicitly not what the catalogue
    pass uses.

    This is a stopgap with a known successor: BM25 over an FTS5 index scores the
    same relationship properly and at query time, against the actual query.
    These stored terms exist so the Inspect view can show what a posting is
    about, and so a first-pass profile-to-job comparison has something to
    compare.
    """
    tf = term_frequencies(text)
    if not tf:
        return []

    scored: List[Tuple[float, str]] = []
    for term, count in tf.items():
        low = term.lower()
        if low in _KEYWORD_STOPWORDS:
            continue
        if df and n_docs:
            seen_in = df.get(low, 0)
            if seen_in > n_docs * MAX_DOCUMENT_SHARE:
                continue
            # +2 so a term unique to one posting does not dominate on rarity
            # alone; a hapax is as often a typo as a differentiator.
            idf = math.log(n_docs / (seen_in + 2))
            weight = count * idf
        else:
            if count < 2:
                continue
            weight = float(count)
        # An acronym or product name carries more decision weight than a
        # lowercase word of the same rarity.
        if term.isupper() or re.search(r"[A-Z0-9]", term[1:]):
            weight *= 1.4
        scored.append((weight, term))

    scored.sort(key=lambda ws: (-ws[0], ws[1]))

    out: List[str] = []
    seen: set = set()
    for _w, term in scored:
        if term.lower() in seen:
            continue
        seen.add(term.lower())
        out.append(term)
        if len(out) >= limit:
            break
    return out


# ─────────────────────────────────────────────────────────────────────────────
# The pass itself
# ─────────────────────────────────────────────────────────────────────────────


def refine(
    title: str,
    description: Optional[str],
    country: Optional[str] = None,
    salary_range: Optional[str] = None,
    existing_level: Optional[str] = None,
    market_defaults: bool = True,
    df: Optional[Dict[str, int]] = None,
    n_docs: int = 0,
) -> Refinement:
    """
    Derive everything the body supports, each value tagged with how we know it.

    `existing_level` is the seniority already read from the title in Stage 1.
    It is passed in rather than recomputed so this stage cannot disagree with
    the title reader about the same job — one rule, one implementation (§5
    invariant 12).
    """
    r = Refinement()
    body = description or ""
    text = f"{title or ''}\n{body}".lower()

    # --- Seniority ----------------------------------------------------------
    # Route 1: the title said so. Strongest, and already computed.
    if existing_level:
        r.set("experience_level", existing_level, OBSERVED, "stated in the title")

    # Route 2: a years-of-experience requirement in the body.
    yrs = years_required(body)
    if yrs:
        years, phrase = yrs
        r.set("experience_level", level_from_years(years), INFERRED,
              f"asks for {years} years — {phrase}")

    # Route 3: the salary band. Weakest, and only upward.
    lvl = level_from_salary(salary_range)
    if lvl:
        r.set("experience_level", lvl, INFERRED, f"implied by pay {salary_range}")

    # Route 4: Action Verb Altitude (Senior/Leadership governance verbs vs. Execution verbs).
    verb_info = compute_action_verb_altitude(title, body)
    if verb_info.get("implied_level"):
        r.set(
            "experience_level",
            verb_info["implied_level"],
            INFERRED,
            f"action-verb altitude {verb_info['altitude_score']:+.2f} "
            f"(leadership={verb_info['leadership_count']}, execution={verb_info['execution_count']})",
        )

    # --- Workload / employment type -----------------------------------------
    wl = workload(text)
    if wl:
        kind, pct, why = wl
        r.set("employment_type", kind, OBSERVED, why)
        if pct:
            r.set("workload_pct", pct, OBSERVED, why)
    elif market_defaults:
        # An unstated workload is full-time almost everywhere. Recorded as an
        # assumption so no filter may act on it.
        r.set("employment_type", "Full-time", ASSUMED,
              "not stated; full-time is the market default")

    # --- Contract type ------------------------------------------------------
    ct = contract_type(text)
    if ct:
        kind, why = ct
        r.set("job_type", kind, OBSERVED, why)
    elif market_defaults:
        r.set("job_type", "Permanent", ASSUMED,
              "not stated; permanent is the market default")

    # --- City ---------------------------------------------------------------
    ct2 = city_in(text, country)
    if ct2:
        name, why = ct2
        r.set("city", name, OBSERVED, f"named in the posting: {why}")

    # --- Decision keywords --------------------------------------------------
    kws = decision_keywords(body, df=df, n_docs=n_docs)
    if kws:
        r.set("keywords", kws, OBSERVED, f"{len(kws)} terms from the posting body")

    return r


def apply_refinement(job, r: Refinement, overwrite_assumed: bool = True) -> List[str]:
    """
    Write a refinement onto a JobOpportunity, and report what changed.

    Fill-only against real evidence: an existing value is never replaced by an
    `assumed` one, and never cleared. `overwrite_assumed` allows a re-run with a
    better parser to upgrade a field that currently holds only an assumption —
    which is the whole reason refinement is re-runnable.
    """
    changed: List[str] = []
    prov: Dict[str, str] = {}
    if job.field_provenance:
        try:
            prov = json.loads(job.field_provenance) or {}
        except (ValueError, TypeError):
            prov = {}

    for name, value in r.values.items():
        how = r.provenance[name]
        column = "decision_keywords" if name == "keywords" else name
        if not hasattr(job, column):
            continue

        current = getattr(job, column)
        current_how = prov.get(name)

        if current not in (None, "", []):
            if current_how is None:
                # A value written before provenance tracking existed. Every
                # writer of these columns sets them only on a positive keyword
                # hit — the defaulting behaviour was removed long ago — so the
                # value IS an observation and is recorded as one. Leaving it
                # unlabelled would show `[None]` in the Inspect view on 745
                # jobs, which reads as "we don't know how we know this".
                prov[name] = OBSERVED
                changed.append(f"{name} provenance backfilled ({OBSERVED})")
                continue
            # Replace an existing value only with strictly better evidence —
            # never downgrade a fact to an assumption.
            if not overwrite_assumed:
                continue
            if _RANK[how] <= _RANK[current_how]:
                continue

        setattr(job, column, json.dumps(value) if name == "keywords" else value)
        prov[name] = how
        changed.append(f"{name}={value if name != 'keywords' else len(value)} ({how})")

    if changed:
        job.field_provenance = json.dumps(prov)
    return changed
