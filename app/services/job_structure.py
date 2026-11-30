"""
Structure extracted from a posting body — the data we already paid to fetch.

Measured on 2,583 live jobs: 85% carry a real posting body of 500+ characters,
and yet `salary_range` was populated on **zero** of them while `work_mode` sat
at 2.7% and `job_type` at 5.1%. Those three are user-facing filters, so the
filters were running on almost nothing.

The cause was ordering, not capability (CLAUDE.md §0.5). `_detect_job_metadata`
runs during Stage 1 ingest, when all we hold is the listing teaser — a snippet
almost never says whether a role is hybrid or permanent. The real body arrives
in Stage 1b, minutes later, and nothing ever re-read it. We fetched the answer
and threw it away.

This module holds the extraction that only a body can support. It is
deliberately deterministic and model-free: a salary line is a number next to a
currency, not a judgement, and paying a model to read one would be the exact
waste §0.6 exists to prevent.

`skills_required` is deliberately NOT extracted here. Deciding that "led the
Azure migration" evidences Azure is a semantic judgement, and pinning it to a
hand-written vocabulary now would bake in exactly the brittleness the semantic
matching work (SM1) exists to remove. It stays empty, and the Inspect view says
why, rather than being filled with something that looks like data.
"""

import re
from typing import Optional

#: Currencies seen in the markets this app targets. Data, not logic (§0.1) —
#: adding a market is a list entry, never a new branch.
CURRENCIES = {
    "CHF": ["chf", "sfr", "fr."],
    "EUR": ["eur", "€"],
    "USD": ["usd", "us$", "$"],
    "GBP": ["gbp", "£"],
    "AED": ["aed", "dhs", "dirham", "dirhams"],
    "SGD": ["sgd"],
    "INR": ["inr", "rs.", "₹"],
}

#: A currency token immediately followed by a token map back to the code.
_TOKEN_TO_CODE = {tok: code for code, toks in CURRENCIES.items() for tok in toks}

#: Amounts as they are actually written in postings: `120'000` (Swiss),
#: `120.000` (German), `120,000`, `120 000`, `120k`, `120.5k`.
_AMOUNT = r"\d{1,3}(?:[ '’.,]\d{3})+(?:\.\d{1,2})?|\d{2,3}(?:[.,]\d)?\s?[kK]\b|\d{4,7}(?:\.\d{1,2})?"

#: `CHF 120'000 - 140'000` / `120'000 – 140'000 CHF` / `EUR 90k–110k`
_RANGE_RE = re.compile(
    r"(?P<cur1>chf|sfr|eur|usd|gbp|aed|sgd|inr|€|£|\$)?\s*"
    r"(?P<lo>" + _AMOUNT + r")"
    # Swiss postings write "132 000 CHF and 198 000 CHF" — the currency sits
    # between the low figure and the separator. Without this the range failed
    # to match and the low figure was reported alone, halving the advertised
    # offer.
    r"\s*(?P<cur0>chf|sfr|eur|usd|gbp|aed|sgd|inr|€|£|\$)?"
    r"\s*(?:-|–|—|to|bis|à|and|und|et)\s*"
    r"(?P<cur2>chf|sfr|eur|usd|gbp|aed|sgd|inr|€|£|\$)?\s*"
    r"(?P<hi>" + _AMOUNT + r")"
    r"\s*(?P<cur3>chf|sfr|eur|usd|gbp|aed|sgd|inr|€|£|\$)?",
    re.I,
)

#: A single figure carrying a currency: `CHF 130'000 per year`.
_SINGLE_RE = re.compile(
    r"(?P<cur1>chf|sfr|eur|usd|gbp|aed|sgd|inr|€|£|\$)\s*(?P<amt>" + _AMOUNT + r")"
    r"|(?P<amt2>" + _AMOUNT + r")\s*(?P<cur2>chf|sfr|eur|usd|gbp|aed|sgd|inr|€|£|\$)",
    re.I,
)

