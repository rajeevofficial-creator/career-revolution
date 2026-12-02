"""
Country Resolver — single source of truth for "which country are we operating in?".

Every country-scoped operation (source discovery, job ingestion, scoring,
search filtering) must resolve its country through this module so that the
JobSource.country column and the query filters can never drift apart.

Design rules:
  1. Only ever return a country from SUPPORTED_COUNTRIES, or None.
     Free-text passthrough is what produced JobSource.country = "4414 Füllinsdorf"
     and split the source registry in two.
  2. Prefer the user's explicit target (desired_location) over their home
     address (location). Where you live is not where you want to work.
  3. Resolution is deliberately layered: exact name -> alias -> ISO code ->
     postal-code pattern -> city. Each layer is stricter than a substring scan.
"""

import logging
import re
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_COUNTRY = "Switzerland"

# Canonical names. These strings are what gets written to JobSource.country
# and what /jobs/sources/countries must hand back to the frontend.
SUPPORTED_COUNTRIES: List[str] = [
    "Switzerland", "Germany", "Austria", "UK", "USA", "France", "Netherlands",
    "Sweden", "Denmark", "Norway", "Finland", "Ireland", "Luxembourg",
    "Belgium", "Spain", "Italy", "Poland", "Singapore", "Australia",
    "Canada", "India", "UAE",
]

# ISO 3166-1 alpha-2 -> canonical name.
ISO_CODES: Dict[str, str] = {
    "CH": "Switzerland", "DE": "Germany", "AT": "Austria", "GB": "UK",
    "UK": "UK", "US": "USA", "FR": "France", "NL": "Netherlands",
    "SE": "Sweden", "DK": "Denmark", "NO": "Norway", "FI": "Finland",
    "IE": "Ireland", "LU": "Luxembourg", "BE": "Belgium", "ES": "Spain",
    "IT": "Italy", "PL": "Poland", "SG": "Singapore", "AU": "Australia",
    "CA": "Canada", "IN": "India", "AE": "UAE",
}

# ISO 3166-1 alpha-3 -> canonical name. Workday ("CHE"), SuccessFactors
# ("Rapperswil-Jona, CHE") and many ATS feeds use the three-letter code.
ISO3_CODES: Dict[str, str] = {
    "CHE": "Switzerland", "DEU": "Germany", "AUT": "Austria", "GBR": "UK",
    "USA": "USA", "FRA": "France", "NLD": "Netherlands", "SWE": "Sweden",
    "DNK": "Denmark", "NOR": "Norway", "FIN": "Finland", "IRL": "Ireland",
    "LUX": "Luxembourg", "BEL": "Belgium", "ESP": "Spain", "ITA": "Italy",
    "POL": "Poland", "SGP": "Singapore", "AUS": "Australia", "CAN": "Canada",
    "IND": "India", "ARE": "UAE",
}

# Native-language and colloquial names.
ALIASES: Dict[str, str] = {
    "schweiz": "Switzerland", "suisse": "Switzerland", "svizzera": "Switzerland",
    "svizra": "Switzerland", "helvetia": "Switzerland", "confoederatio helvetica": "Switzerland",
    "deutschland": "Germany", "allemagne": "Germany", "germania": "Germany",
    "österreich": "Austria", "oesterreich": "Austria", "autriche": "Austria",
    "united kingdom": "UK", "great britain": "UK", "england": "UK",
    "scotland": "UK", "wales": "UK", "northern ireland": "UK", "britain": "UK",
    "united states": "USA", "united states of america": "USA", "america": "USA",
    "frankreich": "France", "francia": "France",
    "nederland": "Netherlands", "holland": "Netherlands", "the netherlands": "Netherlands",
    "pays-bas": "Netherlands",
    "sverige": "Sweden", "danmark": "Denmark", "norge": "Norway",
    "suomi": "Finland", "eire": "Ireland", "republic of ireland": "Ireland",
    "letzebuerg": "Luxembourg", "luxemburg": "Luxembourg",
    "belgique": "Belgium", "belgie": "Belgium", "belgië": "Belgium",
    "españa": "Spain", "espana": "Spain", "espagne": "Spain",
    "italia": "Italy", "italie": "Italy",
    "polska": "Poland", "bharat": "India",
    # UAE. "Emirates" alone is deliberately excluded — it is an airline, and a
    # job at Emirates is not evidence of a country (§0.1: data, not guesswork).
    "united arab emirates": "UAE", "u.a.e.": "UAE", "uae": "UAE",
    "الإمارات": "UAE", "dubai": "UAE", "abu dhabi": "UAE",
}

