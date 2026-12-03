"""
How this app presents itself to a website — one definition (§0.5 rule 2).

Four modules each carried their own User-Agent and nothing else. A request
with no ``Accept`` header is refused by some servers outright: measured
2026-12-02, group.schindler.com answered 406 to the bare User-Agent and 200
(redirecting to job.schindler.com, 119 Swiss jobs) once ``Accept`` was sent.
The source was labelled dead while the site was fine.
"""
from typing import Dict

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
JSON_ACCEPT = "application/json, text/plain, */*"


def browser_headers(accept: str = HTML_ACCEPT) -> Dict[str, str]:
    """The headers an ordinary browser sends. A fresh dict each call."""
    return {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en,de;q=0.8,fr;q=0.6,it;q=0.4",
    }


def response_text(resp) -> str:
    """The response body as text, in its real encoding — one decoder for every page.

    When the header names no charset, `requests` assumes Latin-1. publicjobs.ch
    serves UTF-8 that way: all 945 of its live postings were stored as "fÃ¼r"
    (measured 2026-12-02), so no German heading or keyword in them could match.
    UTF-8 is self-checking: bytes that decode strictly are UTF-8.
    """
    ctype = str((getattr(resp, "headers", None) or {}).get("content-type", "")).lower()
    raw = getattr(resp, "content", None)
    if "charset" not in ctype and isinstance(raw, (bytes, bytearray)) and raw:
        try:
            return bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            if getattr(resp, "apparent_encoding", None):
                return bytes(raw).decode(resp.apparent_encoding, errors="replace")
    return getattr(resp, "text", "") or ""