#: Words that make a nearby number something other than pay. Without these,
#: "founded in 1998", "over 5,000 employees" and "CHF 2.4 billion revenue" all
#: read as salaries — and a wrong salary is worse than none, because the user
#: filters on it and never sees what it hid.
_DISQUALIFIERS = [
    "employees", "mitarbeitende", "mitarbeiter", "revenue", "umsatz", "turnover",
    "founded", "gegründet", "customers", "kunden", "users", "patients",
    "million", "billion", "milliarden", "millionen", "bn", "sqm", "m2",
    "square", "shares", "market cap", "invested", "funding", "raised",
    # `earn up to £1,500 for referring them` was stored as the pay for a
    # bar job, because "wage" appeared elsewhere in the same benefits block.
    "referring", "referral", "refer a friend", "refer someone", "signing bonus",
]

#: Words that make a nearby number pay. At least one must appear in the window
#: for a bare range to count: a posting is full of numbers, and only a few of
#: them are money (§0.2 — reject on positive evidence, don't guess).
_SALARY_CONTEXT = [
    "salary", "salaries", "compensation", "remuneration", "pay", "package",
    "gehalt", "lohn", "vergütung", "jahresgehalt", "salaire", "rémunération",
    "stipendio", "salario", "annual", "per year", "p.a.", "pro jahr",
    "jährlich", "per annum", "base", "ctc", "per month", "pro monat",
    "monthly", "hourly", "per hour", "pro stunde", "day rate", "daily rate",
    "tagessatz",
]

#: How far either side of a match we look for the words above.
_WINDOW = 140

#: Above this a figure is a company statistic, not a wage. There is deliberately
#: no lower bound: `_AMOUNT` cannot match anything under 1,000 (it needs four
#: digits, a thousands separator, or `k` notation), so a floor would be dead
#: code — and a constant that can never fire reads like a guard that is working.
_MAX_PLAUSIBLE = 2_000_000


def _to_number(raw: str) -> Optional[int]:
    """`120'000`, `120.000`, `120,000`, `120 000`, `120k` -> 120000."""
    s = raw.strip().lower().replace("’", "'")
    # `198,800.0` — a trailing one-or-two digit decimal group is cents, and no
    # advertised salary depends on them.
    s = re.sub(r"\.\d{1,2}$", "", s)
    if s.endswith("k"):
        s = s[:-1].strip()
        try:
            return int(round(float(s.replace(",", ".")) * 1000))
        except ValueError:
            return None
    # Every separator here is a thousands separator: Swiss postings write
    # 120'000, German ones 120.000, English ones 120,000. A decimal salary is
    # not a thing anyone advertises.
    for sep in ("'", ".", ",", " ", " "):
        s = s.replace(sep, "")
    try:
        return int(s)
    except ValueError:
        return None


#: Pay periods, longest phrase first so "per month" wins over "month".
_PERIODS = [
    (" / month", ["per month", "pro monat", "monthly", "monatlich", "mensuel",
                  "- monthly", "p.m."]),
    (" / day", ["day rate", "daily rate", "tagessatz", "per day", "pro tag"]),
    (" / hour", ["per hour", "pro stunde", "hourly", "stundenlohn", "/hr"]),
]


#: Words that make a period marker describe something other than the base pay.
#: `$65k - $75K base salary plus monthly bonus potential` was labelled "/ month".
_PERIOD_NOT_PAY = ["bonus", "incentive", "target", "commission", "allowance",
                   "meeting", "report", "review", "rent"]

#: How far either side of the figure a period marker still refers to it. The
#: 140-character context window is right for deciding *whether* something is
#: pay and far too wide for deciding *per what* — the unit is written next to
#: the number or not at all.
_PERIOD_WINDOW = 32


