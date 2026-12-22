"""Format registry and content-based input validation.

Binary formats are identified by magic bytes rather than trusting the filename
extension; text formats (CSV/JSON/Markdown) are validated as plain text.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .errors import (
    CorruptInputError,
    EmptyFileError,
    FileTooLargeError,
    FormatMismatchError,
    UnsupportedFormatError,
)


@dataclass(frozen=True)
class Format:
    id: str
    label: str
    category: str  # "document" | "data" | "image"
    media_type: str
    extensions: tuple[str, ...]
    text: bool = False

    @property
    def ext(self) -> str:
        return self.extensions[0]


FORMATS: dict[str, Format] = {
    f.id: f
    for f in (
        Format("pdf", "PDF", "document", "application/pdf", ("pdf",)),
        Format(
            "docx",
            "Word (DOCX)",
            "document",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ("docx",),
        ),
        Format("md", "Markdown", "document", "text/markdown; charset=utf-8", ("md", "markdown", "mdown", "mkd"), True),
        Format("csv", "CSV", "data", "text/csv; charset=utf-8", ("csv",), True),
        Format("json", "JSON", "data", "application/json", ("json",), True),
        Format("png", "PNG", "image", "image/png", ("png",)),
        Format("jpg", "JPEG", "image", "image/jpeg", ("jpg", "jpeg", "jpe")),
        Format("webp", "WebP", "image", "image/webp", ("webp",)),
        Format("gif", "GIF", "image", "image/gif", ("gif",)),
        Format("bmp", "BMP", "image", "image/bmp", ("bmp",)),
        Format("tiff", "TIFF", "image", "image/tiff", ("tiff", "tif")),
    )
}

_BY_EXT: dict[str, Format] = {ext: f for f in FORMATS.values() for ext in f.extensions}


def supported_ids() -> list[str]:
    return sorted(FORMATS)


def resolve_format(name: str) -> Format:
    """Resolve a user-supplied format name ("jpeg", ".PNG", "markdown") to a ``Format``."""
    key = (name or "").strip().lower().lstrip(".")
    fmt = FORMATS.get(key) or _BY_EXT.get(key)
    if fmt is None:
        raise UnsupportedFormatError(
            f"Unsupported format {name!r}. Supported: {', '.join(supported_ids())}.",
            details={"format": name, "supported": supported_ids()},
        )
    return fmt


# ---------------------------------------------------------------------------
# Content sniffing
# ---------------------------------------------------------------------------
_BMP_DIB_SIZES = {12, 40, 52, 56, 64, 108, 124}


def _sniff_binary(head: bytes) -> str | None:
    if head.startswith(b"%PDF-"):
        return "pdf"
    if b"%PDF-" in head[:1024] and not _looks_like_text(head):
        return "pdf"  # PDF readers tolerate leading junk, but a text file that merely mentions the marker is not a PDF
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[:2] == b"BM" and len(head) >= 18 and int.from_bytes(head[14:18], "little") in _BMP_DIB_SIZES:
        return "bmp"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "cfb"
    return None


def _looks_like_text(head: bytes) -> bool:
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):  # UTF-16 BOM
        return True
    if b"\x00" in head:
        return False
    control = sum(1 for b in head if b < 0x20 and b not in (9, 10, 12, 13))
    return control <= max(2, len(head) // 50)


def _validate_docx(path: Path, settings: Settings) -> None:
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > 20_000:
                raise CorruptInputError("The archive contains too many entries to be a normal DOCX file.")
            total = sum(i.file_size for i in infos)
            if total > settings.max_zip_uncompressed_bytes:
                raise FileTooLargeError(
                    f"The document expands to {total // (1024 * 1024)} MB uncompressed, "
                    f"above the {settings.max_zip_uncompressed_mb} MB limit.",
                    details={"limit_mb": settings.max_zip_uncompressed_mb},
                )
            names = {i.filename for i in infos}
    except zipfile.BadZipFile:
        raise CorruptInputError("The file is not a valid DOCX (corrupt ZIP container).") from None
    if "[Content_Types].xml" not in names or "word/document.xml" not in names:
        raise FormatMismatchError(
            "This ZIP archive is not a Word (.docx) document.",
            details={"detected": "zip"},
        )


def detect_format(
    path: Path,
    filename: str,
    settings: Settings,
    declared: str | None = None,
) -> tuple[Format, list[str]]:
    """Work out what a file really is. Returns ``(format, warnings)``."""
    size = path.stat().st_size
    if size == 0:
        raise EmptyFileError("The uploaded file is empty.")
    if size > settings.max_upload_bytes:
        raise FileTooLargeError(
            f"File is {size / 1048576:.1f} MB; the limit is {settings.max_upload_mb} MB.",
            details={"limit_mb": settings.max_upload_mb},
        )
    with path.open("rb") as fh:
        head = fh.read(8192)

    ext = Path(filename).suffix.lstrip(".").lower()
    ext_fmt = _BY_EXT.get(ext)
    declared_fmt = resolve_format(declared) if declared else None
    warnings: list[str] = []

    sniffed = _sniff_binary(head)
    if sniffed == "cfb":
        raise UnsupportedFormatError(
            "This looks like a legacy Office file (.doc) or a password-protected Office document, "
            "which are not supported. Save it as an unprotected .docx and try again.",
            details={"detected": "cfb"},
        )
    if sniffed == "zip":
        _validate_docx(path, settings)
        sniffed = "docx"

    if sniffed:
        fmt = FORMATS[sniffed]
        if declared_fmt and declared_fmt.id != fmt.id:
            raise FormatMismatchError(
                f"The file was declared as {declared_fmt.id} but its content is {fmt.id}.",
                details={"declared": declared_fmt.id, "detected": fmt.id},
            )
        if ext_fmt and ext_fmt.id != fmt.id:
            warnings.append(
                f"File extension '.{ext}' does not match the detected content; treating the file as {fmt.id}."
            )
        return fmt, warnings

    candidate = declared_fmt or ext_fmt
    if candidate is None:
        raise UnsupportedFormatError(
            f"Cannot determine the file type from {filename!r}. Use a known extension "
            f"({', '.join(sorted(_BY_EXT))}) or pass the source format explicitly.",
            details={"supported": supported_ids()},
        )
    if candidate.text:
        if not _looks_like_text(head):
            raise FormatMismatchError(
                f"The file is named like {candidate.id} but its content is binary, not text.",
                details={"declared": candidate.id},
            )
        return candidate, warnings
    raise FormatMismatchError(
        f"The content does not look like a valid {candidate.label} file "
        f"(unrecognised or corrupt file signature).",
        details={"declared": candidate.id},
    )


# ---------------------------------------------------------------------------
# Filenames
# ---------------------------------------------------------------------------
_UNSAFE = re.compile(r"[^\w.\-() \[\]]+", re.UNICODE)


def sanitize_filename(name: str, default: str = "file") -> str:
    """Reduce a client-supplied filename to a safe basename (keeps unicode letters)."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = "".join(ch for ch in base if ch.isprintable())
    base = _UNSAFE.sub("_", base).strip(" .")
    return base[:150] or default


def safe_stem(name: str) -> str:
    stem = Path(sanitize_filename(name)).stem
    return stem[:100] or "file"
