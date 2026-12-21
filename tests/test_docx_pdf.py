from __future__ import annotations

import docx
import pymupdf
import pytest

from conftest import needs_soffice
from fileconv.errors import ConversionFailedError, ConversionTimeoutError, CorruptInputError

pymupdf.no_recommend_layout()


@needs_soffice
class TestDocxToPdf:
    def test_converts_text_lists_and_tables(self, docx_file, run_converter):
        out = run_converter(docx_file, "pdf")
        with pymupdf.open(out) as doc:
            text = doc[0].get_text()
        for needle in ("Meeting Notes", "Ship the API", "Owner", "Docs"):
            assert needle in text

    def test_unicode_content(self, tmp_path, run_converter):
        d = docx.Document()
        d.add_paragraph("Café naïve Zoë — Ελληνικά — 日本語")
        p = tmp_path / "u.docx"
        d.save(p)
        with pymupdf.open(run_converter(p, "pdf")) as doc:
            text = doc[0].get_text()
        assert "Café" in text and "Ελληνικά" in text

    def test_garbage_inside_a_valid_zip_fails_cleanly(self, tmp_path, run_converter):
        import zipfile

        p = tmp_path / "bad.docx"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml", "<<<not xml")
        with pytest.raises(ConversionFailedError, match="could not convert"):
            run_converter(p, "pdf")

    def test_timeout_kills_libreoffice(self, docx_file, settings):
        from fileconv import convert_file

        with pytest.raises(ConversionTimeoutError):
            convert_file(docx_file, "pdf", settings=settings, timeout=0.05)

    def test_concurrent_conversions_do_not_share_profile_state(self, docx_file, settings, tmp_path):
        from concurrent.futures import ThreadPoolExecutor

        from fileconv import convert_file

        def run(i):
            return convert_file(docx_file, "pdf", output=tmp_path / f"c{i}.pdf", settings=settings).path

        with ThreadPoolExecutor(3) as pool:
            outs = list(pool.map(run, range(3)))
        assert all(o.read_bytes().startswith(b"%PDF") for o in outs)


class TestPdfToDocx:
    def test_text_and_structure_survive(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 80, "Annual Summary", 20, "hebo"), (72, 120, "Revenue grew steadily across all regions.", 11, "helv")]])
        d = docx.Document(str(run_converter(pdf, "docx")))
        text = "\n".join(p.text for p in d.paragraphs)
        assert "Annual Summary" in text and "Revenue grew steadily" in text

    def test_scanned_pdf_converts_without_crashing(self, scanned_pdf, run_converter):
        assert docx.Document(str(run_converter(scanned_pdf, "docx")))

    def test_encrypted_pdf_needs_password(self, encrypted_pdf, run_converter):
        from fileconv.errors import PasswordRequiredError

        with pytest.raises(PasswordRequiredError):
            run_converter(encrypted_pdf, "docx")
        d = docx.Document(str(run_converter(encrypted_pdf, "docx", options={"password": "pw123"})))
        assert "secret text here" in "\n".join(p.text for p in d.paragraphs)

    def test_damaged_pdf(self, tmp_path, run_converter):
        p = tmp_path / "broken.pdf"
        p.write_bytes(b"%PDF-1.4\nnonsense")
        with pytest.raises(CorruptInputError):
            run_converter(p, "docx")

    def test_page_selection(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 100, f"Unique words for page {n} only.", 11, "helv")] for n in (1, 2)])
        d = docx.Document(str(run_converter(pdf, "docx", options={"pages": "2"})))
        text = "\n".join(p.text for p in d.paragraphs)
        assert "page 2" in text and "page 1" not in text


@needs_soffice
class TestMultiStep:
    def test_docx_to_markdown_via_pdf(self, docx_file, run_converter):
        md = run_converter(docx_file, "md").read_text()
        assert "# Meeting Notes" in md and "## Actions" in md
        assert "- Ship the API\n- Write the docs" in md
        assert "| Owner | Task |" in md
        assert any("several steps" in w for w in run_converter.warnings)

    def test_markdown_to_docx_via_pdf(self, md_file, run_converter):
        d = docx.Document(str(run_converter(md_file, "docx")))
        assert "Quarterly Report" in "\n".join(p.text for p in d.paragraphs)

    def test_progress_reports_each_step(self, docx_file, tmp_path, settings):
        from fileconv import convert_file

        seen = []
        convert_file(docx_file, "md", output=tmp_path / "o.md", settings=settings, progress=lambda i, n, label: seen.append((i, n)))
        assert seen == [(1, 2), (2, 2)]
