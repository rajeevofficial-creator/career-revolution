"""
Portal answers — what the apply agent may select in a dropdown, and why.

Production symptoms this module exists to end (measured on the 2026-11-26..28
runs, all on applications that reached real employers):

* "India" was submitted as **British Indian Ocean Territory** (Endress+Hauser,
  Julius Baer) — the option was chosen by substring, and "india" is a
  substring of "indian".
* A Country field was set to **AFGHANISTAN** 13 times in one run (EY), a
  language level to **A1 - beginner** (Julius Baer), a canton to **Aargau**
  (Lonza), a referral source to **Career Fair** (Endress+Hauser) and a gender
  to **Female** — every one of them because, when nothing matched, the code
  clicked the FIRST option in the list.
* Julius Baer's nationality question was answered **Swiss** for an Indian
  national, because a fixed preference list ("swiss", "male", "no", ...) was
  applied to whatever question was on screen, without reading the question.

Two rules, enforced here so no caller can skip them:

1. **Only the profile answers.** `targets_for_question()` recognises a
   question and returns candidate answers drawn from `app_data` (the profile
   and the user's saved portal defaults). An unrecognised question, or a fact
   the profile does not hold, returns `None` — the field is left for the LLM
   step (which sees the whole profile) or for the user. Never a guess (§0.9).
2. **No match means no selection.** `choose_option()` matches exactly, then by
   alias, then by whole tokens, and returns `None` rather than an arbitrary
   option. An empty required field produces a validation message and an
   intervention naming it; a wrong one is submitted to an employer silently.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Dict, Iterable, List, Optional, Sequence

# Options that are placeholders, never answers.
_PLACEHOLDERS = {
    "", "select", "select one", "please select", "no selection", "none selected",
    "--", "-", "bitte wählen", "bitte auswählen", "auswählen", "sélectionner",
    "veuillez sélectionner", "choose", "choose one",
}

# Data, not logic (§0.1): extend these tables, never the control flow.
#: Canonical value → every spelling a portal may use for it.
ALIASES: Dict[str, List[str]] = {
    # countries (residence) and their nationality adjectives
    "switzerland": ["switzerland", "schweiz", "suisse", "svizzera", "ch", "che", "swiss", "schweizerisch"],
    "india": ["india", "indien", "inde", "in", "ind", "indian", "indisch", "indienne", "indien(ne)"],
    "germany": ["germany", "deutschland", "allemagne", "de", "deu", "german", "deutsch"],
    "france": ["france", "frankreich", "fr", "fra", "french", "französisch", "français"],
    "italy": ["italy", "italien", "italie", "italia", "it", "ita", "italian", "italienisch"],
    "austria": ["austria", "österreich", "autriche", "at", "aut", "austrian", "österreichisch"],
    "united kingdom": ["united kingdom", "uk", "gb", "gbr", "great britain", "british", "vereinigtes königreich", "royaume-uni"],
    "united states": ["united states", "usa", "us", "united states of america", "american", "vereinigte staaten", "états-unis"],
    "singapore": ["singapore", "singapur", "sg", "sgp", "singaporean"],
    "united arab emirates": ["united arab emirates", "uae", "ae", "are", "emirati", "vereinigte arabische emirate"],
    # salutation / gender
    "mr": ["mr", "mr.", "herr", "monsieur", "m.", "signor"],
    "ms": ["ms", "ms.", "mrs", "mrs.", "frau", "madame", "mme", "signora"],
    "male": ["male", "man", "männlich", "mann", "homme", "masculin", "m"],
    "female": ["female", "woman", "weiblich", "frau", "femme", "féminin", "f"],
    # yes / no
    "yes": ["yes", "ja", "oui", "si", "sì", "y"],
    "no": ["no", "nein", "non", "n"],
    # language levels (profile wording → portal wording, CEFR included)
    "native": ["native", "mother tongue", "muttersprache", "langue maternelle", "c2"],
    "fluent": ["fluent", "verhandlungssicher", "fliessend", "fließend", "courant", "c2", "c1"],
    "professional": ["professional", "business", "business fluent", "advanced", "fortgeschritten", "c1", "b2"],
    "intermediate": ["intermediate", "good", "gut", "b2", "b1"],
    "basic": ["basic", "beginner", "grundkenntnisse", "a2", "a1"],
    # referral source: LinkedIn is truthfully all of these
    "linkedin": ["linkedin", "social media", "social networks", "social network", "professional network",
                 "online job board", "job board", "job portal", "online job portal", "internet",
                 "soziale medien", "soziale netzwerke", "jobportal", "stellenbörse", "réseaux sociaux"],
    # data retention after the application (option texts are whole sentences)
    "delete data": ["delete data", "gelöscht", "löschen", "deleted", "delete", "supprimées", "supprimer",
                    "only for this application", "nur für diese bewerbung"],
    "keep data": ["keep data", "gespeichert", "talent pool", "talentpool", "future vacancies", "future opportunities",
                  "über eine konkrete stellenbesetzung hinaus", "conserver", "stored"],
    # voluntary self-identification (US-style EEO forms)
    "decline": ["i don't wish to answer", "i do not wish to answer", "decline to self-identify",
                "i decline to self-identify", "prefer not to say", "prefer not to answer",
                "i do not want to answer", "keine angabe", "not specified"],
    "not a protected veteran": ["i am not a protected veteran", "not a protected veteran", "i am not a veteran"],
}

#: Alias groups whose spellings may be matched as whole tokens inside an option
#: ("C1 - advanced"). Country aliases are NOT here: nationality adjectives
#: ("indian", "british") occur inside other countries' names.
_TOKEN_SAFE_GROUPS = {"native", "fluent", "professional", "intermediate", "basic", "linkedin",
                      "delete data", "keep data",
                      "decline", "not a protected veteran"}

_TOKEN_RE = re.compile(r"[a-z0-9äöüàâçéèêëîïôûùÿñ+]+")


def _norm(text: Optional[str]) -> str:
    t = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    t = re.sub(r"\s+", " ", t)
    return t.rstrip(".:*").strip()


def _tokens(text: str) -> List[str]:
    return _TOKEN_RE.findall(_norm(text))


def is_placeholder(option: Optional[str]) -> bool:
    n = _norm(option)
    return n in _PLACEHOLDERS or n.startswith("select ") or n.startswith("-- ")


def _spellings(target: str) -> List[str]:
    n = _norm(target)
    for canon, spellings in ALIASES.items():
        if n == canon or n in spellings:
            return [canon] + [s for s in spellings if s != canon]
    return [n]


def choose_option(targets: Iterable[str], options: Sequence[str]) -> Optional[int]:
    """
    Index of the option that answers one of `targets` (in priority order), or
    `None`. Never returns an option merely because it is first.

    Per target: (1) normalised exact match, (2) exact match on an alias,
    (3) every token of the target/alias appears as a WHOLE token of the option
    ("Switzerland (+41)" for "Switzerland"; never "British Indian Ocean
    Territory" for "India"). Step 3 must be unambiguous: if two options
    qualify equally well, nothing is chosen.
    """
    norm_opts = [None if is_placeholder(o) else _norm(o) for o in options]
    tok_opts = [None if o is None else _tokens(o) for o in norm_opts]
    for target in targets:
        if not target or not str(target).strip():
            continue
        spellings = _spellings(str(target))
        # 1 + 2: exact on any spelling
        for sp in spellings:
            for i, o in enumerate(norm_opts):
                if o is not None and o == sp:
                    return i
        # 3: whole-token containment, spelling by spelling in priority order.
        # Only the target and its canonical name are token-matched — NOT every
        # alias: "indian" is an alias of India for an exact "Indian" option, but
        # token-matching it reaches "British Indian Ocean Territory". Groups
        # whose aliases are safe as tokens (CEFR levels, decline phrases) opt in.
        canon = spellings[0]
        token_spellings = spellings if canon in _TOKEN_SAFE_GROUPS else list(dict.fromkeys([_norm(target), canon]))
        for sp in token_spellings:
            sp_toks = _tokens(sp)
            if not sp_toks:
                continue
            if len(sp_toks) == 1 and len(sp_toks[0]) <= 2 and canon not in _TOKEN_SAFE_GROUPS:
                continue  # 'ch', 'in' only ever match exactly
            hits = [(len(toks) - len(sp_toks), i) for i, toks in enumerate(tok_opts)
                    if toks is not None and all(t in toks for t in sp_toks)]
            if not hits:
                continue
            hits.sort()
            winners = [i for extra, i in hits if extra == hits[0][0]]
            return winners[0] if len(winners) == 1 else None  # ambiguous -> choose nothing
    return None


# ---------------------------------------------------------------------------
# Question → profile answer
# ---------------------------------------------------------------------------

def _kw(label: str, words: Iterable[str]) -> bool:
    """Whole-token / whole-phrase keyword test (§5 invariant 4)."""
    lab = " " + " ".join(_tokens(label)) + " "
    for w in words:
        if " " + " ".join(_tokens(w)) + " " in lab:
            return True
    return False


def _yes_no(value: Optional[str]) -> Optional[List[str]]:
    n = _norm(value)
    if n.startswith(("yes", "ja", "oui")):
        return ["yes"]
    if n.startswith(("no", "nein", "non")):
        return ["no"]
    return None


def _country_of(location: Optional[str]) -> Optional[str]:
    if not location:
        return None
    try:
        from app.services.country_resolver import normalize_country
        c = normalize_country(location)
        if c:
            return c
        # A postal address ends in a city; the resolver knows Swiss cities too.
        for part in reversed([p.strip() for p in str(location).split(",") if p.strip()]):
            c = normalize_country(part)
            if c:
                return c
    except Exception:
        return None
    return None


def _language_level(languages: Iterable[str], language: str) -> Optional[List[str]]:
    """'German (Professional)' → ['professional'] for a German-proficiency question."""
    lang = _norm(language)
    for entry in languages or []:
        e = _norm(entry)
        if lang in _tokens(e):
            m = re.search(r"\(([^)]+)\)", e)
            if m:
                return [m.group(1).strip()]
    return None


#: Language names a proficiency question may ask about (EN/DE/FR label words).
_LANGUAGE_WORDS = {
    "german": ["german", "deutsch", "allemand"],
    "english": ["english", "englisch", "anglais"],
    "french": ["french", "französisch", "français"],
    "italian": ["italian", "italienisch", "italien"],
}


#: Questions whose answer is a personal fact about the candidate. For these the
#: profile is authoritative over the LLM: the model's value is replaced by the
#: profile's, or refused when the profile has none. Observed 2026-11-29: with
#: gender unset, the form step answered it anyway — "profile gender is empty but
#: 'Male' inferred from salutation". An inference is not a profile fact (§0.13).
PERSONAL_QUESTION_WORDS = [
    "gender", "geschlecht", "sexe", "i identify as", "salutation", "anrede", "civilité",
    "nationality", "nationalities", "citizenship", "staatsangehörigkeit", "nationalität", "nationalité",
    "date of birth", "birth date", "birthdate", "geburtsdatum", "date de naissance", "dob",
    "marital", "zivilstand", "état civil", "religion", "konfession",
    "ethnicity", "race", "disability", "veteran", "sexual orientation",
]


#: Wording that makes a question about the right to work, not about identity —
#: "Work Authorization / Citizenship" asks for a permit status.
_WORK_AUTH_WORDS = ["work authorization", "work authorisation", "authorization", "authorisation",
                    "permit", "bewilligung", "arbeitsbewilligung", "residence permit", "visa", "right to work"]


def is_personal_question(label: str) -> bool:
    return bool(label) and _kw(label, PERSONAL_QUESTION_WORDS) and not _kw(label, _WORK_AUTH_WORDS)


#: Fields of a work-history row. Their values are facts about the candidate's
#: past and may only come from the profile's work history. Observed 2026-11-29
#: (Swiss Re): the form step typed "Swiss Re" as the candidate's employer and
#: the role being APPLIED FOR as their job title.
_HISTORY_EMPLOYER = ["employer", "company name", "name of company", "current employer", "previous employer",
                     "arbeitgeber", "firma", "unternehmen", "employeur"]
_HISTORY_TITLE = ["job title", "functional title", "job functional title", "position title", "position held",
                  "berufsbezeichnung", "funktion", "stellenbezeichnung", "intitulé du poste"]
_HISTORY_DATE = ["start date", "end date", "from date", "to date", "date from", "date to", "von", "bis",
                 "date de début", "date de fin"]
#: An availability question, not a history row.
_NOT_HISTORY = ["earliest", "available", "availability", "frühest", "verfügbar", "eintritt", "desired",
                "notice", "disponibilité"]


def history_field_kind(label: str) -> Optional[str]:
    """'employer' | 'title' | 'date' for a work-history field, else None."""
    if not label or _kw(label, _NOT_HISTORY):
        return None
    if _kw(label, _HISTORY_EMPLOYER):
        return "employer"
    if _kw(label, _HISTORY_TITLE):
        return "title"
    if _kw(label, _HISTORY_DATE):
        return "date"
    return None


def history_value_supported(kind: str, value: str, work_history) -> bool:
    """True only if `value` is one of the profile's own employers/titles, or a
    date whose year appears in the profile's work history."""
    # Compared as words, so punctuation and dash variants (– vs —) never decide.
    vt = [t for t in _tokens(value) if t not in ("and", "und", "the")]
    if not vt:
        return False
    for e in work_history or []:
        if kind == "employer" and e.get("company"):
            ct = [t for t in _tokens(e["company"]) if t not in ("ag", "ltd", "gmbh", "sa", "inc")]
            if ct and (all(t in vt for t in ct[:2]) or all(t in ct for t in vt)):
                return True
        if kind == "title" and e.get("title"):
            tt = _tokens(e["title"])
            if len(vt) >= 2 and all(t in tt for t in vt):   # the value is (a prefix/part of) a real title
                return True
        if kind == "date":
            stamps = re.findall(r"(?:19|20)\d{2}(?:-\d{2})?", str(e.get("dates") or "") + " " +
                                str(e.get("start") or "") + " " + str(e.get("end") or ""))
            years = {s[:4] for s in stamps}
            if any(y in str(value) for y in years):
                return True
    return False


def to_iso_date(text: Optional[str]) -> Optional[str]:
    """'16.12.1976 (...)' / '01.02.2027' / '1976-12-16' -> '1976-12-16'; None if unparseable."""
    if not text:
        return None
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", str(text))
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", str(text))
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    return None


#: A "country" question that is NOT about where the candidate lives.
_NOT_RESIDENCE = ["if yes", "assigned", "assignment", "birth", "previous", "last", "worked",
                  "citizenship", "issued", "passport", "nationality", "origin", "visa"]


#: Work-authorisation values a profile may hold → what they imply for the
#: country of residence. Data, not logic (§0.1): add other markets here.
_SETTLED_WORK_AUTH = {
    # Switzerland
    "c", "c permit", "permit c", "c-permit", "niederlassungsbewilligung", "niederlassungsbewilligung c",
    "b", "b permit", "permit b", "b-permit", "aufenthaltsbewilligung",
    "swiss citizen", "swiss", "citizen", "ch citizen", "schweizer",
    # generic
    "permanent resident", "settled", "national", "eu citizen", "efta citizen",
}


def permit_facts_from_work_auth(work_auth: Optional[str]) -> Dict[str, str]:
    """{'work_authorized_ch': 'Yes', 'require_sponsorship': 'No'} when the profile's
    work authorisation is a settled status; {} when unknown (never a guess).
    Applies to the country of residence, which is where the agent applies."""
    n = _norm(re.split(r"[(,]", str(work_auth or ""))[0])
    if not n:
        return {}
    if n in _SETTLED_WORK_AUTH or any(_kw(n, [k]) for k in ("c permit", "permit c", "b permit", "permit b",
                                                              "citizen", "permanent resident", "niederlassungsbewilligung")):
        return {"work_authorized_ch": "Yes", "require_sponsorship": "No"}
    return {}


def targets_from_options(options: Sequence[str], app_data: Dict) -> Optional[List[str]]:
    """When the question text is not reachable, the options can identify it.
    A pair where one option keeps the data and another deletes it IS the
    retention question (Brack.Alltron's data-release radios carry no question
    label of their own)."""
    keep = choose_option(["keep data"], options)
    delete = choose_option(["delete data"], options)
    if keep is not None and delete is not None and keep != delete:
        pref = (app_data.get("data_retention") or "").lower()
        return ["delete data"] if pref == "delete" else (["keep data"] if pref == "keep" else None)
    return None


def targets_for_question(label: str, app_data: Dict) -> Optional[List[str]]:
    """
    Candidate answers for a recognised question, drawn only from `app_data`.
    `None` when the question is not recognised or the profile lacks the fact.
    Order matters: the most specific question patterns are checked first, so a
    "country of nationality" question is never answered as country of residence.
    """
    if not label:
        return None
    pd = app_data.get("portal_defaults") or {}

    def fact(*keys):
        for k in keys:
            v = app_data.get(k) or pd.get(k)
            if v and str(v).strip():
                return str(v).strip()
        return None

    # Data retention beyond this vacancy — the profile's standing answer.
    if _kw(label, ["talent pool", "talentpool", "data retention", "dateifreigabe", "datenfreigabe", "datenspeicherung",
                   "keep my data", "store my data", "future vacancies", "stellenbesetzung hinaus",
                   "daten auch über", "conserver mes données", "gelöscht werden"]):
        pref = (app_data.get("data_retention") or "").lower()
        return ["delete data"] if pref == "delete" else (["keep data"] if pref == "keep" else None)

    # Voluntary self-identification: decline unless the user chose otherwise.
    if _kw(label, ["veteran", "protected veteran"]):
        return ["not a protected veteran", "decline"]
    if _kw(label, ["disability", "ethnicity", "race", "hispanic", "latino", "sexual orientation"]):
        return ["decline"]

    # Language proficiency — before "language", before "country".
    if _kw(label, ["proficiency", "level", "kenntnisse", "sprachkenntnisse", "niveau", "skill"]):
        for lang, words in _LANGUAGE_WORDS.items():
            if _kw(label, words):
                return _language_level(app_data.get("languages") or [], lang)
    # Nationality / citizenship
    if _kw(label, ["nationality", "nationalities", "citizenship", "staatsangehörigkeit", "nationalität", "nationalité"])             and not _kw(label, _WORK_AUTH_WORDS):
        nat = fact("nationality")
        return [re.split(r"[(,]", nat)[0].strip()] if nat else None
    # Work authorisation / permit / sponsorship (yes/no policy facts)
    if _kw(label, ["sponsorship", "sponsor", "visa"]):
        return _yes_no(fact("require_sponsorship"))
    if _kw(label, ["need a work permit", "need work permit", "require a work permit", "require work permit",
                   "need a permit", "benötigen sie eine arbeitsbewilligung", "arbeitsbewilligung benötigt",
                   "besoin d un permis de travail"]):
        req = _yes_no(fact("require_sponsorship"))
        return req
    if _kw(label, ["legally authorized", "authorized to work", "eligible to work", "right to work", "arbeitsberechtigung"]):
        return _yes_no(fact("work_authorized_ch"))
    if _kw(label, ["previously employed", "ever been employed", "worked for", "currently working for", "employed by",
                   "alumni", "alumnus", "alumna", "former employee", "ehemaliger mitarbeiter", "ancien collaborateur"]):
        return _yes_no(fact("previously_employed"))
    if _kw(label, ["relative", "relatives", "family member", "conflict of interest", "conflicts of interest"]):
        return _yes_no(fact("relatives_or_conflicts"))
    if _kw(label, ["background check"]):
        return _yes_no(fact("willing_background_check"))
    # Date of birth
    if _kw(label, ["date of birth", "birth date", "birthdate", "geburtsdatum", "date de naissance", "dob"]):
        dob = fact("dob")
        return [dob] if dob else None
    # Salutation / gender
    if _kw(label, ["salutation", "anrede", "civilité", "title"]) and not _kw(label, ["job title", "position title"]):
        sal = fact("salutation")
        return [sal] if sal else None
    if _kw(label, ["gender", "geschlecht", "sexe", "i identify as"]):
        g = fact("gender")
        return [g] if g else None
    # Referral source
    if _kw(label, ["hear about", "how did you hear", "source", "referral", "aufmerksam", "channel", "how did you find"]):
        src = fact("referral_source")
        return [src] if src else None
    # Notice period dropdowns
    if _kw(label, ["notice period", "kündigungsfrist", "préavis"]):
        n = fact("notice_period_dropdown")
        return [n] if n else None
    # Country of residence — last, it is the most generic word.
    if _kw(label, ["country", "land", "pays", "residence", "wohnsitz", "wohnland", "country region"]) \
            and not _kw(label, _NOT_RESIDENCE):
        c = _country_of(app_data.get("location")) or _country_of(app_data.get("desired_location"))
        return [c] if c else None
    if _kw(label, ["correspondence language", "preferred language", "korrespondenzsprache"]):
        langs = app_data.get("languages") or []
        first = re.split(r"[(,]", str(langs[0]))[0].strip() if langs else None
        return [first] if first else None
    return None


# ── Residence-permit category questions ───────────────────────────────────────
# "Work permit: [No permit | Swiss citizen | B EU/EFTA | C EU/EFTA | B | C | ...]"
# asks WHICH permit, and in Switzerland the EU/EFTA variant is a different legal
# status from the third-country one. ETH (2026-11-30): the model picked
# "C EU/EFTA" for an Indian national holding a C permit — a false declaration.
# The category comes from the profile's work authorisation, the EU/EFTA
# qualifier from the profile's nationality; both are data (§0.1).

#: EU + EFTA member states, lower-case canonical English names.
EU_EFTA_COUNTRIES = {
    "austria", "belgium", "bulgaria", "croatia", "cyprus", "czech republic", "czechia", "denmark",
    "estonia", "finland", "france", "germany", "greece", "hungary", "ireland", "italy", "latvia",
    "lithuania", "luxembourg", "malta", "netherlands", "poland", "portugal", "romania", "slovakia",
    "slovenia", "spain", "sweden",
    "iceland", "liechtenstein", "norway", "switzerland",
}
#: Nationality adjectives a profile may hold instead of a country name.
_EU_EFTA_ADJECTIVES = {
    "austrian", "belgian", "bulgarian", "croatian", "cypriot", "czech", "danish", "estonian", "finnish",
    "french", "german", "greek", "hungarian", "irish", "italian", "latvian", "lithuanian", "luxembourgish",
    "maltese", "dutch", "polish", "portuguese", "romanian", "slovak", "slovenian", "spanish", "swedish",
    "icelandic", "liechtensteiner", "norwegian", "swiss",
}

_PERMIT_QUESTION_WORDS = ["work permit", "residence permit", "permit type", "type of permit", "permit",
                          "arbeitsbewilligung", "aufenthaltsbewilligung", "bewilligung", "ausweis",
                          "aufenthaltsstatus", "residence status", "permis de travail", "permis de séjour", "permis"]
#: Yes/no permit questions are answered by targets_for_question, not here.
_PERMIT_YES_NO_WORDS = ["need", "require", "requires", "sponsor", "sponsorship", "benötigen", "benötigt", "besoin"]

_PERMIT_LETTER_RE = re.compile(
    r"(?i)(?:\b(?:permit|ausweis|bewilligung|permis)\s*[-:]?\s*([BCGLFNS]i?)\b)|(?:\b([BCGLFNS]i?)\s*[- ]?\s*(?:permit|ausweis|bewilligung)\b)")


def is_permit_type_question(label: str) -> bool:
    return bool(label) and _kw(label, _PERMIT_QUESTION_WORDS) and not _kw(label, _PERMIT_YES_NO_WORDS)


def permit_status(work_auth: Optional[str]) -> Optional[str]:
    """'C' / 'B' / 'Ci' ... from the profile's work authorisation, 'citizen' for
    a Swiss citizen, None when the profile does not say (never a guess)."""
    s = str(work_auth or "").strip()
    if not s:
        return None
    if _kw(s, ["swiss citizen", "schweizer", "ch citizen", "swiss national"]):
        return "citizen"
    m = _PERMIT_LETTER_RE.search(s)
    if m:
        letter = (m.group(1) or m.group(2))
        return letter[0].upper() + letter[1:].lower()
    bare = _norm(re.split(r"[(,]", s)[0])
    if re.fullmatch(r"[bcglfns]i?", bare):
        return bare[0].upper() + bare[1:]
    if _kw(s, ["niederlassungsbewilligung"]):
        return "C"
    if _kw(s, ["aufenthaltsbewilligung"]):
        return "B"
    return None


def is_eu_efta_national(nationality: Optional[str]) -> Optional[bool]:
    """True/False from the profile's nationality; None when it is not stated."""
    n = _norm(re.split(r"[(,]", str(nationality or ""))[0])
    if not n:
        return None
    return n in EU_EFTA_COUNTRIES or n in _EU_EFTA_ADJECTIVES


def choose_permit_option(app_data: Dict, options: Sequence[str]) -> Optional[int]:
    """Index of the permit option that states the candidate's status, or None.

    An option matches when its permit letter equals the profile's AND its
    EU/EFTA qualifier agrees with the profile's nationality. Exactly one match
    or nothing — an empty required field is the correct failure (§0.13)."""
    status = permit_status(app_data.get("work_authorization") or app_data.get("work_auth"))
    if not status:
        return None
    if status == "citizen":
        hits = [i for i, o in enumerate(options) if not is_placeholder(o)
                and _kw(o, ["swiss citizen", "schweizer", "swiss", "citoyen suisse", "suisse"])]
        return hits[0] if len(hits) == 1 else None
    eu = is_eu_efta_national(app_data.get("nationality"))
    hits = []
    for i, o in enumerate(options):
        if is_placeholder(o):
            continue
        toks = _tokens(o)
        toks_wo = [t for t in toks if t not in ("permit", "ausweis", "bewilligung", "permis")]
        if not toks_wo or toks_wo[0] != status.lower():
            continue
        qualified = _kw(o, ["eu", "efta", "eu/efta", "eu efta"])
        if qualified and eu is not True:
            continue   # an EU/EFTA status for a non-EU (or unstated) national is a false claim
        if not qualified and eu is not False and any(_kw(x, ["eu", "efta"]) and _tokens(x)[:1] == [status.lower()]
                                                for x in options):
            continue   # the form distinguishes, and the candidate is EU/EFTA (or unstated)
        hits.append(i)
    return hits[0] if len(hits) == 1 else None


# ── A question recognised by its options (§0.13) ─────────────────────────────
#: Option vocabularies that identify a personal question on their own, for forms
#: whose radio group carries no question text. Stämpfli's CVdropper form
#: (2026-11-30) showed three radios — weiblich / männlich / divers — with no
#: legend; the profile guard saw an empty question, never fired, and the model
#: ticked "weiblich" while its own reason said "männlich".
_OPTION_DEFINED_QUESTIONS = {
    "gender": {
        "male": ["male", "man", "männlich", "mann", "homme", "masculin", "maschile", "uomo"],
        "female": ["female", "woman", "weiblich", "frau", "femme", "féminin", "feminin", "femminile", "donna"],
        "diverse": ["divers", "diverse", "non-binary", "nonbinary", "non binaire", "other", "andere", "autre", "altro"],
    },
    "salutation": {
        "mr": ["mr", "mr.", "herr", "monsieur", "signor", "sig."],
        "ms": ["ms", "ms.", "mrs", "mrs.", "frau", "madame", "mme", "signora", "sig.ra"],
    },
}


def question_implied_by_options(options: Sequence[str]) -> Optional[str]:
    """The personal question a group of options can only be — "gender" when at
    least two options are distinct gender values — or None. Exact-token matches
    only, like choose_option's country rule: an option must BE the value."""
    norm = [re.sub(r"[^\wäöüéèàçß .-]", "", (o or "").strip().lower()) for o in options]
    for question, values in _OPTION_DEFINED_QUESTIONS.items():
        hit = {v for v, words in values.items() for o in norm if o in words}
        if len(hit) >= 2:
            return question
    return None


# ── Education level: ISCED 2011 (UNESCO) — one scale for degrees and options ──
#: An education-level answer is a claim about the candidate (§0.13). Measured
#: 2026-11-30 (EY #34, submitted): three SuccessFactors education rows went out
#: as "High School Diploma/GED" for a candidate holding a Bachelor of Engineering
#: and an MBA. The apply data carried no education at all, so the model "kept the
#: closest existing selection". Both the profile's degrees and the portal's
#: options are mapped onto ISCED levels; an answer must be a level the profile
#: holds. Data, not branches: add a pattern, never an `if`.
_ISCED_PATTERNS: List[tuple] = [
    # Stems may be followed by letters ("master's", "bachelors"); abbreviations
    # are whole words — "Diploma" ends in "ma" and was read as an M.A.
    (8, r"(?<![a-z])(doctor\w*|ph\.?\s?d|dphil|promotion|doktor\w*|doctorat|dottorato)(?![a-z])"),
    (7, r"(?<![a-z])(master\w*|m\.?\s?sc|m\.\s?a\.?|mba|emba|m\.?\s?eng|meng|m\.?\s?tech|llm|"
        r"diplom[-\s]?ingenieur\w*|lizentiat|licentiate|magister|postgraduate degree)(?![a-z])"),
    (6, r"(?<![a-z])(bachelor\w*|b\.?\s?sc|b\.\s?a\.?|b\.?\s?eng|beng|b\.?\s?tech|btech|b\.?\s?com|"
        r"undergraduate degree|licence|laurea triennale|fachhochschul\w*)(?![a-z])"),
    (5, r"(?<![a-z])(associate degree|higher national diploma|höhere fachschule|hf|eidg\.? diplom|short[-\s]cycle)(?![a-z])"),
    (3, r"(?<![a-z])(high school|secondary|ged|matura|abitur|baccalauréat|gymnasi\w*|efz|apprenticeship|lehre|"
        r"vocational|berufslehre|a[-\s]levels?)(?![a-z])"),
]

#: Canonical wording per level, as portals phrase it; choose_option maps these
#: onto "Master's Degree (±18 years)" and the like.
ISCED_CANONICAL = {8: "Doctorate", 7: "Master", 6: "Bachelor", 5: "Associate Degree", 3: "High School"}

EDUCATION_LEVEL_WORDS = [
    "degree", "education level", "level of education", "highest education", "highest level of education",
    "academic degree", "type of degree", "qualification level", "abschluss", "bildungsabschluss",
    "höchster abschluss", "ausbildungsniveau", "bildungsniveau", "diplôme", "niveau d'études",
    "niveau de formation", "titolo di studio",
]


def isced_level(text: Optional[str]) -> Optional[int]:
    """The ISCED level a degree name or an option names; None if it names none
    (an executive-education certificate is not a degree level)."""
    t = (text or "").lower()
    for level, pat in _ISCED_PATTERNS:
        if re.search(pat, t):
            return level
    return None


def is_education_level_question(label: str) -> bool:
    return bool(label) and _kw(label, EDUCATION_LEVEL_WORDS)


def education_target_level(education: Sequence[Dict], model_value: str = "",
                           row_institution: str = "") -> Optional[int]:
    """
    The level this answer must state, or None to leave the field.

    1. The row names an institution the profile has -> that degree's level.
    2. The profile holds one degree level only -> that level.
    3. The model's answer is a level the profile holds -> keep it.
    Otherwise None: overstating a degree is as false as understating it, so a
    multi-degree profile is never answered by guessing which row this is.
    """
    levels = [(isced_level(e.get("degree")), (e.get("institution") or "")) for e in (education or [])]
    held = {lv for lv, _ in levels if lv is not None}
    if not held:
        return None
    inst = _norm(row_institution) if row_institution else ""
    if inst:
        for lv, name in levels:
            n = _norm(name)
            if lv is not None and n and (n in inst or inst in n):
                return lv
    if len(held) == 1:
        return next(iter(held))
    m = isced_level(model_value)
    return m if m in held else None
