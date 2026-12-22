"""Validate-then-run orchestration shared by the CLI, the API worker and library users."""

from __future__ import annotations

import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .config import Settings
from .converters import build_default_registry
from .errors import DependencyMissingError, FileConvError, NoConversionPathError
from .formats import Format, detect_format, resolve_format, safe_stem
from .options import resolve_options
from .pipeline import Plan, ProgressFn, Registry, run_plan

_default_registry: Registry | None = None


def default_registry() -> Registry:
    global _default_registry
    if _default_registry is None:
        _default_registry = build_default_registry()
    return _default_registry


@dataclass
class Job:
    """A fully validated conversion, ready to execute."""

    input_path: Path
    filename: str
    source: Format
    target: Format
    plan: Plan
    step_options: list[dict[str, Any]]
    warnings: list[str] = field(default_factory=list)

    @property
    def output_name(self) -> str:
        return f"{safe_stem(self.filename)}.{self.target.ext}"


@dataclass
class JobResult:
    path: Path
    filename: str
    media_type: str
    warnings: list[str]


def prepare_job(
    input_path: Path,
    filename: str,
    target: str,
    *,
    settings: Settings,
    registry: Registry | None = None,
    source: str | None = None,
    options: Mapping[str, Any] | None = None,
) -> Job:
    """Detect the input type, plan the conversion path and validate options.

    Raises a ``ValidationError`` subclass (or ``DependencyMissingError``) for anything
    the caller can detect up front, so bad requests fail before any work is queued.
    """
    registry = registry or default_registry()
    target_fmt = resolve_format(target)
    source_fmt, warnings = detect_format(input_path, filename, settings, declared=source)
    plan = registry.plan(source_fmt.id, target_fmt.id, settings)
    step_options = resolve_options(plan.option_specs(), options)
    return Job(input_path, filename, source_fmt, target_fmt, plan, step_options, warnings)


def execute_job(
    job: Job,
    out_dir: Path,
    work_dir: Path,
    settings: Settings,
    *,
    deadline: float | None = None,
    progress: ProgressFn | None = None,
) -> JobResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / job.output_name
    if out_path == job.input_path:  # e.g. png -> png in the same directory
        out_path = out_dir / f"{safe_stem(job.filename)}.converted.{job.target.ext}"
    result = run_plan(
        job.plan, job.step_options, job.input_path, out_path, work_dir, settings,
        deadline=deadline, progress=progress,
    )
    return JobResult(result.output, out_path.name, job.target.media_type, [*job.warnings, *result.warnings])


def conversion_table(registry: Registry, settings: Settings) -> list[dict[str, Any]]:
    """Every supported (source, target) pair with its steps, options and availability."""
    rows: list[dict[str, Any]] = []
    for src in registry.sources():
        every, runnable = registry.reachable(src), registry.reachable(src, settings)
        for tgt in sorted(every):
            plan = runnable.get(tgt, every[tgt])
            reason = None
            if tgt not in runnable:
                try:
                    registry.plan(src, tgt, settings)
                except DependencyMissingError as exc:
                    reason = exc.message
                except NoConversionPathError:
                    continue
            rows.append(
                {
                    "source": src,
                    "target": tgt,
                    "direct": plan.direct,
                    "steps": plan.labels(),
                    "available": tgt in runnable,
                    "unavailable_reason": reason,
                    "options": [o.describe() for o in plan.merged_options()],
                }
            )
    return rows


def convert_file(
    input_path: str | Path,
    target: str,
    *,
    output: str | Path | None = None,
    source: str | None = None,
    options: Mapping[str, Any] | None = None,
    settings: Settings | None = None,
    registry: Registry | None = None,
    timeout: float | None = None,
    progress: ProgressFn | None = None,
    overwrite: bool = True,
) -> JobResult:
    """Convert a file in-process (library entry point; the CLI uses this too).

    ``output`` may be a file path or an existing directory; by default the result
    is written next to the input. Returns a ``JobResult`` whose ``path`` is final.
    """
    settings = settings or Settings.from_env()
    path = Path(input_path)
    if not path.is_file():
        raise FileConvError(f"Input file not found: {path}")
    job = prepare_job(path, path.name, target, settings=settings, registry=registry, source=source, options=options)

    dest = Path(output) if output else path.parent / job.output_name
    if dest.is_dir():
        dest = dest / job.output_name
    if dest.resolve() == path.resolve():
        raise FileConvError("The output path would overwrite the input file; choose a different output.")
    if dest.exists() and not overwrite:
        raise FileConvError(f"{dest} already exists (use --force to overwrite).")

    deadline = time.monotonic() + (timeout or settings.conversion_timeout_seconds)
    base = settings.base_work_dir()
    if base:
        base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fileconv-", dir=base) as tmp:
        tmp_path = Path(tmp)
        result = execute_job(job, tmp_path / "out", tmp_path / "work", settings, deadline=deadline, progress=progress)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(result.path), dest)
    return JobResult(dest, dest.name, result.media_type, result.warnings)
