"""Options, format detection, and path planning."""

from __future__ import annotations

import zipfile

import pytest

from fileconv import Settings, default_registry, prepare_job
from fileconv.errors import (
    CorruptInputError,
    DependencyMissingError,
    EmptyFileError,
    FileTooLargeError,
    FormatMismatchError,
    InvalidOptionError,
    NoConversionPathError,
    UnsupportedFormatError,
)
from fileconv.formats import detect_format, resolve_format, sanitize_filename, safe_stem
from fileconv.options import Option, resolve_options
from fileconv.pipeline import Registry


# --------------------------------------------------------------------------- options
class TestOptions:
    @pytest.mark.parametrize("raw,expected", [(True, True), ("true", True), ("YES", True), ("0", False), ("off", False)])
    def test_bool(self, raw, expected):
        assert Option("x", "bool", False).coerce(raw) is expected

    @pytest.mark.parametrize("raw", ["maybe", 2, None])
    def test_bool_rejects(self, raw):
        with pytest.raises(InvalidOptionError):
            Option("x", "bool", False).coerce(raw)

    def test_int_from_string_and_range(self):
        opt = Option("q", "int", 90, min=1, max=100)
        assert opt.coerce("80") == 80
        assert opt.coerce(80.0) == 80
        for bad in ("0", "101", "abc", 1.5, True, "nan"):
            with pytest.raises(InvalidOptionError):
                opt.coerce(bad)

    def test_float_rejects_non_finite(self):
        with pytest.raises(InvalidOptionError):
            Option("m", "float", 1.0).coerce("inf")

    def test_choice_is_case_insensitive(self):
        assert Option("c", "choice", "a", choices=("a", "b")).coerce(" B ") == "b"
        with pytest.raises(InvalidOptionError, match="one of: a, b"):
            Option("c", "choice", "a", choices=("a", "b")).coerce("z")

    def test_secret_value_is_never_echoed(self):
        with pytest.raises(InvalidOptionError) as exc:
            Option("password", "int", 0, secret=True).coerce("hunter2")
        assert "hunter2" not in exc.value.message

    def test_unknown_option_lists_alternatives(self):
        with pytest.raises(InvalidOptionError) as exc:
            resolve_options([[Option("quality", "int", 90)]], {"qualty": 5})
        assert "qualty" in exc.value.message and "quality" in exc.value.message

    def test_defaults_filled_per_step(self):
        out = resolve_options([[Option("a", "int", 1)], [Option("b", "str", "x")]], {"b": "y"})
        assert out == [{"a": 1}, {"b": "y"}]


# --------------------------------------------------------------------------- formats
class TestFormats:
    @pytest.mark.parametrize("name,fid", [("jpeg", "jpg"), (".PNG", "png"), ("markdown", "md"), ("TIF", "tiff")])
    def test_aliases(self, name, fid):
        assert resolve_format(name).id == fid

    def test_unknown_format(self):
        with pytest.raises(UnsupportedFormatError) as exc:
            resolve_format("exe")
        assert exc.value.http_status == 415 and "pdf" in exc.value.details["supported"]

    def test_sanitize_filename(self):
        assert sanitize_filename("../../etc/passwd") == "passwd"
        assert sanitize_filename("C:\\Users\\me\\report final.pdf") == "report final.pdf"
        assert sanitize_filename("..hidden") == "hidden"
        assert sanitize_filename("") == "file"
        assert sanitize_filename("na\x00me\n.txt") == "name.txt"
        assert safe_stem("Résumé 2026.docx") == "Résumé 2026"
        assert len(sanitize_filename("a" * 500 + ".pdf")) <= 150


class TestDetection:
    def test_text_formats_by_extension(self, tmp_path, settings):
        p = tmp_path / "x.csv"
        p.write_text("a,b\n1,2\n")
        fmt, warnings = detect_format(p, "x.csv", settings)
        assert fmt.id == "csv" and warnings == []

    def test_content_beats_extension_with_warning(self, make_image, settings):
        png = make_image("really.png")
        fmt, warnings = detect_format(png, "disguised.pdf", settings)
        assert fmt.id == "png" and "does not match" in warnings[0]

    def test_binary_named_as_text_is_rejected(self, tmp_path, settings):
        p = tmp_path / "data.csv"
        p.write_bytes(bytes(range(256)) * 20)
        with pytest.raises(FormatMismatchError):
            detect_format(p, "data.csv", settings)

    def test_binary_format_without_signature(self, tmp_path, settings):
        p = tmp_path / "x.pdf"
        p.write_text("just some words, not a pdf")
        with pytest.raises(FormatMismatchError):
            detect_format(p, "x.pdf", settings)

    def test_unknown_extension_needs_declared_source(self, tmp_path, settings):
        p = tmp_path / "notes.txt"
        p.write_text("a,b\n1,2\n")
        with pytest.raises(UnsupportedFormatError):
            detect_format(p, "notes.txt", settings)
        assert detect_format(p, "notes.txt", settings, declared="csv")[0].id == "csv"

    def test_declared_source_must_match_content(self, make_image, settings):
        with pytest.raises(FormatMismatchError):
            detect_format(make_image(), "pic.png", settings, declared="jpg")

    def test_empty_and_oversized(self, tmp_path, settings):
        empty = tmp_path / "e.csv"
        empty.write_bytes(b"")
        with pytest.raises(EmptyFileError):
            detect_format(empty, "e.csv", settings)
        big = tmp_path / "b.csv"
        big.write_bytes(b"a,b\n" * 2_000_000)  # 8 MB > 5 MB limit
        with pytest.raises(FileTooLargeError):
            detect_format(big, "b.csv", settings)

    def test_zip_that_is_not_docx(self, tmp_path, settings):
        p = tmp_path / "x.docx"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("hello.txt", "hi")
        with pytest.raises(FormatMismatchError, match="not a Word"):
            detect_format(p, "x.docx", settings)

    def test_zip_bomb_is_rejected(self, tmp_path):
        p = tmp_path / "bomb.docx"
        with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", "<x/>")
            z.writestr("word/document.xml", "<x/>")
            z.writestr("word/media/huge.bin", b"\0" * (3 * 1024 * 1024))
        tiny_limit = Settings(max_zip_uncompressed_mb=1)
        with pytest.raises(FileTooLargeError, match="uncompressed"):
            detect_format(p, "bomb.docx", tiny_limit)

    def test_corrupt_zip(self, tmp_path, settings):
        p = tmp_path / "x.docx"
        p.write_bytes(b"PK\x03\x04" + b"garbage" * 50)
        with pytest.raises(CorruptInputError):
            detect_format(p, "x.docx", settings)

    def test_legacy_office_file_gets_a_helpful_error(self, tmp_path, settings):
        p = tmp_path / "old.doc"
        p.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 200)
        with pytest.raises(UnsupportedFormatError, match="legacy"):
            detect_format(p, "old.doc", settings)


