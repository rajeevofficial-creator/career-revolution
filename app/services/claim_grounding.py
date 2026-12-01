"""
Claim Grounding — a deterministic check that generated documents stay truthful.

The LLM critic is asked to spot fabricated claims. Even once it is given the
master data (it was not, for a long time), asking a model to police its own
output is a weak guarantee: it is the same kind of reasoning that produced the
text. This module is the backstop that needs no model and cannot be persuaded.

What it caught on a real generated cover letter
----------------------------------------------
For a hospitality role, the generator asserted:

    "deploying Guest Experience Technology..."          not in the profile
    "alignment with EFTA Swiss Regulations and GDPR"    EFTA Swiss Regulations
                                                        is not a real framework
    "advanced Cybersecurity frameworks"                 not in the profile
    "integrating Property Management Systems (PMS)"     the profile has the bare
                                                        token PMS; the expansion
                                                        to hotel software was
                                                        invented to fit the job

All of these are flagged here for free, without an API call.

Two severities, calibrated against a real document
--------------------------------------------------
**hard** — blocks approval. Only two kinds qualify, because only these are
*specific and falsifiable*:

  ``credential``  a named regulation, standard or certification (GDPR, EFTA,
                  ITIL, Six Sigma). Either you hold it or you do not.
  ``expansion``   an acronym the profile holds, expanded into something the
                  profile does not support ("PMS" to "Property Management
                  Systems"). This manufactures a checkable claim out of an
                  ambiguous token.

**soft** — advisory, passed to the LLM audit and shown to the user, never
blocking on its own:

  ``acronym``     an ungrounded general acronym (GRC, NPV, IRR). Usually a real
                  capability the profile simply does not record, so blocking on
                  it would stop every generation. Worth surfacing, because it
                  tells the user their profile is thinner than their CV.
  ``phrase``      an ungrounded capitalised phrase. A letter must name the
                  employer, and describing *their* business is not a claim about
                  the candidate.

Calibration matters more than coverage here. The first version made all
ungrounded acronyms hard and produced 11 blocking findings on a letter that was
mostly accurate — a gate that blocks everything gets switched off, and then it
protects nothing.

Matching is whole-token, always (§5 invariant 4). `"pms" in text` also matches
inside unrelated words and `"pos"` matches "post", "position", "proposed" — an
earlier manual spot-check of this very problem reported a fabricated claim as
verified because it used substring matching.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set

logger = logging.getLogger(__name__)

# ── Credential-shaped terms ──────────────────────────────────────────────────
# Regulations, standards, frameworks and certifications. A document claiming one
# of these is making a verifiable factual assertion, so an ungrounded hit is a
# hard finding regardless of how it is phrased.
KNOWN_CREDENTIAL_TERMS = {
    # data protection / regulatory
    "gdpr", "ccpa", "hipaa", "sox", "mifid", "finma", "efta", "nis2",
    "dora", "pci-dss", "fedramp", "revdsg", "dsgvo", "basel iii",
    # standards / frameworks
    "itil", "itil4", "togaf", "cobit", "iso27001", "iso 27001", "iso9001",
    "iso 9001", "cmmi", "nist", "prince2", "pmp", "six sigma", "safe agile",
    # certifications
    "cissp", "cisa", "cism", "ccna", "ccnp", "csm", "pspo",
    "rgpd",
}

#: One instrument, several names — the SAME regulation or standard as it is
#: called in another language or spelling. Data, not logic (§0.1): add a row,
#: never a branch. Strictly equivalence: Switzerland's revDSG/nDSG is a
#: different law from the GDPR and is deliberately NOT listed as one.
#: Motivated 2026-11-30: German letters to Opacc and Stämpfli wrote "DSGVO" for
#: the candidate's genuine GDPR experience and were held as ungrounded.
_EQUIVALENT_GROUPS = [
    {"gdpr", "dsgvo", "rgpd"},
    {"iso27001", "iso 27001"},
    {"iso9001", "iso 9001"},
    {"itil", "itil4"},
]
CREDENTIAL_EQUIVALENTS = {t: g - {t} for g in _EQUIVALENT_GROUPS for t in g}

# Single ambiguous tokens deliberately EXCLUDED, with the reason, so nobody
# re-adds them and reintroduces the false positives:
#   "basel"  the user lives near Basel; the city is not Basel III
#   "six"    matches the bare number; only "six sigma" is a framework
#   "safe"   ordinary English; only "safe agile" is the framework
#   "iso"    a prefix, not a standard - it needs its number
#   "pci"    too short and generic alone; "pci-dss" is the standard
#   "scrum" / "lean" / "kanban" / "azure"  common enough in IT prose to be noise

# Words that are capitalised for grammar or are generic business vocabulary.
# Without this the soft check fires on every sentence opener.
_STOPWORDS = {
    "a", "an", "and", "as", "at", "by", "dear", "for", "from", "hiring",
    "i", "in", "it", "manager", "my", "of", "on", "or", "sincerely", "the",
    "to", "with", "your", "yours", "regards", "best", "kind", "warm",
    "team", "role", "position", "company", "group", "ag", "sa", "gmbh", "ltd",
    "inc", "plc", "director", "head", "chief", "senior", "lead", "global",
    "international", "swiss", "switzerland", "european", "europe",
    "experience", "expertise", "leadership", "management", "operations",
    "technology", "digital", "business", "strategy", "strategic", "enterprise",
    "years", "year", "cv", "resume", "letter", "application",
    # CV section headings and field labels are structure, not assertions. Without
    # these the check fired on "SKILLS", "Marital Status" and "Work
    # Authorization" - none of which is a claim about experience.
    "skills", "profile", "summary", "contact", "education", "certifications",
    "languages", "professional", "personal", "details", "marital", "status",
    "nationality", "authorization", "authorisation", "work", "date", "birth",
    "phone", "email", "location", "achievements", "responsibilities",
}

# Acronyms that are ordinary English or formatting artefacts, not credentials.
_ACRONYM_ALLOWLIST = {
    "it", "hr", "ceo", "cto", "cfo", "coo", "cio", "vp", "eu", "uk", "usa",
    "us", "chf", "usd", "eur", "gbp", "am", "pm", "ok", "id", "qa", "kpi",
    "roi", "sla", "b2b", "b2c", "m&a", "r&d", "ai", "ml", "api", "erp", "crm",
}


@dataclass
class GroundingFinding:
    term: str
    severity: str            # "hard" | "soft"
    kind: str                # "acronym" | "credential" | "phrase"
    context: str = ""        # the sentence it appeared in, trimmed

    def as_dict(self) -> Dict[str, str]:
        return {"term": self.term, "severity": self.severity,
                "kind": self.kind, "context": self.context}


@dataclass
class GroundingReport:
    findings: List[GroundingFinding] = field(default_factory=list)
    checked_terms: int = 0

    @property
    def hard(self) -> List[GroundingFinding]:
        return [f for f in self.findings if f.severity == "hard"]

    @property
    def soft(self) -> List[GroundingFinding]:
        return [f for f in self.findings if f.severity == "soft"]

    @property
    def is_grounded(self) -> bool:
        """Approval gate: only hard findings block."""
        return not self.hard

    def summary(self) -> str:
        if not self.findings:
            return "No ungrounded claims detected."
        bits = []
        if self.hard:
            bits.append("Not supported by the profile: "
                        + ", ".join(sorted({f.term for f in self.hard})))
        if self.soft:
            bits.append("Verify (may describe the employer rather than the candidate): "
                        + ", ".join(sorted({f.term for f in self.soft})))
        return " | ".join(bits)

    def as_list(self) -> List[Dict[str, str]]:
        return [f.as_dict() for f in self.findings]


def _sentence_for(text: str, term: str) -> str:
    for sent in re.split(r"(?<=[.!?])\s+", text):
        if re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", sent, re.I):
            return sent.strip()[:200]
    return ""


def check_claims(
    generated_text: str,
    grounding_terms: Set[str],
    employer_terms: Optional[Sequence[str]] = None,
) -> GroundingReport:
    """
    Flag terms asserted in `generated_text` that the profile does not support.

    `grounding_terms` is the whole-token set from
    `profile_context.build_grounding_terms()`.

    `employer_terms` are tokens from the job posting — the employer's name, its
    products, its market. A document must be able to name the company it is
    addressed to, so a term appearing there is downgraded from hard to soft
    rather than suppressed: the model taking "luxury" and "guest" from a hotel
    posting and asserting the *candidate* has that background is exactly the
    failure mode, so these still get reported for the LLM audit to judge.
    """
    report = GroundingReport()
    if not generated_text:
        return report

    grounded = {t.lower() for t in grounding_terms}
    employer = {t.lower() for t in (employer_terms or [])}
    seen: Set[str] = set()

    def _is_grounded(tok: str) -> bool:
        t = tok.lower()
        if t in grounded:
            return True
        # The same instrument under its name in another language (§0.1).
        if any(eq in grounded for eq in CREDENTIAL_EQUIVALENTS.get(t, ())):
            return True
        # Multi-word phrases (e.g. "iso 27001", "six sigma", "safe agile"): grounded if all space-separated tokens are in grounded
        if " " in t:
            words = [w for w in t.split() if w]
            if words and all(w in grounded for w in words):
                return True
        # Hyphen and slash variants: "aws-certified" vs "aws certified".
        return any(part in grounded for part in re.split(r"[-/]", t) if len(part) > 2)

    # ── Acronyms: 2-6 uppercase letters/digits, optionally with & or - ────────
    for m in re.finditer(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9&-]{1,5})(?![A-Za-z0-9])",
                         generated_text):
        raw = m.group(1)
        low = raw.lower()
        if low in _ACRONYM_ALLOWLIST or low in seen or low in _STOPWORDS:
            continue
        report.checked_terms += 1
        if _is_grounded(low):
            continue
        seen.add(low)
        is_credential = low in KNOWN_CREDENTIAL_TERMS
        # A credential is NEVER downgraded because the employer mentioned it.
        # A regulation named in the job posting is a requirement the employer is
        # asking for, not evidence the candidate holds it. Downgrading on that
        # basis is exactly how "absolute alignment with EFTA Swiss Regulations
        # and global GDPR standards" would have passed unchallenged.
        #
        # A general acronym is only advisory: GRC, NPV and IRR are almost
        # certainly things this candidate really has done, merely absent from a
        # thin profile. Blocking on those produced 11 findings on one broadly
        # accurate letter, which is a gate nobody would leave switched on.
        severity = "hard" if is_credential else "soft"
        report.findings.append(GroundingFinding(
            term=raw, severity=severity,
            kind="credential" if is_credential else "acronym",
            context=_sentence_for(generated_text, raw),
        ))

    # ── Named credentials in any case ("Basel III", "iso 27001") ─────────────
    lowered = generated_text.lower()
    for term in KNOWN_CREDENTIAL_TERMS:
        if term in seen:
            continue
        if not re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", lowered):
            continue
        report.checked_terms += 1
        if _is_grounded(term):
            continue
        seen.add(term)
        report.findings.append(GroundingFinding(
            term=term.upper(), severity="hard", kind="credential",
            context=_sentence_for(generated_text, term),
        ))

    # ── Capitalised multi-word phrases ("Guest Experience Technology") ───────
    # Two or more consecutive capitalised words. Flagged soft: this catches real
    # inventions and also legitimate employer/product names, and the two cannot
    # be told apart without understanding the sentence.
    for m in re.finditer(r"\b([A-Z][a-z]{2,}(?:[ \t]+[A-Z][a-z]{2,}){1,3})\b",
                         generated_text):
        phrase = m.group(1)
        words = [w.lower() for w in phrase.split()]
        if all(w in _STOPWORDS for w in words):
            continue
        # Grounded if every meaningful word is supported.
        meaningful = [w for w in words if w not in _STOPWORDS]
        if not meaningful:
            continue
        key = " ".join(words)
        if key in seen:
            continue
        report.checked_terms += 1
        # Flag only when NOTHING in the phrase is supported. Requiring every
        # word to be grounded flagged "German Language" - a true statement, since
        # German is a language skill on the profile - and a gate that reports true
        # claims as fabrications gets switched off within a week.
        if any(_is_grounded(w) for w in meaningful):
            continue
        seen.add(key)
        report.findings.append(GroundingFinding(
            term=phrase, severity="soft", kind="phrase",
            context=_sentence_for(generated_text, phrase),
        ))

    # -- PD4: acronym re-expansion -------------------------------------------
    # The profile holds a bare acronym; the document invents an expansion that
    # fits the job. Observed: the profile has `PMS`, and for a hotel role the
    # letter rendered it "Property Management Systems" (hospitality software) and
    # built an achievement around it. Hard, because it manufactures a specific,
    # checkable claim out of an ambiguous token.
    for m in re.finditer(
        r"\b([A-Z][a-z]{2,}(?:[ \t]+[A-Za-z][a-z]{2,}){0,3})[ \t]*\(([A-Z]{2,6})\)",
        generated_text,
    ):
        phrase, acronym = m.group(1), m.group(2)
        low_acr = acronym.lower()
        words = [w.lower() for w in phrase.split()]
        meaningful = [w for w in words if w not in _STOPWORDS]
        if not meaningful:
            continue
        key = "expansion:" + low_acr
        if key in seen:
            continue
        # Only interesting when the acronym IS supported but its expansion is not.
        if not _is_grounded(low_acr):
            continue
        if any(_is_grounded(w) for w in meaningful):
            continue
        seen.add(key)
        report.checked_terms += 1
        report.findings.append(GroundingFinding(
            term=phrase + " (" + acronym + ")", severity="hard", kind="expansion",
            context=_sentence_for(generated_text, acronym),
        ))

    return report


def check_generated_documents(
    cv_text: str,
    cover_letter: str,
    grounding_terms: Set[str],
    employer_terms: Optional[Sequence[str]] = None,
) -> GroundingReport:
    """Check both documents and return one combined report."""
    combined = GroundingReport()
    for text in (cv_text or "", cover_letter or ""):
        part = check_claims(text, grounding_terms, employer_terms)
        combined.checked_terms += part.checked_terms
        for f in part.findings:
            if not any(existing.term.lower() == f.term.lower()
                       and existing.kind == f.kind
                       for existing in combined.findings):
                combined.findings.append(f)
    return combined


def employer_terms_from_job(job_description: str, company: str = "",
                            title: str = "") -> List[str]:
    """Tokens the posting itself introduces, so naming the employer is not a claim."""
    blob = " ".join([job_description or "", company or "", title or ""]).lower()
    return list(set(re.findall(r"[a-z0-9][a-z0-9+#./-]*", blob)))


# ── Letter consistency ────────────────────────────────────────────────────────
# Production symptom (Brack.Alltron #15, submitted 2026-11-30): the letter
# expressed interest in "the Head of IT & Digital Transformation role" — the
# candidate's own headline — for a "Head of Engineering Market Insights"
# posting, and listed the same achievement twice. Naming the wrong job is
# falsifiable and fatal to the application, so it is a hard finding; no model
# is needed to see it.

_ROLE_MENTION = re.compile(
    r"(?i)\b(?:the|this|your)\s+((?:[a-z0-9&][\w&/+.\-]*\s+){0,8}?[a-z0-9&][\w&/+.\-]*)\s+(?:role|position|vacancy|opening|stelle|poste)\b")
_TITLE_NOISE = re.compile(r"(?i)\((?:[mwfdxa]/?){1,4}\)|\(a\)|\d+\s*%(?:\s*-\s*\d+\s*%)?|\bm/w/d\b|\bf/m/d\b|\bm/f/x/d\b")
_TITLE_STOP = {"of", "and", "the", "for", "in", "at", "&", "-", "–", "a", "an", "und", "de", "et", "senior", "sr"}


def _title_tokens(title: str) -> Set[str]:
    t = _TITLE_NOISE.sub(" ", title or "")
    return {w for w in re.findall(r"[a-z0-9äöüéèà+#]+", t.lower()) if w not in _TITLE_STOP and len(w) > 1}


def _bullets(text: str) -> List[str]:
    return [re.sub(r"\s+", " ", m.group(1)).strip()
            for m in re.finditer(r"(?m)^\s*[-*•]\s+(.+)$", text or "")]


def _wrong_role_mentions(cover_letter: str, job_title: str, profile_titles: Sequence[str] = ()):
    """Every place the letter names a role that is not the one applied for.
    One matcher for the check and the repair, so they cannot disagree."""
    target = _title_tokens(job_title)
    if not target:
        return []
    out = []
    for m in _ROLE_MENTION.finditer(cover_letter or ""):
        named = _title_tokens(m.group(1))
        if len(named) < 2:
            continue          # "this role", "the Director role" — too little to judge
        overlap = len(named & target) / len(named)
        is_profile_title = any(named and named <= _title_tokens(p) for p in profile_titles if p)
        if overlap < 0.5 or (is_profile_title and overlap < 1):
            out.append(m)
    return out


def display_title(job_title: str) -> str:
    """The posting's role as a letter names it: portal noise removed, the first
    segment of a compound title. "Chief Technology Officer (CTO) (m/w/d) -
    Technologie, ... - Mitglied der Geschäftsleitung" -> "Chief Technology Officer (CTO)"."""
    t = _TITLE_NOISE.sub(" ", job_title or "")
    t = re.split(r"\s+[-–|]\s+", t)[0]
    return re.sub(r"\s+", " ", t).strip(" ,;-–")


