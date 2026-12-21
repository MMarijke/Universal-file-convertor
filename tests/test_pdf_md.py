from __future__ import annotations

import pymupdf
import pytest

from fileconv.errors import (
    CorruptInputError,
    InvalidOptionError,
    NoExtractableTextError,
    PasswordRequiredError,
    ValidationError,
)

pymupdf.no_recommend_layout()


def pdf_text(path) -> str:
    with pymupdf.open(path) as doc:
        return "\n".join(page.get_text() for page in doc)


class TestMarkdownToPdf:
    def test_produces_a_real_pdf_with_text_and_links(self, md_file, run_converter):
        out = run_converter(md_file, "pdf")
        assert out.read_bytes().startswith(b"%PDF-")
        text = pdf_text(out)
        for needle in ("Quarterly Report", "First bullet", "Revenue", "def hello", "café"):
            assert needle in text
        with pymupdf.open(out) as doc:
            assert any(l.get("uri") == "https://example.com/docs" for l in doc[0].get_links())

    @pytest.mark.parametrize("size,expected", [("a4", (595, 842)), ("letter", (612, 792)), ("a5", (420, 595))])
    def test_page_size(self, md_file, run_converter, size, expected):
        with pymupdf.open(run_converter(md_file, "pdf", options={"page_size": size})) as doc:
            assert (round(doc[0].rect.width), round(doc[0].rect.height)) == expected

    def test_long_documents_paginate(self, tmp_path, run_converter):
        p = tmp_path / "long.md"
        p.write_text("\n\n".join(f"Paragraph {i} " + "lorem ipsum " * 40 for i in range(120)))
        with pymupdf.open(run_converter(p, "pdf")) as doc:
            assert doc.page_count > 3

    def test_raw_html_is_not_interpreted(self, tmp_path, run_converter):
        p = tmp_path / "x.md"
        p.write_text('<script>alert(1)</script> and <img src="file:///etc/passwd">\n\nvisible')
        text = pdf_text(run_converter(p, "pdf"))
        assert "visible" in text and "<script>" in text  # escaped, shown literally, never executed or fetched

    def test_images_are_replaced_by_alt_text_and_nothing_is_fetched(self, tmp_path, run_converter):
        p = tmp_path / "img.md"
        p.write_text("![company logo](http://169.254.169.254/latest/meta-data) text")
        assert "[image: company logo]" in pdf_text(run_converter(p, "pdf"))

    def test_empty_markdown(self, tmp_path, run_converter):
        p = tmp_path / "e.md"
        p.write_text("   \n\n")
        with pytest.raises(CorruptInputError, match="empty"):
            run_converter(p, "pdf")

    def test_page_cap(self, tmp_path, settings):
        from dataclasses import replace

        from fileconv import convert_file
        from fileconv.errors import ConversionFailedError

        p = tmp_path / "long.md"
        p.write_text("\n\n".join("word " * 300 for _ in range(60)))
        with pytest.raises(ConversionFailedError, match="exceed 2 pages"):
            convert_file(p, "pdf", settings=replace(settings, max_pdf_pages=2))

    def test_option_ranges(self, md_file, run_converter):
        for bad in ({"margin_mm": 1}, {"font_size": 100}, {"page_size": "b5"}):
            with pytest.raises(InvalidOptionError):
                run_converter(md_file, "pdf", options=bad)


