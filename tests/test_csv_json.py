from __future__ import annotations

import json
from pathlib import Path

import pytest

from fileconv.errors import CorruptInputError, InvalidOptionError


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


class TestCsvToJson:
    def test_types_quotes_and_leading_zeros(self, csv_file, run_converter):
        data = read_json(run_converter(csv_file, "json"))
        assert data == [
            {"id": 1, "name": "Ann", "score": 3.5, "active": True},
            {"id": 2, "name": "Bob, Jr.", "score": None, "active": False},
            {"id": "007", "name": "Zoë", "score": 10, "active": True},
        ]

    def test_infer_types_off_keeps_strings(self, csv_file, run_converter):
        data = read_json(run_converter(csv_file, "json", options={"infer_types": "false"}))
        assert data[0] == {"id": "1", "name": "Ann", "score": "3.5", "active": "true"}
        assert data[1]["score"] == ""

    def test_large_integers_stay_strings(self, tmp_path, run_converter):
        p = tmp_path / "ids.csv"
        p.write_text("id\n12345678901234567890\n42\n")
        assert [r["id"] for r in read_json(run_converter(p, "json"))] == ["12345678901234567890", 42]

    @pytest.mark.parametrize("delim,name", [(";", "semi"), ("\t", "tab"), ("|", "pipe")])
    def test_delimiter_autodetect(self, tmp_path, run_converter, delim, name):
        p = tmp_path / f"{name}.csv"
        p.write_text(delim.join(["a", "b", "c"]) + "\n" + delim.join(["1", "2", "3"]) + "\n")
        assert read_json(run_converter(p, "json")) == [{"a": 1, "b": 2, "c": 3}]

    def test_explicit_delimiter_tab_keyword(self, tmp_path, run_converter):
        p = tmp_path / "t.csv"
        p.write_text("a,b\tc\n1,2\t3\n")
        assert read_json(run_converter(p, "json", options={"delimiter": "tab"})) == [{"a,b": "1,2", "c": 3}]  # "1,2" is text, not a number

    def test_bad_delimiter_option(self, csv_file, run_converter):
        with pytest.raises(InvalidOptionError):
            run_converter(csv_file, "json", options={"delimiter": "ab"})

    def test_embedded_newlines_and_unicode(self, tmp_path, run_converter):
        p = tmp_path / "q.csv"
        p.write_text('note,emoji\n"line1\nline2","🙂 ok"\n', encoding="utf-8")
        assert read_json(run_converter(p, "json")) == [{"note": "line1\nline2", "emoji": "🙂 ok"}]

    def test_bom_is_stripped(self, tmp_path, run_converter):
        p = tmp_path / "bom.csv"
        p.write_bytes(b"\xef\xbb\xbfname,age\nAnn,3\n")
        assert list(read_json(run_converter(p, "json"))[0]) == ["name", "age"]

    def test_utf16_with_bom(self, tmp_path, run_converter):
        p = tmp_path / "u16.csv"
        p.write_bytes("name,city\nZoë,Köln\n".encode("utf-16"))
        assert read_json(run_converter(p, "json")) == [{"name": "Zoë", "city": "Köln"}]

    def test_cp1252_fallback_warns(self, tmp_path, run_converter):
        p = tmp_path / "legacy.csv"
        p.write_bytes("name\nCafé\n".encode("cp1252"))
        assert read_json(run_converter(p, "json")) == [{"name": "Café"}]
        assert any("Windows-1252" in w for w in run_converter.warnings)

    def test_strict_encoding_rejects_bad_bytes(self, tmp_path, run_converter):
        p = tmp_path / "legacy.csv"
        p.write_bytes("name\nCafé\n".encode("cp1252"))
        with pytest.raises(CorruptInputError, match="not valid utf-8"):
            run_converter(p, "json", options={"encoding": "utf-8"})

    def test_duplicate_and_empty_headers_renamed(self, tmp_path, run_converter):
        p = tmp_path / "d.csv"
        p.write_text("a,a,,b\n1,2,3,4\n")
        assert read_json(run_converter(p, "json")) == [{"a": 1, "a_2": 2, "column_3": 3, "b": 4}]
        assert run_converter.warnings

    def test_short_rows_padded_long_rows_rejected(self, tmp_path, run_converter):
        p = tmp_path / "r.csv"
        p.write_text("a,b,c\n1,2\n")
        assert read_json(run_converter(p, "json")) == [{"a": 1, "b": 2, "c": None}]
        p.write_text("a,b\n1,2,3\n")
        with pytest.raises(CorruptInputError, match="Line 2 has 3 fields"):
            run_converter(p, "json")

    def test_blank_lines_skipped_and_header_only(self, tmp_path, run_converter):
        p = tmp_path / "b.csv"
        p.write_text("a,b\n\n1,2\n\n")
        assert len(read_json(run_converter(p, "json"))) == 1
        p.write_text("a,b\n")
        assert read_json(run_converter(p, "json")) == []
        assert any("no data rows" in w for w in run_converter.warnings)

    def test_header_false_gives_arrays(self, csv_file, run_converter):
        data = read_json(run_converter(csv_file, "json", options={"header": "false"}))
        assert data[0] == ["id", "name", "score", "active"]

    def test_compact_output(self, csv_file, run_converter):
        text = run_converter(csv_file, "json", options={"indent": 0}).read_text()
        assert text.startswith('[{"id":1,') and text.count("\n") == 1

    def test_empty_csv(self, tmp_path, run_converter):
        p = tmp_path / "e.csv"
        p.write_text("\n\n")
        with pytest.raises(CorruptInputError, match="no rows"):
            run_converter(p, "json")


