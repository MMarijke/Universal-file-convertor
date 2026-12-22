"""CSV <-> JSON using only the standard library."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from pathlib import Path
from typing import Any

from ..errors import CorruptInputError, InvalidOptionError
from ..options import Option
from ..pipeline import Context, Converter
from ..textio import decode_bytes

csv.field_size_limit(16 * 1024 * 1024)

_INT = re.compile(r"-?(0|[1-9]\d*)")
_FLOAT = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?")
_MAX_SAFE_DIGITS = 15  # longer integers stay strings so JS consumers don't lose precision


def _infer(cell: str) -> Any:
    if cell == "":
        return None
    if _INT.fullmatch(cell):
        return int(cell) if len(cell.lstrip("-")) <= _MAX_SAFE_DIGITS else cell
    if _FLOAT.fullmatch(cell):
        value = float(cell)
        return value if math.isfinite(value) else cell
    low = cell.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return cell


def _resolve_delimiter(raw: str, sample: str) -> str:
    key = raw.strip().lower()
    if key in ("tab", "\\t"):
        return "\t"
    if key == "auto":
        first_line = sample.splitlines()[0] if sample.splitlines() else ""
        try:
            guess = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
            if guess in first_line:
                return guess
        except csv.Error:
            pass
        counts = {d: first_line.count(d) for d in ",;\t|"}
        best = max(counts, key=counts.get)  # type: ignore[arg-type]
        return best if counts[best] else ","
    if len(raw) == 1:
        return raw
    raise InvalidOptionError(
        "Option 'delimiter' must be 'auto', 'tab' or a single character.",
        details={"option": "delimiter"},
    )


class CsvToJson(Converter):
    source, target, name = "csv", "json", "csv-stdlib"
    options = (
        Option("delimiter", "str", "auto", "Field delimiter: one character, 'tab' or 'auto' (sniffed)."),
        Option("encoding", "str", "auto", "Text encoding such as 'utf-8' or 'cp1252'. 'auto' detects BOM/UTF-8 and falls back to Windows-1252."),
        Option("header", "bool", True, "Use the first row as field names. If false the output is an array of arrays."),
        Option("infer_types", "bool", True, "Turn numbers, true/false and empty cells into JSON types (integers over 15 digits and values like '007' stay strings)."),
        Option("indent", "int", 2, "JSON indentation; 0 gives compact output.", min=0, max=8),
    )

    def convert(self, src: Path, dst: Path, ctx: Context) -> None:
        o = ctx.options
        text = decode_bytes(src.read_bytes(), o["encoding"], ctx)
        delimiter = _resolve_delimiter(o["delimiter"], text[:65536])
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        convert_cell = _infer if o["infer_types"] else (lambda c: c)

        rows: list[Any] = []
        names: list[str] = []
        try:
            if o["header"]:
                header = next((r for r in reader if r), None)
                if header is None:
                    raise CorruptInputError("The CSV file contains no rows.")
                names = self._header_names(header, ctx)
            width = len(names)
            for count, row in enumerate(reader, start=1):
                if not row:
                    continue  # skip blank lines
                if count % 5000 == 0:
                    ctx.check()
                if o["header"]:
                    if len(row) > width:
                        raise CorruptInputError(
                            f"Line {reader.line_num} has {len(row)} fields but the header defines {width}.",
                            details={"line": reader.line_num, "fields": len(row), "expected": width},
                        )
                    row = row + [""] * (width - len(row))
                    rows.append({n: convert_cell(c) for n, c in zip(names, row)})
                else:
                    rows.append([convert_cell(c) for c in row])
        except csv.Error as exc:
            raise CorruptInputError(f"Malformed CSV near line {reader.line_num}: {exc}", details={"line": reader.line_num}) from None

        if not rows:
            ctx.warn("The CSV has a header but no data rows; the output is an empty array." if o["header"] else "The CSV contains no rows.")
        with dst.open("w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=o["indent"] or None, separators=None if o["indent"] else (",", ":"))
            fh.write("\n")

    @staticmethod
    def _header_names(header: list[str], ctx: Context) -> list[str]:
        names: list[str] = []
        seen: dict[str, int] = {}
        renamed = False
        for i, raw in enumerate(header, start=1):
            name = raw.strip() or f"column_{i}"
            if not raw.strip():
                renamed = True
            if name in seen:
                seen[name] += 1
                name = f"{name}_{seen[name]}"
                renamed = True
            seen.setdefault(name, 1)
            names.append(name)
        if renamed:
            ctx.warn("Empty or duplicate column names were renamed (column_N / name_2).")
        return names


# ---------------------------------------------------------------------------
def _reject_constant(name: str) -> Any:
    raise CorruptInputError(f"JSON contains the non-standard constant {name}, which cannot be represented in CSV.")


def _flatten(obj: dict[str, Any], sep: str, prefix: str, out: dict[str, Any], collisions: set[str]) -> None:
    for key, value in obj.items():
        full = f"{prefix}{sep}{key}" if prefix else str(key)
        if isinstance(value, dict) and value:
            _flatten(value, sep, full, out, collisions)
        else:
            if full in out:
                collisions.add(full)
            out[full] = value


def _cell(value: Any, escape_formulas: bool) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, str):
        if escape_formulas and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + value
        return value
    return json.dumps(value, ensure_ascii=False)  # nested list / empty dict


class JsonToCsv(Converter):
    source, target, name = "json", "csv", "json-stdlib"
    options = (
        Option("delimiter", "str", ",", "Output field delimiter: one character or 'tab'."),
        Option("flatten", "bool", True, "Flatten nested objects into dotted column names (a.b). If false they are stored as JSON text."),
        Option("separator", "str", ".", "Separator used when flattening nested keys."),
        Option("bom", "bool", False, "Write a UTF-8 byte-order mark so Excel opens the file as UTF-8."),
        Option("escape_formulas", "bool", False, "Prefix text cells starting with = + - @ with an apostrophe to neutralise spreadsheet formula injection."),
    )

    def convert(self, src: Path, dst: Path, ctx: Context) -> None:
        o = ctx.options
        delimiter = "\t" if o["delimiter"].lower() in ("tab", "\\t") else o["delimiter"]
        if len(delimiter) != 1:
            raise InvalidOptionError("Option 'delimiter' must be a single character or 'tab'.", details={"option": "delimiter"})
        if not o["separator"]:
            raise InvalidOptionError("Option 'separator' must not be empty.", details={"option": "separator"})

        text = decode_bytes(src.read_bytes(), None, ctx)
        try:
            data = json.loads(text, parse_constant=_reject_constant)
        except json.JSONDecodeError as exc:
            raise CorruptInputError(
                f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}.",
                details={"line": exc.lineno, "column": exc.colno},
            ) from None
        except RecursionError:
            raise CorruptInputError("The JSON document is nested too deeply.") from None

        header: list[str] | None
        table: list[list[str]]
        try:
            header, table = self._tabulate(data, o, ctx)
        except RecursionError:
            raise CorruptInputError("The JSON document is nested too deeply.") from None

        encoding = "utf-8-sig" if o["bom"] else "utf-8"
        with dst.open("w", encoding=encoding, newline="") as fh:
            writer = csv.writer(fh, delimiter=delimiter, lineterminator="\n")
            if header is not None:
                writer.writerow([_cell(h, o["escape_formulas"]) for h in header])
            writer.writerows(table)

    def _tabulate(self, data: Any, o: dict[str, Any], ctx: Context) -> tuple[list[str] | None, list[list[str]]]:
        esc = o["escape_formulas"]
        if isinstance(data, dict):
            ctx.warn("The top-level JSON value is an object; it was written as a single CSV row.")
            data = [data]
        if not isinstance(data, list):
            raise CorruptInputError("The top-level JSON value must be an array or an object.")
        if not data:
            raise CorruptInputError("The JSON array is empty; there is nothing to write.")

        if all(isinstance(x, dict) for x in data):
            records: list[dict[str, Any]] = []
            collisions: set[str] = set()
            columns: dict[str, None] = {}
            for i, item in enumerate(data, start=1):
                if i % 5000 == 0:
                    ctx.check()
                if o["flatten"]:
                    flat: dict[str, Any] = {}
                    _flatten(item, o["separator"], "", flat, collisions)
                else:
                    flat = {str(k): v for k, v in item.items()}
                columns.update(dict.fromkeys(flat))
                records.append(flat)
            if collisions:
                shown = ", ".join(sorted(collisions)[:5])
                ctx.warn(f"Flattening produced duplicate column names ({shown}); later values overwrote earlier ones. Try a different 'separator' or flatten=false.")
            names = list(columns)
            return names, [[_cell(r.get(n), esc) for n in names] for r in records]
        if all(isinstance(x, list) for x in data):
            width = max(len(r) for r in data)
            return None, [[_cell(v, esc) for v in r] + [""] * (width - len(r)) for r in data]
        if not any(isinstance(x, (dict, list)) for x in data):
            return ["value"], [[_cell(v, esc)] for v in data]
        raise CorruptInputError(
            "The JSON array mixes objects, arrays and plain values; CSV needs a uniform array "
            "(all objects, all arrays, or all plain values)."
        )
