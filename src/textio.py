"""Shared text decoding for the text-based converters."""

from __future__ import annotations

import codecs

from .errors import CorruptInputError, InvalidOptionError
from .pipeline import Context


def decode_bytes(data: bytes, encoding: str | None, ctx: Context) -> str:
    """Decode uploaded bytes.

    With an explicit ``encoding`` decoding is strict. Otherwise: UTF-16 BOM ->
    UTF-8 (BOM tolerated) -> Windows-1252 fallback with a warning.
    """
    if encoding and encoding.lower() != "auto":
        if encoding.lower().replace("_", "-") in ("utf-8", "utf8"):
            encoding = "utf-8-sig"  # tolerate a BOM instead of leaking U+FEFF into the first field
        try:
            return data.decode(encoding)
        except LookupError:
            raise InvalidOptionError(f"Unknown text encoding {encoding!r}.", details={"option": "encoding"}) from None
        except UnicodeDecodeError as exc:
            raise CorruptInputError(
                f"The file is not valid {encoding}: {exc.reason} at byte {exc.start}.",
                details={"encoding": encoding, "byte": exc.start},
            ) from None
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            raise CorruptInputError("The file has a UTF-16 byte-order mark but is not valid UTF-16.") from None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        ctx.warn("Input is not valid UTF-8; it was decoded as Windows-1252 instead.")
        return data.decode("cp1252", errors="replace")