# Postal-code shapes that are distinctive enough to identify a country on their
# own. Deliberately narrow: 4-digit codes are shared by CH/AT/BE/DK, so they are
# only decisive in combination with a city (handled by the city layer).
POSTAL_PATTERNS: List[tuple] = [
    (re.compile(r"\bCH[- ]?\d{4}\b", re.I), "Switzerland"),
    (re.compile(r"\bD[- ]?\d{5}\b"), "Germany"),
    (re.compile(r"\bA[- ]?\d{4}\b"), "Austria"),
    (re.compile(r"\bL[- ]?\d{4}\b"), "Luxembourg"),
]

# City -> country. Used as the last resort before giving up, and as the
# disambiguator for bare 4-digit postal codes.
CITY_TO_COUNTRY: Dict[str, str] = {}


def _register_cities(country: str, cities: List[str]) -> None:
    for city in cities:
        CITY_TO_COUNTRY[city.lower()] = country


_register_cities("Switzerland", [
    "Zürich", "Zurich", "Basel", "Basel-Stadt", "Basel-Landschaft", "Geneva",
    "Genève", "Genf", "Bern", "Berne", "Lausanne", "Luzern", "Lucerne",
    "Lugano", "Zug", "Winterthur", "St. Gallen", "St Gallen", "Sankt Gallen",
    "Baden", "Aarau", "Olten", "Solothurn", "Fribourg", "Freiburg",
    "Neuchâtel", "Neuchatel", "Sion", "Chur", "Thun", "Biel", "Bienne",
    "Kaiseraugst", "Füllinsdorf", "Fuellinsdorf", "Liestal", "Pratteln",
    "Muttenz", "Allschwil", "Reinach", "Rheinfelden", "Vaud", "Valais",
    "Jura", "Ticino", "Aargau", "Thurgau", "Schaffhausen", "Schwyz",
])
_register_cities("Germany", [
    "Berlin", "Munich", "München", "Muenchen", "Hamburg", "Frankfurt",
    "Cologne", "Köln", "Koeln", "Stuttgart", "Düsseldorf", "Duesseldorf",
    "Leipzig", "Dortmund", "Essen", "Bremen", "Hannover", "Nuremberg",
    "Nürnberg", "Mannheim", "Karlsruhe", "Freiburg im Breisgau", "Lörrach",
    "Weil am Rhein",
])
_register_cities("UAE", [
    "Dubai", "Abu Dhabi", "Sharjah", "Ajman", "Fujairah", "Ras Al Khaimah",
    "Umm Al Quwain", "Al Ain", "DIFC", "Jebel Ali", "Dubai Internet City",
    "Dubai Media City", "Masdar City", "Yas Island",
])
_register_cities("Austria", [
    "Vienna", "Wien", "Graz", "Linz", "Salzburg", "Innsbruck", "Klagenfurt",
])
_register_cities("UK", [
    "London", "Manchester", "Birmingham", "Leeds", "Glasgow", "Edinburgh",
    "Bristol", "Liverpool", "Sheffield", "Newcastle", "Cambridge", "Oxford",
])
_register_cities("USA", [
    "New York", "San Francisco", "Seattle", "Chicago", "Los Angeles",
    "Boston", "Austin", "Denver", "Atlanta", "Washington DC",
])
_register_cities("France", [
    "Paris", "Lyon", "Marseille", "Bordeaux", "Toulouse", "Lille", "Nantes",
    "Strasbourg", "Mulhouse", "Saint-Louis", "Grenoble", "Nice",
])
_register_cities("Netherlands", [
    "Amsterdam", "Rotterdam", "The Hague", "Den Haag", "Utrecht", "Eindhoven",
])
_register_cities("India", [
    "Mumbai", "Bangalore", "Bengaluru", "Delhi", "New Delhi", "Hyderabad",
    "Chennai", "Pune", "Kolkata", "Ahmedabad", "Noida", "Gurgaon", "Gurugram",
])
_register_cities("Singapore", ["Singapore"])
_register_cities("Belgium", ["Brussels", "Bruxelles", "Antwerp", "Ghent", "Leuven"])
_register_cities("Spain", ["Madrid", "Barcelona", "Valencia", "Seville", "Bilbao"])
_register_cities("Italy", ["Rome", "Milan", "Milano", "Turin", "Torino", "Naples", "Bologna"])
_register_cities("Sweden", ["Stockholm", "Gothenburg", "Göteborg", "Malmö"])
_register_cities("Denmark", ["Copenhagen", "København", "Aarhus"])
_register_cities("Norway", ["Oslo", "Bergen", "Trondheim"])
_register_cities("Finland", ["Helsinki", "Espoo", "Tampere"])
_register_cities("Ireland", ["Dublin", "Cork", "Galway", "Limerick"])
_register_cities("Luxembourg", ["Luxembourg City"])
_register_cities("Poland", ["Warsaw", "Warszawa", "Krakow", "Kraków", "Wroclaw", "Gdansk"])
_register_cities("Australia", ["Sydney", "Melbourne", "Brisbane", "Perth", "Canberra"])
_register_cities("Canada", ["Toronto", "Vancouver", "Montreal", "Montréal", "Ottawa", "Calgary"])

