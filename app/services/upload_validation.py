"""
Upload validation — the boundary that decides what may enter ``uploads/``.

Why this exists (SEC-2): ``POST /documents/upload`` validated only the
``document_type`` form field. Any file of any name and any content was written
to disk under a UUID that kept the caller's extension, and ``uploads/`` was then
served as plain static files from the application's own origin. That is a
complete stored-XSS chain: upload ``x.html``, fetch it from the app's origin,
read the bearer token out of ``localStorage``.

Two halves of the fix live here, because both are *the same question asked twice*
and §0.5 says one owner per answer:

1. what may be stored  — :func:`validate_upload`
2. what it is served as — :data:`ALLOWED` (never the browser-supplied MIME type)

Design notes
------------
* **The extension allowlist is the gate, and the magic bytes are the proof.**
  An extension is a claim by the caller; the first few bytes are evidence. A
  ``.pdf`` that does not begin ``%PDF-`` is rejected rather than stored and
  later served as ``application/pdf``.
* **The served content type comes from this table, never from the upload.**
  ``UploadFile.content_type`` is attacker-controlled; trusting it is how a
  ``.png`` gets served as ``text/html``.
* **The display filename is sanitised at the boundary.** It is rendered into
  the frontend with ``innerHTML``, so ``<img onerror=…>.pdf`` would execute
  there. Sanitising on the way in means every existing reader is safe without
  having to find them all.
* **Rejection is loud** (§0.2 rule 3): a 400 naming the reason, never a silent
  drop or a stored file nobody can open.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Iterable, Optional

from app.config import settings


class UploadRejected(ValueError):
    """A candidate upload failed validation. The message is user-facing."""


@dataclass(frozen=True)
class UploadKind:
    """What one allowed extension means, for storage and for serving."""

    content_type: str
    # Byte prefixes that prove the content matches the extension. Empty means
    # the format has no magic number (plain text) and is checked another way.
    magic: tuple[bytes, ...] = ()
    # May the browser render this in place? Anything that could execute script
    # in our origin must be False, so it is downloaded instead of run.
    inline_safe: bool = False
    is_image: bool = False


# The single source of truth for both halves. Keyed by lowercase extension
# including the dot, to match ``os.path.splitext``.
ALLOWED: dict[str, UploadKind] = {
    ".pdf": UploadKind("application/pdf", (b"%PDF-",), inline_safe=True),
    ".docx": UploadKind(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        (b"PK\x03\x04",),
    ),
    ".doc": UploadKind("application/msword", (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",)),
    ".txt": UploadKind("text/plain; charset=utf-8"),
    ".png": UploadKind("image/png", (b"\x89PNG\r\n\x1a\n",), inline_safe=True, is_image=True),
    ".jpg": UploadKind("image/jpeg", (b"\xff\xd8\xff",), inline_safe=True, is_image=True),
    ".jpeg": UploadKind("image/jpeg", (b"\xff\xd8\xff",), inline_safe=True, is_image=True),
}

# Content types we will *never* emit for a stored file, whatever is claimed.
# Kept as a belt-and-braces assertion so a future entry in ALLOWED cannot
# reintroduce the original vulnerability without tripping a test.
FORBIDDEN_CONTENT_TYPES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
        "text/xml",
        "application/xml",
        "application/javascript",
        "text/javascript",
    }
)

_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9 ._()\[\]#&+,'-]")
_COLLAPSE_SPACE = re.compile(r"\s+")
MAX_DISPLAY_FILENAME = 160


def allowed_extensions() -> tuple[str, ...]:
    """Extensions permitted, intersected with the operator's configured list.

    ``settings.allowed_file_types`` existed and was never read. It is honoured
    here so an operator can *narrow* the set, but it can never *widen* it to a
    type this module has no serving rules for.
    """
    configured = {str(e).lower().strip() for e in (settings.allowed_file_types or [])}
    configured = {e if e.startswith(".") else f".{e}" for e in configured if e}
    if not configured:
        return tuple(sorted(ALLOWED))
    return tuple(sorted(e for e in ALLOWED if e in configured))


def max_upload_bytes() -> int:
    """The configured cap, in bytes. ``max_upload_size_mb`` was never enforced."""
    mb = getattr(settings, "max_upload_size_mb", 10) or 10
    return int(mb) * 1024 * 1024


def extension_of(filename: str) -> str:
    """Lowercase extension of ``filename``, basename-only so a path cannot leak."""
    base = os.path.basename((filename or "").replace("\\", "/"))
    return os.path.splitext(base)[1].lower()


def safe_display_filename(filename: str, fallback: str = "upload") -> str:
    """A filename safe to store and to render into HTML.

    Strips any directory component, removes everything outside a conservative
    character set, collapses whitespace and caps the length. The extension is
    preserved only if it is one we allow, so the displayed name cannot claim to
    be something the stored file is not.
    """
    base = os.path.basename((filename or "").replace("\\", "/")).strip()
    ext = extension_of(base)
    stem = base[: -len(ext)] if ext else base
    stem = _COLLAPSE_SPACE.sub(" ", _UNSAFE_FILENAME_CHARS.sub("", stem)).strip(" .")
    if not stem:
        stem = fallback
    if ext not in ALLOWED:
        ext = ""
    return (stem[: MAX_DISPLAY_FILENAME - len(ext)] + ext) or fallback


def content_type_for(filename: str) -> str:
    """The type a stored file is served as — from our table, never from the upload."""
    kind = ALLOWED.get(extension_of(filename))
    if kind is None or kind.content_type.split(";")[0].strip() in FORBIDDEN_CONTENT_TYPES:
        # Unknown or dangerous: hand it to the user as opaque bytes.
        return "application/octet-stream"
    return kind.content_type


def is_inline_safe(filename: str) -> bool:
    """Whether this file may be rendered in place rather than downloaded."""
    kind = ALLOWED.get(extension_of(filename))
    return bool(kind and kind.inline_safe)


def _looks_like_text(head: bytes) -> bool:
    """A plain-text file has no NUL bytes and decodes as UTF-8 or Latin-1."""
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
        return True
    except UnicodeDecodeError:
        try:
            head.decode("latin-1")
            return True
        except UnicodeDecodeError:
            return False


def _magic_matches(magic: Iterable[bytes], content: bytes) -> bool:
    return any(content.startswith(prefix) for prefix in magic)


@dataclass(frozen=True)
class ValidatedUpload:
    """The result of a successful validation — what the caller should store."""

    display_filename: str
    extension: str
    content_type: str
    size: int


def validate_upload(
    *,
    filename: str,
    content: bytes,
    document_type: Optional[str] = None,
) -> ValidatedUpload:
    """Decide whether ``content`` may be stored, and under what name.

    Raises :class:`UploadRejected` with a user-facing reason. Never returns a
    partially-valid result: an invalid upload is unrepresentable (§0.2 rule 1).
    """
    if not content:
        raise UploadRejected("The file is empty.")

    cap = max_upload_bytes()
    if len(content) > cap:
        raise UploadRejected(
            f"File is {len(content) / 1048576:.1f} MB, which exceeds the "
            f"{cap // 1048576} MB limit."
        )

    ext = extension_of(filename)
    permitted = allowed_extensions()
    if not ext:
        raise UploadRejected(
            "The file has no extension, so its type cannot be determined. "
            f"Allowed types: {', '.join(permitted)}."
        )
    if ext not in permitted:
        raise UploadRejected(
            f"Files of type '{ext}' are not accepted. "
            f"Allowed types: {', '.join(permitted)}."
        )

    kind = ALLOWED[ext]
    head = content[:512]
    if kind.magic:
        if not _magic_matches(kind.magic, content):
            raise UploadRejected(
                f"The file does not contain {ext} data despite its name. "
                "Rename it to its real type and upload it again."
            )
    elif not _looks_like_text(head):
        raise UploadRejected(
            f"The file is named '{ext}' but contains binary data, not text."
        )

    if document_type == "profile_picture" and not kind.is_image:
        raise UploadRejected(
            "A profile picture must be a PNG or JPEG image."
        )

    return ValidatedUpload(
        display_filename=safe_display_filename(filename),
        extension=ext,
        content_type=kind.content_type,
        size=len(content),
    )
