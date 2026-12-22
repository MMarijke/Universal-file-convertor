"""PDF <-> Markdown.

Markdown -> PDF  : markdown-it-py renders HTML (raw HTML disabled, images
                   replaced by their alt text, so nothing is ever fetched or
                   read from disk) and PyMuPDF's Story engine lays it out.
PDF -> Markdown  : heuristic layout analysis of the PDF text layer - headings
                   by font size, lists, code, ruled tables, links, bold/italic,
                   two-column reading order, repeated header/footer removal.
                   Scanned (image-only) PDFs have no text layer and are
                   rejected; OCR is out of scope.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from html import escape as html_escape
from pathlib import Path
from typing import Any

from ..errors import ConversionFailedError, CorruptInputError, NoExtractableTextError
from ..options import Option
from ..pipeline import Context, Converter
from ..textio import decode_bytes
from ._pdf import PAGES_OPTION, PASSWORD_OPTION, get_pymupdf, open_pdf, parse_pages

# =============================================================================
# Markdown -> PDF
# =============================================================================
_PAGE_SIZES = ("a4", "a5", "letter", "legal")

_CSS = """
body {{ font-family: sans-serif; font-size: {base}pt; line-height: 1.35; color: #111827; }}
h1 {{ font-size: 2em; margin: 0.9em 0 0.4em 0; }}
h2 {{ font-size: 1.6em; margin: 0.9em 0 0.4em 0; }}
h3 {{ font-size: 1.3em; margin: 0.8em 0 0.3em 0; }}
h4 {{ font-size: 1.1em; margin: 0.8em 0 0.3em 0; }}
h5, h6 {{ font-size: 1em; margin: 0.8em 0 0.3em 0; }}
p {{ margin: 0 0 0.7em 0; }}
ul, ol {{ margin: 0 0 0.7em 0; }}
li {{ margin: 0 0 0.2em 0; }}
code {{ font-family: monospace; }}
pre {{ font-family: monospace; font-size: 0.9em; background-color: #f3f4f6; padding: 5px; margin: 0 0 0.8em 0; }}
blockquote {{ margin: 0 0 0.8em 1em; padding-left: 8px; border-left: 3px solid #cbd5e1; color: #475569; }}
table {{ border-collapse: collapse; margin: 0 0 0.8em 0; }}
th, td {{ border: 1px solid #94a3b8; padding: 3px 6px; }}
th {{ background-color: #e2e8f0; font-weight: bold; }}
a {{ color: #1d4ed8; }}
hr {{ border: 0; border-top: 1px solid #94a3b8; margin: 1em 0; }}
"""


def _markdown_to_html(text: str) -> str:
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable(["table", "strikethrough"])

    def render_image(self, tokens, idx, options, env):  # never embed or fetch images
        tok = tokens[idx]
        alt = html_escape(tok.content or "".join(c.content for c in (tok.children or [])) or "image")
        return f"<em>[image: {alt}]</em>"

    md.add_render_rule("image", render_image)
    return md.render(text)


class MarkdownToPdf(Converter):
    source, target, name = "md", "pdf", "markdown-it + pymupdf"
    cost = 2
    requires = "pymupdf"
    options = (
        Option("page_size", "choice", "a4", "Paper size.", choices=_PAGE_SIZES),
        Option("margin_mm", "float", 20.0, "Page margin in millimetres.", min=5, max=60),
        Option("font_size", "float", 11.0, "Base font size in points.", min=6, max=24),
    )

    def convert(self, src: Path, dst: Path, ctx: Context) -> None:
        pymupdf = get_pymupdf()
        o = ctx.options
        text = decode_bytes(src.read_bytes(), None, ctx)
        if not text.strip():
            raise CorruptInputError("The Markdown file is empty.")
        html = _markdown_to_html(text)
        css = _CSS.format(base=o["font_size"])

        mediabox = pymupdf.paper_rect(o["page_size"])
        m = o["margin_mm"] * 72 / 25.4
        where = mediabox + (m, m, -m, -m)
        max_pages = ctx.settings.max_pdf_pages

        def rectfn(rect_num: int, filled: Any) -> tuple[Any, Any, Any]:
            ctx.check()
            if rect_num >= max_pages:
                raise ConversionFailedError(
                    f"The document would exceed {max_pages} pages (or contains content that cannot be paginated)."
                )
            return mediabox, where, pymupdf.Identity

        story = pymupdf.Story(html=html, user_css=css, em=o["font_size"])
        doc = story.write_with_links(rectfn)  # lays out every page and adds clickable link annotations
        try:
            doc.save(str(dst), garbage=3, deflate=True)
        finally:
            doc.close()


# =============================================================================
# PDF -> Markdown
# =============================================================================
_BULLET_CHARS = "•●▪■◦○‣∙·▫◆◇➢➤►▶–—-*+"
_BULLET_RE = re.compile(rf"^[{re.escape(_BULLET_CHARS)}]\s+(\S.*)$", re.S)
_BARE_MARKER_RE = re.compile(rf"^(?:[{re.escape(_BULLET_CHARS)}]|\d{{1,3}}[.)])$")
_NUM_RE = re.compile(r"^(\d{1,3})[.)]\s+(\S.*)$", re.S)
_PAGE_NUM_RE = re.compile(r"^\s*(page\s+)?\d+(\s*(/|of)\s*\d+)?\s*$", re.I)
_SENTENCE_END = re.compile(r"[.!?:;…][\"'”’)\]]*$")
_BLOCK_START_ESC = re.compile(r"^(#{1,6}\s|>|[-+*]\s|\d+[.)]\s|={3,}|-{3,}|~~~|```)")
_ZERO_WIDTH = dict.fromkeys(map(ord, "\xad​‌‍⁠﻿"))


@dataclass
class Run:
    text: str
    bold: bool = False
    italic: bool = False
    mono: bool = False
    link: str | None = None

    def style(self) -> tuple:
        return (self.bold, self.italic, self.mono, self.link)


@dataclass
class Line:
    runs: list[Run]
    x0: float
    y0: float
    x1: float
    y1: float
    size: float

    @property
    def text(self) -> str:
        return "".join(r.text for r in self.runs).strip()


@dataclass
class Block:
    lines: list[Line]

    @property
    def x0(self) -> float:
        return min(l.x0 for l in self.lines)

    @property
    def x1(self) -> float:
        return max(l.x1 for l in self.lines)

    @property
    def y0(self) -> float:
        return min(l.y0 for l in self.lines)


@dataclass
class TableItem:
    x0: float
    y0: float
    x1: float
    y1: float
    rows: list[list[str]]


@dataclass
class PageData:
    width: float
    height: float
    blocks: list[Block]
    tables: list[TableItem]


@dataclass
class Elem:
    kind: str  # h | p | li | code | table | note
    runs: list[Run] = field(default_factory=list)
    level: int = 0
    marker: str = "-"
    lines: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    text: str = ""
    x: float = 0.0  # left edge of a list item, used to recognise wrapped continuation lines


# ------------------------------------------------------------------ rendering
def escape_md(s: str) -> str:
    s = re.sub(r"([\\`*\[\]<])", r"\\\1", s)
    return re.sub(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])", r"\\_", s)


def _safe_uri(uri: str) -> str:
    return uri.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _code_span(core: str) -> str:
    if "`" in core:
        return f"`` {core} ``"
    return f"`{core}`"


def _normalize_runs(runs: list[Run], strip_style: bool) -> list[Run]:
    cleaned = [Run(r.text, False if strip_style else r.bold, False if strip_style else r.italic, False if strip_style else r.mono, r.link) for r in runs if r.text]
    for i in range(1, len(cleaned) - 1):  # a lone space between two identically styled runs joins them
        r = cleaned[i]
        if r.text.isspace() and cleaned[i - 1].style() == cleaned[i + 1].style():
            r.bold, r.italic, r.mono, r.link = cleaned[i - 1].bold, cleaned[i - 1].italic, cleaned[i - 1].mono, cleaned[i - 1].link
    merged: list[Run] = []
    for r in cleaned:
        if merged and merged[-1].style() == r.style():
            merged[-1].text += r.text
        else:
            merged.append(Run(r.text, r.bold, r.italic, r.mono, r.link))
    return merged


def _render_run(r: Run) -> str:
    core = r.text.strip()
    if not core:
        return r.text
    lead = r.text[: len(r.text) - len(r.text.lstrip())]
    trail = r.text[len(r.text.rstrip()):]
    if r.mono:
        inner = _code_span(core)
    else:
        inner = escape_md(core)
        if r.bold and r.italic:
            inner = f"***{inner}***"
        elif r.bold:
            inner = f"**{inner}**"
        elif r.italic:
            inner = f"*{inner}*"
    if r.link:
        inner = f"[{inner}]({_safe_uri(r.link)})"
    return lead + inner + trail


def render_runs(runs: list[Run], strip_style: bool = False) -> str:
    text = "".join(_render_run(r) for r in _normalize_runs(runs, strip_style))
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def _join_runs(acc: list[Run], new: list[Run]) -> None:
    """Append a wrapped line to a paragraph, repairing end-of-line hyphenation."""
    if not new:
        return
    if not acc:
        acc.extend(new)
        return
    prev = acc[-1]
    stripped = prev.text.rstrip()
    first = new[0].text.lstrip()
    if stripped.endswith("-") and len(stripped) > 1 and stripped[-2].isalpha() and first[:1].islower():
        prev.text = stripped[:-1]
        new[0] = Run(first, *new[0].style()[:3], new[0].link)
        acc.extend(new)
        return
    prev.text = prev.text.rstrip() + " "
    new[0] = Run(new[0].text.lstrip(), new[0].bold, new[0].italic, new[0].mono, new[0].link)
    acc.extend(new)


# ------------------------------------------------------------------ the converter
def _style_of(span: dict[str, Any]) -> tuple[bool, bool, bool]:
    flags, font = span["flags"], span["font"].lower()
    bold = bool(flags & 16) or any(k in font for k in ("bold", "black", "heavy", "semibold", "demi"))
    italic = bool(flags & 2) or any(k in font for k in ("italic", "oblique"))
    mono = bool(flags & 8) or any(k in font for k in ("mono", "courier", "consolas", "menlo", "typewriter"))
    return bold, italic, mono


def _in_rect(cx: float, cy: float, r: Any, pad: float = 0.0) -> bool:
    return r[0] - pad <= cx <= r[2] + pad and r[1] - pad <= cy <= r[3] + pad


class PdfToMarkdown(Converter):
    source, target, name = "pdf", "md", "pymupdf (layout heuristics)"
    cost = 3
    requires = "pymupdf"
    options = (
        PASSWORD_OPTION,
        PAGES_OPTION,
        Option("tables", "bool", True, "Detect ruled tables and emit Markdown tables."),
        Option("strip_headers_footers", "bool", True, "Drop running headers, footers and page numbers that repeat across pages."),
        Option("page_breaks", "bool", False, "Insert an HTML comment marking each page boundary."),
    )

    # ------------------------------------------------------------------ entry
    def convert(self, src: Path, dst: Path, ctx: Context) -> None:
        o = ctx.options
        doc = open_pdf(src, o["password"], ctx.settings)
        try:
            indexes = parse_pages(o["pages"], doc.page_count)
            pages: list[PageData] = []
            for i in indexes:
                ctx.check()
                pages.append(self._extract_page(doc[i], o["tables"]))
        finally:
            doc.close()

        if not any(b.lines for p in pages for b in p.blocks) and not any(p.tables for p in pages):
            raise NoExtractableTextError(
                "The PDF has no extractable text (it looks like a scanned or image-only document). "
                "OCR is not supported."
            )
        if o["strip_headers_footers"]:
            self._strip_running_text(pages)

        body = self._body_size(pages)
        levels = self._heading_levels(pages, body)
        per_page: list[list[Elem]] = []
        for page in pages:
            ctx.check()
            per_page.append(self._page_elements(page, body, levels))
        elems = self._merge_pages(per_page, o["page_breaks"], indexes)
        text = self._assemble(elems)
        if not text.strip():
            raise NoExtractableTextError("No text could be recovered from the PDF.")
        dst.write_text(text, encoding="utf-8")

    # ------------------------------------------------------------------ extraction
    def _extract_page(self, page: Any, want_tables: bool) -> PageData:
        pymupdf = get_pymupdf()

        data = page.get_text("dict", flags=pymupdf.TEXT_MEDIABOX_CLIP)
        links = [(l["from"], l["uri"]) for l in page.get_links() if l.get("uri")]
        tables: list[TableItem] = []
        if want_tables:
            try:
                for t in page.find_tables().tables:
                    rows = [[(c or "").replace("\n", " ").strip() for c in row] for row in t.extract()]
                    rows = [r for r in rows if any(r)]
                    if len(rows) >= 2 and max(len(r) for r in rows) >= 2:
                        tables.append(TableItem(*t.bbox, rows))
            except Exception:  # table detection is best-effort; never fail the conversion for it
                tables = []

        blocks: list[Block] = []
        for b in data["blocks"]:
            if b["type"] != 0:
                continue
            lines: list[Line] = []
            for ln in b["lines"]:
                if abs(ln["dir"][0]) < 0.9:  # skip rotated / vertical text (watermarks, margin notes)
                    continue
                runs: list[Run] = []
                size = 0.0
                for sp in ln["spans"]:
                    text = sp["text"].translate(_ZERO_WIDTH).replace("\xa0", " ")
                    if not text:
                        continue
                    if text.strip():
                        size = max(size, sp["size"])
                    bx = sp["bbox"]
                    cx, cy = (bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2
                    uri = next((u for r, u in links if _in_rect(cx, cy, r)), None)
                    bold, italic, mono = _style_of(sp)
                    runs.append(Run(text, bold, italic, mono, uri))
                if not "".join(r.text for r in runs).strip():
                    continue
                x0, y0, x1, y1 = ln["bbox"]
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                if any(_in_rect(cx, cy, (t.x0, t.y0, t.x1, t.y1), 2) for t in tables):
                    continue
                lines.append(Line(runs, x0, y0, x1, y1, size or 10.0))
            if lines:
                blocks.append(Block(lines))
        return PageData(page.rect.width, page.rect.height, blocks, tables)

    # ------------------------------------------------------------------ analysis
    @staticmethod
    def _strip_running_text(pages: list[PageData]) -> None:
        if len(pages) < 2:
            return

        def in_margin(page: PageData, ln: Line) -> bool:
            return ln.y1 < page.height * 0.08 or ln.y0 > page.height * 0.92

        counts: Counter[str] = Counter()
        for page in pages:
            keys = {re.sub(r"\d+", "#", ln.text.lower()) for b in page.blocks for ln in b.lines if in_margin(page, ln)}
            counts.update(keys)
        threshold = max(2, math.ceil(len(pages) * 0.5))
        repeated = {k for k, n in counts.items() if n >= threshold}
        for page in pages:
            for b in page.blocks:
                b.lines = [
                    ln for ln in b.lines
                    if not (in_margin(page, ln) and (_PAGE_NUM_RE.match(ln.text) or re.sub(r"\d+", "#", ln.text.lower()) in repeated))
                ]
            page.blocks = [b for b in page.blocks if b.lines]

    @staticmethod
    def _body_size(pages: list[PageData]) -> float:
        weights: Counter[float] = Counter()
        for p in pages:
            for b in p.blocks:
                for ln in b.lines:
                    weights[round(ln.size * 2) / 2] += len(ln.text)
        return weights.most_common(1)[0][0] if weights else 11.0

    @staticmethod
    def _heading_levels(pages: list[PageData], body: float) -> dict[float, int]:
        sizes: set[float] = set()
        for p in pages:
            for b in p.blocks:
                for ln in b.lines:
                    s = round(ln.size * 2) / 2
                    if s >= body * 1.08 and len(ln.text) <= 200 and not all(r.mono for r in ln.runs if r.text.strip()):
                        sizes.add(s)
        return {s: min(rank, 4) for rank, s in enumerate(sorted(sizes, reverse=True), start=1)}

    # ------------------------------------------------------------------ layout -> elements
    def _page_elements(self, page: PageData, body: float, levels: dict[float, int]) -> list[Elem]:
        items: list[tuple[float, float, float, float, Any]] = []
        for b in page.blocks:
            items.append((b.y0, b.x0, b.x1, sum(len(l.text) for l in b.lines), b))
        for t in page.tables:
            items.append((t.y0, t.x0, t.x1, 10_000, t))
        for b in page.blocks:
            b.lines = self._join_marker_lines(b.lines)
        ordered = self._reading_order(items, page.width)

        list_xs = [l.x0 for it in ordered if isinstance(it, Block) for l in it.lines if self._list_match(l)]
        base_x = min(list_xs) if list_xs else 0.0

        elems: list[Elem] = []
        for it in ordered:
            if isinstance(it, TableItem):
                elems.append(Elem("table", rows=it.rows))
            else:
                elems.extend(self._block_elements(it, body, levels, base_x))
        # adjacent code fragments belong to one listing
        out: list[Elem] = []
        for e in elems:
            if e.kind == "code" and out and out[-1].kind == "code":
                out[-1].lines.extend(e.lines)
            else:
                out.append(e)
        return out

    @staticmethod
    def _reading_order(items: list[tuple[float, float, float, float, Any]], width: float) -> list[Any]:
        mid, tol = width / 2, width * 0.03
        left = [i for i in items if i[2] <= mid + tol]
        right = [i for i in items if i[1] >= mid - tol and i not in left]
        total_chars = sum(i[3] for i in items) or 1
        two_column = (
            len(left) >= 3 and len(right) >= 3
            and sum(i[3] for i in left) >= 0.2 * total_chars
            and sum(i[3] for i in right) >= 0.2 * total_chars
        )
        by_pos = sorted(items, key=lambda i: (round(i[0]), i[1]))
        if not two_column:
            return [i[4] for i in by_pos]
        ordered: list[Any] = []
        band: list[tuple[float, float, float, float, Any]] = []

        def flush() -> None:
            ordered.extend(i[4] for i in sorted((i for i in band if i in left), key=lambda i: (i[0], i[1])))
            ordered.extend(i[4] for i in sorted((i for i in band if i not in left), key=lambda i: (i[0], i[1])))
            band.clear()

        for item in by_pos:
            if item in left or item in right:
                band.append(item)
            else:  # spans both columns: acts as a separator
                flush()
                ordered.append(item[4])
        flush()
        return ordered

    @staticmethod
    def _list_match(line: Line) -> re.Match[str] | None:
        text = line.text
        return _BULLET_RE.match(text) or _NUM_RE.match(text)

    def _block_elements(self, block: Block, body: float, levels: dict[float, int], base_x: float) -> list[Elem]:
        elems: list[Elem] = []
        para: Elem | None = None  # current paragraph or list item being extended
        prev: Line | None = None
        code_min_x = min(l.x0 for l in block.lines)

        def close() -> None:
            nonlocal para
            para = None

        for line in block.lines:
            gap = (line.y0 - prev.y1) if prev else 0.0
            new_para = prev is not None and gap > 0.5 * line.size
            prev = line
            is_mono = all(r.mono for r in line.runs if r.text.strip())
            level = levels.get(round(line.size * 2) / 2)
            text = line.text

            if level and len(text) <= 200 and not is_mono:
                if elems and elems[-1].kind == "h" and elems[-1].level == level and para is elems[-1] and not new_para:
                    _join_runs(elems[-1].runs, [Run(r.text, False, False, False, r.link) for r in line.runs])
                else:
                    elems.append(Elem("h", [Run(r.text, False, False, False, r.link) for r in line.runs], level=level))
                    para = elems[-1]
                continue

            if is_mono:
                raw = "".join(r.text for r in line.runs).rstrip().expandtabs(4)
                typed = len(raw) - len(raw.lstrip(" "))  # indentation stored as space glyphs
                placed = max(0, round((line.x0 - code_min_x) / max(line.size * 0.6, 1)))  # indentation by position
                code_line = " " * (typed + placed) + raw.lstrip(" ")
                if elems and elems[-1].kind == "code" and para is elems[-1] and not new_para:
                    elems[-1].lines.append(code_line)
                else:
                    elems.append(Elem("code", lines=[code_line]))
                    para = elems[-1]
                continue

            m = self._list_match(line)
            if m:
                ordered = bool(_NUM_RE.match(text))
                number = _NUM_RE.match(text).group(1) if ordered else ""  # type: ignore[union-attr]
                runs = self._strip_marker(line)
                step = max(body * 1.7, 12)
                nest = max(0, min(4, round((line.x0 - base_x) / step)))
                elems.append(Elem("li", runs, level=nest, marker=f"{number}." if ordered else "-", x=line.x0))
                para = elems[-1]
                continue

            # plain body text
            if para is not None and para.kind in ("p", "li") and not new_para and (para.kind == "p" or line.x0 >= para.x - 2):
                _join_runs(para.runs, list(line.runs))
            else:
                elems.append(Elem("p", list(line.runs)))
                para = elems[-1]
        close()
        return elems

    @staticmethod
    def _join_marker_lines(lines: list[Line]) -> list[Line]:
        """Word processors often emit a list bullet/number as its own line (symbol font).

        Re-attach a bare marker to the text that sits on the same visual row.
        """
        out: list[Line] = []
        i = 0
        while i < len(lines):
            ln = lines[i]
            nxt = lines[i + 1] if i + 1 < len(lines) else None
            if (
                nxt is not None
                and _BARE_MARKER_RE.match(ln.text)
                and abs((ln.y0 + ln.y1) / 2 - (nxt.y0 + nxt.y1) / 2) < 0.5 * max(ln.size, nxt.size)
                and nxt.x0 >= ln.x1 - 1
            ):
                runs = [Run(r.text, False, False, False, None) for r in ln.runs] + [Run(" ")] + list(nxt.runs)
                out.append(Line(runs, ln.x0, min(ln.y0, nxt.y0), nxt.x1, max(ln.y1, nxt.y1), nxt.size))
                i += 2
                continue
            out.append(ln)
            i += 1
        return out

    @staticmethod
    def _strip_marker(line: Line) -> list[Run]:
        runs = [Run(r.text, r.bold, r.italic, r.mono, r.link) for r in line.runs]
        for i, r in enumerate(runs):  # drop the bullet / number from the first non-blank run
            if r.text.strip():
                m = re.match(rf"^\s*(?:[{re.escape(_BULLET_CHARS)}]|\d{{1,3}}[.)])\s*", r.text)
                if m and m.end() > 0:
                    r.text = r.text[m.end():]
                    if not r.text.strip() and i + 1 < len(runs):
                        runs[i] = Run("")
                break
        return runs

    # ------------------------------------------------------------------ assembly
    @staticmethod
    def _merge_pages(per_page: list[list[Elem]], page_breaks: bool, indexes: list[int]) -> list[Elem]:
        out: list[Elem] = []
        for n, elems in zip(indexes, per_page):
            if page_breaks and n > indexes[0]:
                out.append(Elem("note", text=f"<!-- page {n + 1} -->"))
            if out and out[-1].kind == "p" and elems and elems[0].kind == "p":
                tail = "".join(r.text for r in out[-1].runs).rstrip()
                head = "".join(r.text for r in elems[0].runs).lstrip()
                if tail and head and not _SENTENCE_END.search(tail) and head[0].islower():
                    _join_runs(out[-1].runs, elems[0].runs)
                    elems = elems[1:]
            out.extend(elems)
        return out

    @staticmethod
    def _assemble(elems: list[Elem]) -> str:
        chunks: list[str] = []
        prev_kind, prev_marker = "", "-"
        for e in elems:
            if e.kind == "h":
                text = render_runs(e.runs, strip_style=True)
                if not text:
                    continue
                piece = f"{'#' * e.level} {text}"
            elif e.kind == "p":
                text = render_runs(e.runs)
                if not text:
                    continue
                piece = "\\" + text if _BLOCK_START_ESC.match(text) else text
            elif e.kind == "li":
                text = render_runs(e.runs)
                if not text:
                    continue
                piece = f"{'    ' * e.level}{e.marker} {text}"
            elif e.kind == "code":
                fence = "```"
                body = "\n".join(e.lines)
                while fence in body:
                    fence += "`"
                piece = f"{fence}\n{body}\n{fence}"
            elif e.kind == "table":
                width = max(len(r) for r in e.rows)
                rows = [[escape_md(c).replace("|", "\\|") for c in r] + [""] * (width - len(r)) for r in e.rows]
                lines = ["| " + " | ".join(rows[0]) + " |", "|" + " --- |" * width]
                lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                piece = "\n".join(lines)
            else:
                piece = e.text
            same_list = e.kind == "li" and prev_kind == "li" and (e.marker == "-") == (prev_marker == "-")
            if chunks:
                chunks.append("\n" if same_list else "\n\n")
            chunks.append(piece)
            prev_kind = e.kind
            prev_marker = e.marker
        return re.sub(r"\n{3,}", "\n\n", "".join(chunks)).strip() + "\n"