# --------------------------------------------------------------------------- planning
class TestPlanning:
    def test_direct_and_multi_step(self):
        reg, st = default_registry(), Settings()
        assert reg.plan("csv", "json", st).direct
        plan = reg.plan("md", "docx", st)
        assert [c.target for c in plan.steps] == ["pdf", "docx"]
        assert plan.via == ["pdf"]

    def test_cheapest_path_wins(self):
        plan = default_registry().plan("docx", "md", Settings())
        assert [s.source + "→" + s.target for s in plan.steps] == ["docx→pdf", "pdf→md"]

    @pytest.mark.parametrize("src,dst", [("csv", "png"), ("png", "csv"), ("json", "pdf"), ("pdf", "pdf"), ("csv", "csv")])
    def test_impossible_pairs(self, src, dst):
        with pytest.raises(NoConversionPathError):
            default_registry().plan(src, dst, Settings())

    def test_same_format_images_are_allowed(self):
        assert default_registry().plan("png", "png", Settings()).direct

    def test_no_path_error_lists_alternatives(self):
        with pytest.raises(NoConversionPathError) as exc:
            default_registry().plan("csv", "png", Settings())
        assert exc.value.details["supported_targets"] == ["json"]

    def test_missing_dependency_is_distinguished_from_impossible(self, monkeypatch):
        import fileconv.converters.docx_pdf as dp

        monkeypatch.setattr(dp, "_find_soffice", lambda configured: None)
        with pytest.raises(DependencyMissingError, match="LibreOffice") as exc:
            default_registry().plan("docx", "pdf", Settings())
        assert exc.value.http_status == 501
        with pytest.raises(DependencyMissingError):  # also for chained paths through the missing step
            default_registry().plan("docx", "md", Settings())

    def test_registry_rejects_duplicates_and_unknown_formats(self):
        from fileconv.converters.csv_json import CsvToJson

        reg = Registry()
        reg.register(CsvToJson())
        with pytest.raises(ValueError, match="Duplicate"):
            reg.register(CsvToJson())

        class Bad(CsvToJson):
            source = "nope"

        with pytest.raises(ValueError, match="unknown format"):
            Reg2 = Registry()
            Reg2.register(Bad())

    def test_prepare_job_validates_everything_up_front(self, csv_file, settings):
        job = prepare_job(csv_file, csv_file.name, "json", settings=settings, options={"indent": "4"})
        assert job.step_options == [{"delimiter": "auto", "encoding": "auto", "header": True, "infer_types": True, "indent": 4}]
        with pytest.raises(InvalidOptionError):
            prepare_job(csv_file, csv_file.name, "json", settings=settings, options={"indent": 99})
        with pytest.raises(NoConversionPathError):
            prepare_job(csv_file, csv_file.name, "png", settings=settings)

    def test_conversion_table_is_consistent_with_registry(self, settings):
        from fileconv.core import conversion_table

        rows = conversion_table(default_registry(), settings)
        pairs = {(r["source"], r["target"]) for r in rows}
        assert ("docx", "md") in pairs and ("csv", "json") in pairs and ("png", "webp") in pairs
        assert all(r["steps"] for r in rows)
        assert next(r for r in rows if (r["source"], r["target"]) == ("docx", "md"))["direct"] is False


class TestRegressions:
    def test_text_file_mentioning_pdf_marker_is_not_a_pdf(self, tmp_path, settings):
        p = tmp_path / "notes.md"
        p.write_text("# About PDFs\n\nEvery file begins with %PDF-1.7 on its first line.\n")
        assert detect_format(p, "notes.md", settings)[0].id == "md"

    def test_pdf_with_leading_junk_is_still_detected(self, tmp_path, settings):
        p = tmp_path / "junk.pdf"
        p.write_bytes(b"\x00\x01junk\xff" * 4 + b"%PDF-1.4\n" + bytes(range(256)))
        assert detect_format(p, "junk.pdf", settings)[0].id == "pdf"

    def test_unexpected_converter_exception_becomes_conversion_failed(self, csv_file, settings):
        from fileconv import convert_file
        from fileconv.errors import ConversionFailedError
        from fileconv.pipeline import Converter

        class Boom(Converter):
            source, target, name = "csv", "json", "boom"

            def convert(self, src, dst, ctx):
                raise RuntimeError("kaboom")

        reg = Registry()
        reg.register(Boom())
        with pytest.raises(ConversionFailedError, match="RuntimeError"):
            convert_file(csv_file, "json", registry=reg, settings=settings)
