"""Helpers shared by the PDF-related converters."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import Settings
from ..errors import CorruptInputError, InvalidOptionError, PasswordRequiredError, ValidationError
from ..options import Option

PASSWORD_OPTION = Option("password", "str", "", "Password for an encrypted PDF.", secret=True)
PAGES_OPTION = Option("pages", "str", "all", "Pages to convert, 1-based, e.g. '1-3,5' or 'all'.")


def get_pymupdf() -> Any:
    """Import PyMuPDF with its console chatter kept off stdout (stdout carries CLI/worker output)."""
    import os

    os.environ.setdefault("PYMUPDF_MESSAGE", "fd:2")
    os.environ.setdefault("PYMUPDF_LOG", "fd:2")
    import pymupdf

    if hasattr(pymupdf, "no_recommend_layout"):
        pymupdf.no_recommend_layout()
    return pymupdf


def open_pdf(path: Path, password: str, settings: Settings) -> Any:
    """Open a PDF defensively: handle damage, encryption, empty and oversized files."""
    pymupdf = get_pymupdf()

    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:  # pymupdf raises several unrelated types for bad input
        raise CorruptInputError("The PDF is damaged or cannot be read.") from exc
    if doc.needs_pass:
        if not password:
            doc.close()
            raise PasswordRequiredError(
                "The PDF is password-protected. Supply the 'password' option.",
                details={"password_required": True},
            )
        if not doc.authenticate(password):
            doc.close()
            raise PasswordRequiredError("The PDF password is incorrect.", details={"password_required": True})
    if doc.page_count == 0:
        doc.close()
        raise CorruptInputError("The PDF has no pages.")
    if doc.page_count > settings.max_pdf_pages:
        count = doc.page_count
        doc.close()
        raise ValidationError(
            f"The PDF has {count} pages; the limit is {settings.max_pdf_pages}.",
            details={"limit_pages": settings.max_pdf_pages},
        )
    return doc


def parse_pages(spec: str, page_count: int) -> list[int]:
    """Parse '1-3,5' into zero-based page indexes (sorted, de-duplicated)."""
    spec = (spec or "all").strip().lower()
    if spec in ("", "all"):
        return list(range(page_count))
    pages: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        try:
            if "-" in part:
                a, b = part.split("-", 1)
                lo, hi = int(a), int(b)
            else:
                lo = hi = int(part)
        except ValueError:
            raise InvalidOptionError(
                f"Option 'pages' is not a valid page list: {spec!r} (use e.g. '1-3,5').",
                details={"option": "pages"},
            ) from None
        if lo < 1 or hi < lo:
            raise InvalidOptionError(f"Option 'pages' has an invalid range: {part!r}.", details={"option": "pages"})
        if hi > page_count:
            raise InvalidOptionError(
                f"Option 'pages' refers to page {hi} but the document has {page_count} page(s).",
                details={"option": "pages", "page_count": page_count},
            )
        pages.update(range(lo - 1, hi))
    return sorted(pages)