# Longest-first so "New Delhi" wins over "Delhi" and "Basel-Stadt" over "Basel".
_CITY_KEYS_BY_LENGTH = sorted(CITY_TO_COUNTRY.keys(), key=len, reverse=True)

_CANONICAL_LOOKUP = {c.lower(): c for c in SUPPORTED_COUNTRIES}


def normalize_country(value: Optional[str]) -> Optional[str]:
    """
    Map an arbitrary string to a canonical supported country name.

    Returns None when the value cannot be confidently resolved — callers must
    handle None rather than receiving the raw input back.
    """
    if not value or not str(value).strip():
        return None

    raw = str(value).strip()
    lowered = raw.lower()

    # 1. Already canonical.
    if lowered in _CANONICAL_LOOKUP:
        return _CANONICAL_LOOKUP[lowered]

    # 2. Native-language / colloquial alias, whole-string.
    if lowered in ALIASES:
        return ALIASES[lowered]

    # 3. Bare ISO code, whole-string only ("CH", not any word containing "ch").
    if raw.upper() in ISO_CODES and len(raw) <= 3:
        return ISO_CODES[raw.upper()]
    if raw.upper() in ISO3_CODES and len(raw) == 3:
        return ISO3_CODES[raw.upper()]

    # 4. Country name or alias appearing as a whole word inside a longer string
    #    (e.g. "Basel, Switzerland" or "8000 Zürich, Schweiz").
    for name, canonical in list(_CANONICAL_LOOKUP.items()) + list(ALIASES.items()):
        if re.search(r"\b" + re.escape(name) + r"\b", lowered):
            return canonical

    # 5. Distinctive postal-code pattern.
    for pattern, canonical in POSTAL_PATTERNS:
        if pattern.search(raw):
            return canonical

    # 6. Known city, longest match first.
    for city in _CITY_KEYS_BY_LENGTH:
        if re.search(r"\b" + re.escape(city) + r"\b", lowered):
            return CITY_TO_COUNTRY[city]

    return None


def resolve_country(profile, fallback: str = DEFAULT_COUNTRY) -> str:
    """
    Determine the operating country for a user profile.

    Priority:
      1. desired_location — the country the user wants to work in.
      2. location         — their home/postal address.
      3. fallback.

    Each candidate is normalised; unresolvable candidates fall through to the
    next rather than being returned verbatim.
    """
    if profile is None:
        return fallback

    candidates = [
        ("desired_location", getattr(profile, "desired_location", None)),
        ("location", getattr(profile, "location", None)),
    ]

    for field, value in candidates:
        resolved = normalize_country(value)
        if resolved:
            return resolved
        if value:
            logger.debug(
                "Country resolver: could not resolve %s=%r, trying next candidate",
                field, value,
            )

    logger.info(
        "Country resolver: no resolvable country on profile (user_id=%s); using fallback %s",
        getattr(profile, "user_id", "?"), fallback,
    )
    return fallback


def country_from_name(value: Optional[str]) -> Optional[str]:
    """A canonical country only when *value* IS a country (name, alias, ISO-2
    or ISO-3 code) — never by finding a city or a word inside it.

    Use it to pick a country filter from a list of values: normalize_country()
    reads "Zurich" as Switzerland, so a city facet would be taken for the
    country and silently narrow the capture to one city."""
    if not value or not str(value).strip():
        return None
    raw = str(value).strip()
    low = raw.lower()
    if low in _CANONICAL_LOOKUP:
        return _CANONICAL_LOOKUP[low]
    if low in ALIASES:
        return ALIASES[low]
    up = raw.upper()
    if len(raw) == 2 and up in ISO_CODES:
        return ISO_CODES[up]
    if len(raw) == 3 and up in ISO3_CODES:
        return ISO3_CODES[up]
    return None


def iso2_for(country: Optional[str]) -> Optional[str]:
    """ISO alpha-2 code of a canonical country ("Switzerland" -> "CH")."""
    for code, name in ISO_CODES.items():
        if name == country and code != "UK":
            return code
    return None
