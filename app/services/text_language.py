"""
Which language a posting is written in — deterministic, model-free (§0.6).

A letter is written in the posting's language, and every fixed string around it
must follow: German letters to Opacc and Stämpfli (2026-11-30) opened with the
English "Dear Hiring Manager," because the salutation was a literal.

Common-word counting is enough for the four Swiss working languages and needs no
dependency. Unknown or tied -> English, the international default, never a guess
at a fifth language.
"""

import re
from typing import Dict, Optional

_COMMON_WORDS: Dict[str, set] = {
    "de": {"und", "der", "die", "das", "mit", "für", "sie", "wir", "ihre", "ist", "eine", "auf", "von", "den", "im", "zu", "bei"},
    "fr": {"et", "le", "la", "les", "des", "vous", "nous", "pour", "avec", "une", "est", "dans", "du", "votre", "sur"},
    "it": {"e", "il", "la", "di", "per", "con", "una", "che", "del", "della", "sono", "nel", "lavoro", "vostro"},
    "en": {"and", "the", "you", "we", "with", "for", "our", "your", "is", "are", "will", "of", "to", "in"},
}

#: Salutations. A named contact gets a gender-neutral form — gender is never
#: inferred from a name (§0.13).
SALUTATIONS: Dict[str, Dict[str, str]] = {
    "en": {"generic": "Dear Hiring Manager,", "named": "Dear {name},"},
    "de": {"generic": "Sehr geehrte Damen und Herren,", "named": "Guten Tag {name},"},
    "fr": {"generic": "Madame, Monsieur,", "named": "Bonjour {name},"},
    "it": {"generic": "Gentili Signore e Signori,", "named": "Buongiorno {name},"},
}


def detect_language(text: Optional[str]) -> str:
    words = re.findall(r"[a-zàâäçéèêëîïôöùûüß]+", (text or "").lower())[:3000]
    if not words:
        return "en"
    counts = {lang: sum(1 for w in words if w in vocab) for lang, vocab in _COMMON_WORDS.items()}
    best = max(counts, key=counts.get)
    ranked = sorted(counts.values(), reverse=True)
    if ranked[0] == 0 or (len(ranked) > 1 and ranked[0] == ranked[1]):
        return "en"
    return best


#: Words that make a "contact" a role or a department, not a person. Live
#: 2026-12-01: "Dear VP of IT," and "Dear Geschäftsleitung (Executive Board /
#: Management Board),". A greeting names a person or nobody. Data, not logic.
_ROLE_WORDS = {
    "vp", "svp", "evp", "head", "director", "manager", "chief", "officer", "lead", "team", "board",
    "department", "hr", "recruiting", "recruiter", "recruitment", "talent", "hiring", "acquisition",
    "people", "human", "resources", "ceo", "cfo", "cio", "cto", "coo", "it", "of", "the",
    "geschäftsleitung", "geschaeftsleitung", "leitung", "leiter", "leiterin", "abteilung", "personal",
    "personalabteilung", "direction", "responsable", "équipe", "equipe", "ressources", "humaines",
    "direzione", "risorse", "umane", "management", "executive",
}


def is_person_name(contact: Optional[str]) -> bool:
    """True for something like "Sandra Aebi"; False for a role or department."""
    c = (contact or "").strip()
    if not c or "(" in c or "/" in c or len(c) > 60:
        return False
    tokens = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ'.-]+", c)
    if not (1 <= len(tokens) <= 4):
        return False
    return not any(t.lower().strip(".") in _ROLE_WORDS for t in tokens)


def salutation(language: str, contact_name: Optional[str] = None) -> str:
    forms = SALUTATIONS.get(language, SALUTATIONS["en"])
    name = (contact_name or "").strip()
    return forms["named"].format(name=name) if is_person_name(name) else forms["generic"]


#: Fixed strings around a letter, per language. Data, not branches (§0.1).
LETTER_LABELS: Dict[str, Dict[str, str]] = {
    "en": {"to": "To:", "team": "Hiring Team", "subject": "Application for", "closing": "Sincerely,"},
    "de": {"to": "An:", "team": "Rekrutierungsteam", "subject": "Bewerbung als", "closing": "Freundliche Grüsse"},
    "fr": {"to": "À :", "team": "Équipe de recrutement", "subject": "Candidature au poste de", "closing": "Meilleures salutations"},
    "it": {"to": "A:", "team": "Team di selezione", "subject": "Candidatura per la posizione di", "closing": "Cordiali saluti"},
}

_MONTHS: Dict[str, list] = {
    "de": ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"],
    "fr": ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"],
    "it": ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"],
}


def letter_labels(language: str) -> Dict[str, str]:
    return LETTER_LABELS.get(language, LETTER_LABELS["en"])


def format_letter_date(language: str, when) -> str:
    if language in _MONTHS:
        return f"{when.day}. {_MONTHS[language][when.month - 1]} {when.year}" if language == "de" \
            else f"{when.day} {_MONTHS[language][when.month - 1]} {when.year}"
    return when.strftime("%B %d, %Y")


_SALUTATION_LINE = re.compile(
    r"^\s*(dear\b|sehr geehrte|guten tag|liebe[rs]?\b|hallo\b|madame|monsieur|bonjour|"
    r"gentil[ei]\b|buongiorno|egregi)[^\n]*\n", re.I)


def align_salutation(letter: Optional[str], contact_name: Optional[str] = None) -> str:
    """
    Make the opening line speak the language the letter's BODY is written in.

    The posting is not always enough to tell: Stämpfli's stored posting was a
    305-character snippet, the model wrote the letter in German, and it still
    opened "Dear Hiring Manager," (2026-11-30). The letter itself is the
    authority on its own language.
    """
    text = letter or ""
    m = _SALUTATION_LINE.match(text)
    if not m:
        return text
    body = text[m.end():]
    return salutation(detect_language(body), contact_name) + "\n" + body
