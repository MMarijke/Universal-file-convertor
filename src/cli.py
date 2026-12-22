"""Command-line interface: ``fileconv convert | formats | plan | serve``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .config import Settings
from .core import conversion_table, convert_file, default_registry
from .errors import FileConvError
from .formats import FORMATS, resolve_format

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2


def _eprint(*parts: object) -> None:
    print(*parts, file=sys.stderr)


def _parse_options(pairs: Sequence[str]) -> dict[str, str]:
    options: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise argparse.ArgumentTypeError(f"invalid option {pair!r}; expected KEY=VALUE")
        options[key.strip()] = value
    return options


# --------------------------------------------------------------------------- convert
def cmd_convert(args: argparse.Namespace) -> int:
    try:
        options = _parse_options(args.option)
    except argparse.ArgumentTypeError as exc:
        _eprint(f"fileconv: error: {exc}")
        return EXIT_USAGE
    if args.output and len(args.inputs) > 1 and not args.output.is_dir():
        _eprint("fileconv: error: -o/--output must be a directory when converting several files (or use -d).")
        return EXIT_USAGE
    out_dir: Path | None = args.output_dir or (args.output if args.output and args.output.is_dir() else None)
    if args.output_dir:
        try:
            args.output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            _eprint(f"fileconv: error: cannot create output directory {args.output_dir}: {exc.strerror}")
            return EXIT_USAGE
    settings = Settings.from_env()

    results: list[dict[str, Any]] = []
    failures = 0
    for path in args.inputs:
        entry: dict[str, Any] = {"input": str(path), "ok": False}
        try:
            progress = None
            if not args.quiet:
                progress = lambda i, n, label: _eprint(f"  [{i}/{n}] {label}") if n > 1 else None  # noqa: E731
            if args.output and len(args.inputs) == 1 and not args.output.is_dir():
                dest: Path | None = args.output
            elif out_dir:
                dest = out_dir
            else:
                dest = None
            if not args.quiet:
                _eprint(f"{path} → {args.target}")
            result = convert_file(
                path, args.target, output=dest, source=args.source, options=options,
                settings=settings, timeout=args.timeout, progress=progress, overwrite=args.force,
            )
            entry.update(ok=True, output=str(result.path), warnings=result.warnings)
            for warning in result.warnings:
                _eprint(f"  warning: {warning}")
            if not args.json:
                print(result.path)
        except FileConvError as exc:
            failures += 1
            entry.update(error={"code": exc.code, "message": exc.message})
            _eprint(f"fileconv: {path}: {exc.message} [{exc.code}]")
        except KeyboardInterrupt:
            _eprint("fileconv: interrupted")
            return 130
        except Exception as exc:  # noqa: BLE001 - keep a batch going and report instead of a traceback
            failures += 1
            entry.update(error={"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"})
            _eprint(f"fileconv: {path}: unexpected error: {type(exc).__name__}: {exc}")
        results.append(entry)
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    return EXIT_FAILED if failures else EXIT_OK


# --------------------------------------------------------------------------- formats / plan
def cmd_formats(args: argparse.Namespace) -> int:
    rows = conversion_table(default_registry(), Settings.from_env())
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return EXIT_OK
    if args.source:
        wanted = resolve_format(args.source).id
        rows = [r for r in rows if r["source"] == wanted]
    print(f"{'FROM':<6} {'TO':<6} {'PATH':<36} STATUS")
    for r in rows:
        path = "direct" if r["direct"] else " → ".join(s.split(" ")[0] for s in r["steps"])
        status = "ok" if r["available"] else f"unavailable: {r['unavailable_reason']}"
        print(f"{r['source']:<6} {r['target']:<6} {path:<36} {status}")
    return EXIT_OK


def cmd_plan(args: argparse.Namespace) -> int:
    registry, settings = default_registry(), Settings.from_env()
    try:
        src, dst = resolve_format(args.source), resolve_format(args.target)
        plan = registry.plan(src.id, dst.id, settings)
    except FileConvError as exc:
        _eprint(f"fileconv: {exc.message}")
        return EXIT_FAILED
    print(f"{src.id} → {dst.id}")
    for i, step in enumerate(plan.steps, start=1):
        print(f"  {i}. {step.label}")
    options = plan.merged_options()
    if options:
        print("\nOptions (pass with -O KEY=VALUE):")
        for o in options:
            extra = f" choices: {', '.join(o.choices)}" if o.choices else ""
            rng = f" range: {o.min:g}..{o.max:g}" if o.min is not None and o.max is not None else ""
            print(f"  {o.name} ({o.type}, default {o.default!r}){extra}{rng}\n      {o.description}")
    else:
        print("\nThis conversion has no options.")
    return EXIT_OK


# --------------------------------------------------------------------------- serve
def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app

    settings = Settings.from_env()
    if args.host not in ("127.0.0.1", "localhost", "::1") and not settings.api_key:
        _eprint("fileconv: warning: listening on a non-loopback address without FILECONV_API_KEY; anyone who can reach this port can use the converter.")
    uvicorn.run(create_app(settings), host=args.host, port=args.port, log_level=args.log_level)  # single process: task state is in memory
    return EXIT_OK


# --------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fileconv",
        description="Local-only file conversion: PDF/Markdown, CSV/JSON, DOCX/PDF and images.",
    )
    parser.add_argument("--version", action="version", version=f"fileconv {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    c = sub.add_parser("convert", help="convert one or more files", description="Convert files. The result path is printed to stdout.")
    c.add_argument("inputs", nargs="+", type=Path, metavar="INPUT")
    c.add_argument("-t", "--to", dest="target", required=True, metavar="FORMAT", help=f"target format ({', '.join(sorted(FORMATS))})")
    c.add_argument("-o", "--output", type=Path, help="output file (single input) or existing directory")
    c.add_argument("-d", "--output-dir", type=Path, help="write results into this directory")
    c.add_argument("-s", "--from", dest="source", metavar="FORMAT", help="override source-format detection")
    c.add_argument("-O", "--option", action="append", default=[], metavar="KEY=VALUE", help="converter option (repeatable); see 'fileconv plan'")
    c.add_argument("-f", "--force", action="store_true", help="overwrite existing output files")
    c.add_argument("--timeout", type=float, help="seconds before giving up (default: FILECONV_CONVERSION_TIMEOUT_SECONDS)")
    c.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    c.add_argument("--json", action="store_true", help="print a machine-readable result report")
    c.set_defaults(func=cmd_convert)

    f = sub.add_parser("formats", help="list supported conversions")
    f.add_argument("source", nargs="?", help="only conversions from this format")
    f.add_argument("--json", action="store_true")
    f.set_defaults(func=cmd_formats)

    p = sub.add_parser("plan", help="show how a conversion runs and which options it accepts")
    p.add_argument("source")
    p.add_argument("target")
    p.set_defaults(func=cmd_plan)

    s = sub.add_parser("serve", help="run the HTTP API and demo UI", description="Run the API. Configure via FILECONV_* environment variables.")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--log-level", default="info", choices=["critical", "error", "warning", "info", "debug"])
    s.set_defaults(func=cmd_serve)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except FileConvError as exc:
        _eprint(f"fileconv: {exc.message}")
        return EXIT_FAILED
    except BrokenPipeError:
        return EXIT_OK
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