class TestPdfToMarkdown:
    def test_round_trip_preserves_structure(self, md_file, run_converter, tmp_path):
        pdf = run_converter(md_file, "pdf")
        back = tmp_path / "rt.pdf"
        back.write_bytes(pdf.read_bytes())
        md = run_converter(back, "md").read_text()
        assert "# Quarterly Report" in md
        assert "## Highlights" in md and "### Numbers" in md
        assert "**bold text**" in md and "*italic text*" in md
        assert "[link](https://example.com/docs)" in md
        assert "- First bullet\n- Second bullet with `inline code`\n- Third bullet" in md
        assert "1. Step one\n2. Step two" in md
        assert "| Region | Revenue |" in md and "| North | 1,200 |" in md
        assert '```\ndef hello():\n    return "world"\n```' in md  # code indentation survives
        assert "café, naïve, Zoë" in md

    def test_bullet_and_numbered_lists_are_separate_lists(self, md_file, run_converter, tmp_path):
        pdf = run_converter(md_file, "pdf")
        md = run_converter(pdf.rename(tmp_path / "x.pdf"), "md").read_text()
        assert "- Third bullet\n\n1. Step one" in md

    def test_heading_levels_from_font_size(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 80, "Big Title", 24, "helv"), (72, 120, "Section", 16, "helv"),
                         (72, 150, "Body text goes here and here.", 11, "helv"),
                         (72, 170, "More body text on a second line.", 11, "helv")]])
        md = run_converter(pdf, "md").read_text()
        assert md.startswith("# Big Title\n\n## Section\n\nBody text")

    def test_running_headers_footers_and_page_numbers_are_removed(self, make_pdf, run_converter):
        pages = [
            [(72, 30, "ACME Confidential", 9, "helv"), (72, 100, f"Content of page {n}.", 11, "helv"),
             (72, 130, "Another sentence lives here.", 11, "helv"), (280, 815, f"Page {n}", 9, "helv")]
            for n in (1, 2, 3)
        ]
        md = run_converter(make_pdf(pages), "md").read_text()
        assert "ACME" not in md and "Page 1" not in md and "Page 3" not in md
        assert all(f"Content of page {n}" in md for n in (1, 2, 3))

    def test_headers_kept_when_disabled(self, make_pdf, run_converter):
        pages = [[(72, 30, "ACME Confidential", 9, "helv"), (72, 100, "Body line one is here.", 11, "helv")] for _ in range(3)]
        md = run_converter(make_pdf(pages), "md", options={"strip_headers_footers": "false"}).read_text()
        assert md.count("ACME Confidential") == 3

    def test_end_of_line_hyphenation_is_repaired(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 100, "The inter-", 11, "helv"), (72, 114, "national agreement was signed.", 11, "helv")]])
        assert "The international agreement was signed." in run_converter(pdf, "md").read_text()

    def test_hyphenated_compounds_with_capitals_are_not_merged(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 100, "Visit Saint-", 11, "helv"), (72, 114, "Tropez this summer.", 11, "helv")]])
        assert "Saint- Tropez" in run_converter(pdf, "md").read_text()

    def test_paragraph_split_across_pages_is_rejoined(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 760, "This sentence is not finished and keeps", 11, "helv")],
                        [(72, 80, "going onto the next page.", 11, "helv")]])
        assert "keeps going onto the next page." in run_converter(pdf, "md").read_text()

    def test_two_column_reading_order(self, make_pdf, run_converter):
        items = []
        for i in range(3):
            items.append((60, 100 + i * 80, f"Left column paragraph {i + 1} starts", 11, "helv"))
            items.append((60, 114 + i * 80, "and continues down here.", 11, "helv"))
            items.append((330, 100 + i * 80, f"Right column paragraph {i + 1} starts", 11, "helv"))
            items.append((330, 114 + i * 80, "and continues down here.", 11, "helv"))
        md = run_converter(make_pdf([items]), "md").read_text()
        order = [md.index(f"{side} column paragraph {n}") for side in ("Left", "Right") for n in (1, 2, 3)]
        assert order == sorted(order), "all left-column text must come before right-column text"

    def test_scanned_pdf_is_rejected_clearly(self, scanned_pdf, run_converter):
        with pytest.raises(NoExtractableTextError, match="scanned"):
            run_converter(scanned_pdf, "md")

    def test_encrypted_pdf(self, encrypted_pdf, run_converter):
        with pytest.raises(PasswordRequiredError, match="password-protected"):
            run_converter(encrypted_pdf, "md")
        with pytest.raises(PasswordRequiredError, match="incorrect") as exc:
            run_converter(encrypted_pdf, "md", options={"password": "nope"})
        assert "nope" not in exc.value.message
        assert "secret text here" in run_converter(encrypted_pdf, "md", options={"password": "pw123"}).read_text()

    def test_damaged_pdf(self, tmp_path, run_converter):
        p = tmp_path / "broken.pdf"
        p.write_bytes(b"%PDF-1.7\n1 0 obj << /Nope >> garbage")
        with pytest.raises(CorruptInputError):
            run_converter(p, "md")

    def test_page_selection(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 100, f"Text of page {n} here.", 11, "helv")] for n in (1, 2, 3)])
        md = run_converter(pdf, "md", options={"pages": "2-3"}).read_text()
        assert "page 1" not in md and "page 2" in md and "page 3" in md
        with pytest.raises(InvalidOptionError, match="3 page"):
            run_converter(pdf, "md", options={"pages": "9"})
        with pytest.raises(InvalidOptionError):
            run_converter(pdf, "md", options={"pages": "two"})

    def test_page_break_markers(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 100, f"Complete sentence {n}.", 11, "helv")] for n in (1, 2)])
        md = run_converter(pdf, "md", options={"page_breaks": "true"}).read_text()
        assert "<!-- page 2 -->" in md

    def test_special_characters_are_escaped(self, make_pdf, run_converter):
        pdf = make_pdf([[(72, 100, "Use *stars* and [brackets] and 2 * 3 and snake_case_name.", 11, "helv")]])
        md = run_converter(pdf, "md").read_text()
        assert "\\*stars\\*" in md and "\\[brackets\\]" in md and "snake_case_name" in md

    def test_page_limit(self, make_pdf, settings):
        from dataclasses import replace

        from fileconv import convert_file

        pdf = make_pdf([[(72, 100, "x" * 10, 11, "helv")] for _ in range(4)])
        with pytest.raises(ValidationError, match="limit is 3"):
            convert_file(pdf, "md", settings=replace(settings, max_pdf_pages=3))
