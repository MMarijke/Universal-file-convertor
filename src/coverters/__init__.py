"""Built-in converters and the default registry."""

from __future__ import annotations

from ..pipeline import Registry
from .csv_json import CsvToJson, JsonToCsv
from .docx_pdf import DocxToPdf, PdfToDocx
from .images import image_converters
from .pdf_md import MarkdownToPdf, PdfToMarkdown


def build_default_registry() -> Registry:
    registry = Registry()
    registry.register_all(
        [
            CsvToJson(),
            JsonToCsv(),
            MarkdownToPdf(),
            PdfToMarkdown(),
            DocxToPdf(),
            PdfToDocx(),
            *image_converters(),
        ]
    )
    return registry


__all__ = ["build_default_registry"]