def _period(text: str, start: int, end: int) -> str:
    """
    The unit, when the posting states a non-annual one.

    A monthly 2,200 stored next to an annual 120,000 in the same column is not
    comparable, and the user filters on that column. Annual is left unmarked
    because it is the overwhelming default and labelling it adds noise.
    """
    win = text[max(0, start - _PERIOD_WINDOW): end + _PERIOD_WINDOW].lower()
    for suffix, markers in _PERIODS:
        for mk in markers:
            i = win.find(mk)
            if i == -1:
                continue
            if any(w in win[i: i + len(mk) + 20] for w in _PERIOD_NOT_PAY):
                continue
            return suffix
    return ""


def _code_for(*tokens: Optional[str]) -> Optional[str]:
    for tok in tokens:
        if tok:
            code = _TOKEN_TO_CODE.get(tok.strip().lower())
            if code:
                return code
    return None


def _window(text: str, start: int, end: int) -> str:
    return text[max(0, start - _WINDOW): end + _WINDOW].lower()


def _is_year(value: int, raw: str) -> bool:
    """
    `2024`, `2026` — four bare digits in the calendar range. Observed producing
    `EUR 2'026` from "Added 24/07/2026" and `CHF 2'024` from a copyright line.
    A grouped figure (`2'024`) is safe; only an ungrouped one is ambiguous.
    """
    return 1900 <= value <= 2100 and raw.strip().isdigit()


def _plausible(*values: Optional[int]) -> bool:
    vals = [v for v in values if v is not None]
    return bool(vals) and all(v <= _MAX_PLAUSIBLE for v in vals)


def extract_salary(text: Optional[str]) -> Optional[str]:
    """
    The advertised pay, as a display string, or None when the posting is silent.

    None is the honest and common answer — most Swiss postings state no salary
    at all — and it must stay distinguishable from "we failed to look" (§5
    invariant 2). The Inspect view renders the difference.

    Returns a normalised string (`"CHF 120'000 - 140'000"`) rather than numbers
    because that is what the column holds and what the UI shows; a numeric range
    is worth adding the day something filters on it, not before.
    """
    if not text:
        return None
    body = text[:20000]  # pay is stated near the top; bound the scan

    # Spans where a range matched but was rejected. The single-figure pass must
    # not then read one half of it: `CHF 140'000 - 120'000` is a malformed
    # range, and reporting "CHF 140'000" turns a typo into a confident answer.
    rejected: list = []

    # A range is far stronger evidence than a lone figure, so try it first.
    for m in _RANGE_RE.finditer(body):
        lo, hi = _to_number(m.group("lo")), _to_number(m.group("hi"))
        if lo is not None and _is_year(lo, m.group("lo")):
            continue
        if lo is None or hi is None or hi <= lo or not _plausible(lo, hi):
            rejected.append((m.start(), m.end()))
            continue
        win = _window(body, m.start(), m.end())
        if any(d in win for d in _DISQUALIFIERS):
            continue
        code = _code_for(m.group("cur1"), m.group("cur0"), m.group("cur2"), m.group("cur3"))
        if not code or not any(c in win for c in _SALARY_CONTEXT):
            # A range needs BOTH a currency and a salary word. Accepting a
            # currency-less range produced 22 rows reading `90'000 - 100'000`
            # with no unit — and every one of them came from a "similar jobs"
            # sidebar rather than the posting itself, so three unrelated jobs
            # were given the same figure.
            continue
        return f"{code} {lo:,} - {hi:,}{_period(body, m.start(), m.end())}".replace(",", "'")

    # A single figure needs an explicit currency AND a salary word.
    for m in _SINGLE_RE.finditer(body):
        if any(a <= m.start() < b for a, b in rejected):
            continue
        raw = m.group("amt") or m.group("amt2") or ""
        amt = _to_number(raw)
        if amt is None or not _plausible(amt) or _is_year(amt, raw):
            continue
        win = _window(body, m.start(), m.end())
        if any(d in win for d in _DISQUALIFIERS):
            continue
        if not any(c in win for c in _SALARY_CONTEXT):
            continue
        code = _code_for(m.group("cur1"), m.group("cur2"))
        if not code:
            continue
        return f"{code} {amt:,}{_period(body, m.start(), m.end())}".replace(",", "'")

    return None
