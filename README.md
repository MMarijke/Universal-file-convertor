# fileconv

A local-only file conversion service: a modular conversion pipeline behind an
async REST API (FastAPI), a command-line tool, and a drag-and-drop demo page.
Files never leave the machine: there are no cloud calls, and the Markdown→PDF
renderer refuses to fetch remote images.

| From → To | Engine |
|---|---|
| CSV ↔ JSON | stdlib `csv` / `json` |
| PDF → Markdown | PyMuPDF layout analysis (headings, lists, tables, code, links) |
| Markdown → PDF | markdown-it-py + PyMuPDF Story |
| DOCX → PDF | LibreOffice (headless) |
| PDF → DOCX | pdf2docx |
| PNG, JPG, WebP, GIF, BMP, TIFF (any → any) | Pillow |
| Everything else (e.g. DOCX → Markdown, Markdown → DOCX) | chained automatically through PDF |

[![CI](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml)

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"           # Python 3.11+
# DOCX → PDF also needs LibreOffice:  apt install libreoffice-writer   (or set FILECONV_SOFFICE_PATH)

fileconv serve                    # http://127.0.0.1:8000  (demo page; API docs at /docs)
fileconv convert report.md -t pdf
pytest                            # 180+ tests; LibreOffice tests skip if it is missing
```

## CLI

```
fileconv convert INPUT... -t FORMAT [-o FILE|DIR] [-d DIR] [-s FORMAT] [-O KEY=VALUE]... [-f] [--timeout SEC] [-q] [--json]
fileconv formats [SOURCE] [--json]       # what can be converted, via which steps, and whether it is available
fileconv plan SOURCE TARGET              # steps and every option the conversion accepts
fileconv serve [--host H] [--port P]     # default 127.0.0.1:8000
```

Results paths go to **stdout**, progress and warnings to **stderr**, so
`out=$(fileconv convert a.csv -t json -q)` works. Existing outputs are not
overwritten without `-f`. Exit codes: `0` success, `1` at least one file
failed, `2` usage error, `130` interrupted. Several inputs are processed
independently; one failure does not stop the rest.

```bash
fileconv convert photo.png -t jpg -O quality=80 -O max_dimension=1600
fileconv convert notes.docx -t md          # docx → pdf → md
fileconv convert scan.pdf -t md -O pages=1-3 -O password=secret
```

## HTTP API

Conversions are asynchronous: submit, poll, download. Format, conversion path
and options are validated **at submit time** (4xx); problems that only appear
while converting (corrupt file, wrong PDF password…) fail the task with an
error object.

```bash
# 1. submit (202 + Location header)
curl -F file=@people.csv -F target=json -F 'options={"indent":0}' http://127.0.0.1:8000/v1/tasks
# 2. poll until state is succeeded | failed | cancelled
curl http://127.0.0.1:8000/v1/tasks/$ID
# 3. download
curl -OJ http://127.0.0.1:8000/v1/tasks/$ID/result
# cancel and/or delete
curl -X DELETE http://127.0.0.1:8000/v1/tasks/$ID
```

| Route | Purpose |
|---|---|
| `POST /v1/tasks` | multipart: `file`, `target`, optional `source`, optional `options` (JSON object string) → `202` task |
| `GET /v1/tasks/{id}` | state (`queued`/`running`/`succeeded`/`failed`/`cancelled`), steps, progress, warnings, `error`, `result` |
| `GET /v1/tasks/{id}/result` | the converted file (always `attachment`); `409` until succeeded |
| `DELETE /v1/tasks/{id}` | cancels a running task (process group killed) and removes its files |
| `GET /v1/formats` | formats, conversions, steps, and each conversion's options |
| `GET /v1/health` | status, dependency availability, queue stats |
| `GET /docs`, `/openapi.json` | interactive docs |

Errors always look like `{"error": {"code", "message", "details"}}`:

| Code | HTTP | Meaning |
|---|---|---|
| `invalid_request` | 422 | missing/malformed request fields |
| `unsupported_format` | 415 | unknown format, or legacy `.doc`/`.xls` |
| `format_mismatch` | 422 | file content is not what its name/`source` claims |
| `no_conversion_path` | 422 | e.g. CSV → PNG (`details.supported_targets` lists alternatives) |
| `invalid_option` | 422 | unknown option name or bad value |
| `file_too_large` / `empty_file` | 413 / 422 | size limits (upload, zip expansion, image pixels, PDF pages) |
| `dependency_missing` | 501 | e.g. LibreOffice not installed |
| `queue_full` | 429 | too many unfinished tasks (`Retry-After` set) |
| `task_not_found` / `task_not_ready` | 404 / 409 | |
| `unauthorized` | 401 | API key required or wrong |
| `invalid_input`, `password_required`, `no_extractable_text`, `conversion_failed`, `timeout`, `cancelled`, `worker_crashed`, `internal_error` | (task `error`) | failures during conversion |

## Converter options

Pass as `-O key=value` (CLI), the `options` JSON field (API), or `options={…}` (library).
Unknown names are rejected. `fileconv plan SRC DST` shows those valid for a pair.

| Option | Applies to | Default | Meaning |
|---|---|---|---|
| `delimiter` | CSV→JSON, JSON→CSV | `auto` | one character, `tab`, or `auto` (sniffed; JSON→CSV uses `,`) |
| `encoding` | CSV→JSON | `auto` | BOM/UTF-8, falling back to Windows-1252 with a warning |
| `header` | CSV→JSON | `true` | first row is field names; `false` gives arrays of arrays |
| `infer_types` | CSV→JSON | `true` | numbers, booleans, empty→null; `007` and >15-digit integers stay strings |
| `indent` | CSV→JSON | `2` | `0` = compact |
| `flatten` | JSON→CSV | `true` | nested objects become `a.b` columns |
| `separator` | JSON→CSV | `.` | key separator when flattening |
| `bom` | JSON→CSV | `false` | UTF-8 BOM so Excel opens it correctly |
| `escape_formulas` | JSON→CSV | `false` | prefix `=`,`+`,`-`,`@` text cells with `'` (formula injection) |
| `password` | PDF→MD, PDF→DOCX | – | for encrypted PDFs; never echoed in errors |
| `pages` | PDF→MD, PDF→DOCX | `all` | e.g. `1-3,5` |
| `tables` | PDF→MD | `true` | detect ruled tables |
| `strip_headers_footers` | PDF→MD | `true` | drop repeating headers, footers, page numbers |
| `page_breaks` | PDF→MD | `false` | `<!-- page N -->` markers |
| `page_size` | MD→PDF | `a4` | `a4`, `a5`, `letter`, `legal` |
| `margin_mm` | MD→PDF | `20` | page margin |
| `font_size` | MD→PDF | `11` | base size in points |
| `quality` | images → JPG/WebP | `90` | 1–100 |
| `lossless` | images → WebP | `false` | lossless encoding |
| `compression` | images → TIFF | `lzw` | TIFF compression |
| `max_dimension` | images | `0` | shrink to fit; never enlarges; 0 = keep |
| `background` | images | `#ffffff` | colour transparency is flattened onto when the target has no alpha |
| `frames` | animated images | `first` | `all` keeps every frame for GIF/WebP/TIFF targets |

Images are auto-rotated from EXIF, CMYK and 16-bit data are converted, and
ICC profiles are kept for RGB output.

## Configuration

Environment variables (all optional):

| Variable | Default | |
|---|---|---|
| `FILECONV_MAX_UPLOAD_MB` | 50 | upload cap (413 above it) |
| `FILECONV_MAX_PDF_PAGES` | 1000 | PDF input/output page cap |
| `FILECONV_MAX_IMAGE_PIXELS` | 100000000 | decompression-bomb guard |
| `FILECONV_MAX_IMAGE_FRAMES` | 300 | animation frame cap |
| `FILECONV_MAX_ZIP_UNCOMPRESSED_MB` | 300 | DOCX zip-bomb guard |
| `FILECONV_MAX_CONCURRENCY` | CPU count (max 4) | conversions running at once |
| `FILECONV_MAX_PENDING_TASKS` | 100 | unfinished tasks before 429 |
| `FILECONV_TASK_TTL_SECONDS` | 3600 | finished tasks and files are deleted after this (and the oldest are evicted early once more than 4 × `MAX_PENDING_TASKS` results are stored) |
| `FILECONV_CONVERSION_TIMEOUT_SECONDS` | 180 | hard per-task limit (worker is killed) |
| `FILECONV_WORKER_MEMORY_LIMIT_MB` | 0 | address-space limit per worker (POSIX; 0 = off) |
| `FILECONV_WORK_DIR` | temp dir | where task files live; dedicate it to one server (startup deletes leftover `task-*` folders) |
| `FILECONV_SOFFICE_PATH` | auto | LibreOffice binary |
| `FILECONV_API_KEY` | – | if set, `/v1/*` requires `X-API-Key` or `Authorization: Bearer` |
| `FILECONV_CORS_ORIGINS` | – | comma-separated; no CORS headers when empty |

## Architecture

```
api.py ── tasks.py (queue, lifecycle, TTL) ──spawn──▶ worker.py ──▶ core.execute_job ──▶ pipeline.run_plan
cli.py ──────────────────────────────────────────────────────────▶ core.convert_file ──┘
                                                        pipeline.Registry (Dijkstra over converters)
                                                        converters/ csv_json · images · pdf_md · docx_pdf
```

* **Pipeline.** Each `Converter` declares `source`, `target`, `cost`, typed
  `options` and a `convert(src, dst, ctx)`. The `Registry` finds the cheapest
  chain (so DOCX→Markdown is DOCX→PDF→Markdown, with a warning that quality
  can drop over several steps). Validation (format sniffing by magic bytes,
  path planning, option coercion) is shared by CLI and API via `prepare_job`.
* **Isolation.** The API never converts in-process. Each task runs
  `python -m fileconv.worker` in its own process group; timeout or cancel
  kills the whole group (including LibreOffice). A parser crash fails one
  task, not the server.
* **Safety.** Filenames are sanitised and never used as paths; uploads are
  streamed with a size cap; task ids are unguessable; results download as
  attachments; the demo page is served with a strict CSP; PDFs, images and zips
  have size limits; raw HTML and remote images are not rendered in MD→PDF.

### Adding a converter

```python
# src/fileconv/converters/txt_md.py
from ..options import Option
from ..pipeline import Context, Converter

class TxtToMd(Converter):
    source, target, name, cost = "txt", "md", "plain copy", 1
    options = (Option("wrap", "bool", False, "Hard-wrap at 80 columns."),)

    def convert(self, src, dst, ctx: Context) -> None:
        ctx.check()                       # cooperative deadline check in long loops
        if ctx.options["wrap"]:
            ctx.warn("Wrapping is approximate.")
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
```


Add the format to `FORMATS` in `formats.py` (extensions, media type, whether it is text),
add an instance to the list in `build_default_registry()` (`converters/__init__.py`), and it appears in the CLI, API,
`/v1/formats` and the demo UI automatically.

## Deployment notes

* **Docker.** A `Dockerfile` is included but has not been built or tested; check it before relying on it.
* **Single process.** Task state is in memory; run one uvicorn process
  (`fileconv serve`), not several workers. Concurrency comes from worker
  subprocesses.
* **Run under an init** (Docker `--init`, tini, systemd) so killed LibreOffice
  children are reaped.
* **Binding.** `serve` listens on 127.0.0.1 by default and warns if you bind
  elsewhere without `FILECONV_API_KEY`. Authentication here is a single shared
  key; for real multi-user exposure put it behind a reverse proxy with proper
  auth, TLS and rate limiting (not included).
* **Network.** Nothing in the code makes outbound requests; deny egress for the
  LibreOffice process as well if documents are untrusted.
* **Licences.** PyMuPDF is AGPL-3.0 (or commercial). That matters if you
  distribute or host this as a service; check it before doing so.

## Limitations

* PDF→Markdown is heuristic. It handles typical text PDFs well (headings by
  font size, lists, ruled tables, code, links, two-column order), but not
  scanned PDFs (no OCR: you get `no_extractable_text`), borderless tables,
  blockquotes or images.
* Markdown→PDF uses built-in fonts, so scripts outside Latin may not render.
* Chained conversions (DOCX→Markdown) inherit the weaknesses of each step.
* Legacy `.doc`, `.xls`, `.ppt` are not supported (convert to DOCX first).
* Task state is lost on restart; results are deleted after the TTL.

## License

MIT for this code (see `LICENSE`). Dependencies keep their own licences; note PyMuPDF is AGPL-3.0 (see above).