def repair_wrong_role(cover_letter: str, job_title: str, profile_titles: Sequence[str] = ()):
    """
    Replace every wrongly named role with the posting's own role name.

    The writer kept naming the candidate's headline as the position (EY, Brack,
    Aartesys) despite the prompt, and a model rewrite did not reliably fix it.
    The wrong phrase is known exactly, so the repair is a text substitution —
    deterministic, free, and re-checked by `check_letter_consistency` after.
    Returns (text, number_repaired).
    """
    text = cover_letter or ""
    wanted = display_title(job_title)
    mentions = _wrong_role_mentions(text, job_title, profile_titles)
    if not wanted or not mentions:
        return text, 0
    for m in reversed(mentions):            # right to left keeps earlier offsets valid
        a, b = m.span(1)
        text = text[:a] + wanted + text[b:]
    return text, len(mentions)


def check_letter_consistency(cover_letter: str, job_title: str,
                             profile_titles: Sequence[str] = ()) -> List[GroundingFinding]:
    """Hard findings for a letter that names a different job than the one
    applied for, or repeats an achievement bullet."""
    out: List[GroundingFinding] = []
    for m in _wrong_role_mentions(cover_letter, job_title, profile_titles):
        out.append(GroundingFinding(
            term=f"names the role as '{m.group(1).strip()}' (applying for '{job_title}')",
            severity="hard", kind="wrong_role", context=_sentence_for(cover_letter, m.group(0))))
    bl = _bullets(cover_letter)
    for i in range(len(bl)):
        a = set(re.findall(r"[a-z0-9]+", bl[i].lower()))
        for j in range(i + 1, len(bl)):
            b = set(re.findall(r"[a-z0-9]+", bl[j].lower()))
            # 0.45: measured on every stored letter, the only pair above 0.35 was
            # Brack #15's genuine repeat (0.48).
            if a and b and len(a & b) / min(len(a), len(b)) >= 0.45:
                out.append(GroundingFinding(
                    term=f"repeats an achievement: '{bl[j][:70]}'", severity="hard",
                    kind="duplicate", context=bl[j][:200]))
    return out