class TestJsonToCsv:
    def test_flatten_union_columns_and_nested_list(self, json_file, run_converter):
        assert run_converter(json_file, "csv").read_text() == 'a,b.c,b.d,e\n1,x,"[1, 2]",\n2,,,\n'

    def test_no_flatten_keeps_objects_as_json_text(self, json_file, run_converter):
        header = run_converter(json_file, "csv", options={"flatten": "false"}).read_text().splitlines()[0]
        assert header == "a,b,e"

    def test_custom_separator_delimiter_bom(self, json_file, run_converter):
        out = run_converter(json_file, "csv", options={"separator": "/", "delimiter": ";", "bom": "true"})
        assert out.read_bytes().startswith(b"\xef\xbb\xbf")
        assert out.read_text(encoding="utf-8-sig").splitlines()[0] == "a;b/c;b/d;e"

    def test_scalar_array_and_matrix_shapes(self, tmp_path, run_converter):
        p = tmp_path / "s.json"
        p.write_text("[1, 2, 3]")
        assert run_converter(p, "csv").read_text() == "value\n1\n2\n3\n"
        p.write_text('[["a","b"],[1]]')
        assert run_converter(p, "csv").read_text() == "a,b\n1,\n"

    def test_top_level_object_is_one_row_with_warning(self, tmp_path, run_converter):
        p = tmp_path / "o.json"
        p.write_text('{"x": 1, "y": true}')
        assert run_converter(p, "csv").read_text() == "x,y\n1,true\n"
        assert any("single CSV row" in w for w in run_converter.warnings)

    def test_formula_escaping(self, tmp_path, run_converter):
        p = tmp_path / "f.json"
        p.write_text('[{"v": "=SUM(A1:A9)", "n": -5, "t": "+cmd"}]')
        assert run_converter(p, "csv").read_text().splitlines()[1] == "=SUM(A1:A9),-5,+cmd"
        escaped = run_converter(p, "csv", options={"escape_formulas": "true"}).read_text().splitlines()[1]
        assert escaped == "'=SUM(A1:A9),-5,'+cmd"  # numbers untouched, only text cells prefixed

    @pytest.mark.parametrize(
        "content,match",
        [
            pytest.param("{not json", "line 1", id="syntax-error"),
            pytest.param("[]", "empty", id="empty-array"),
            pytest.param('"just a string"', "array or an object", id="top-level-scalar"),
            pytest.param('[{"a":1}, 5]', "mixes", id="mixed-array"),
            pytest.param("[NaN]", "NaN", id="nan-constant"),
            pytest.param("[" * 50_000 + "]" * 50_000, "nested too deeply", id="deep-nesting"),
        ],
    )
    def test_invalid_inputs(self, tmp_path, run_converter, content, match):
        p = tmp_path / "bad.json"
        p.write_text(content)
        with pytest.raises(CorruptInputError, match=match):
            run_converter(p, "csv")

    def test_round_trip(self, csv_file, run_converter, tmp_path):
        json_path = run_converter(csv_file, "json")
        back = tmp_path / "back.json"
        back.write_text(json_path.read_text())
        rows = run_converter(back, "csv").read_text().splitlines()
        assert rows[0] == "id,name,score,active" and rows[1].startswith("1,Ann,3.5,true")


def test_explicit_utf8_does_not_leak_bom_into_header(tmp_path, run_converter):
    p = tmp_path / "bom.csv"
    p.write_bytes(b"\xef\xbb\xbfname,age\nAnn,3\n")
    assert list(read_json(run_converter(p, "json", options={"encoding": "utf-8"}))[0]) == ["name", "age"]


def test_flatten_collisions_are_reported(tmp_path, run_converter):
    p = tmp_path / "c.json"
    p.write_text('[{"a.b": 1, "a": {"b": 2}}]')
    assert run_converter(p, "csv").read_text() == "a.b\n2\n"
    assert any("duplicate column names" in w for w in run_converter.warnings)
