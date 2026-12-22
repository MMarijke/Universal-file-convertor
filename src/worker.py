"""Isolated conversion worker.

The API server runs every conversion in a child process (``python -m
fileconv.worker``) rather than a thread. Parsing untrusted PDFs, images and
Office files happens in native code; a crash, runaway allocation or hang there
must not be able to take the web server down, and a stuck job must be
killable. The protocol is deliberately tiny:

* stdin  : one JSON job spec
* stdout : JSON lines - ``progress`` events, then exactly one ``done`` or ``error``
* stderr : free-form diagnostics (captured by the parent, never shown to clients)
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path


def _apply_memory_limit(megabytes: int) -> None:
    if megabytes <= 0:
        return
    try:
        import resource

        limit = megabytes * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ImportError, ValueError, OSError):
        pass  # not supported on this platform; the parent's timeout is still enforced


def main() -> int:
    spec = json.loads(sys.stdin.read())

    # Keep the protocol channel clean: whatever libraries print goes to stderr.
    proto = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    def emit(**event: object) -> None:
        proto.write(json.dumps(event, ensure_ascii=False) + "\n")
        proto.flush()

    from .config import Settings
    from .core import execute_job, prepare_job
    from .errors import FileConvError

    settings = Settings.from_json(spec["settings"])
    _apply_memory_limit(settings.worker_memory_limit_mb)
    try:
        job = prepare_job(
            Path(spec["input"]),
            spec["filename"],
            spec["target"],
            settings=settings,
            source=spec.get("source"),
            options=spec.get("options") or {},
        )
        result = execute_job(
            job,
            Path(spec["out_dir"]),
            Path(spec["work_dir"]),
            settings,
            deadline=time.monotonic() + float(spec["timeout"]),
            progress=lambda i, n, label: emit(event="progress", step=i, steps=n, converter=label),
        )
        emit(
            event="done",
            output=str(result.path),
            filename=result.filename,
            media_type=result.media_type,
            size=result.path.stat().st_size,
            warnings=result.warnings,
        )
        return 0
    except FileConvError as exc:
        emit(event="error", **exc.to_dict())
        return 1
    except MemoryError:
        emit(event="error", code="out_of_memory", message="The conversion ran out of memory; the file is too complex.", details={})
        return 1
    except BaseException as exc:  # noqa: BLE001 - last line of defence; details go to stderr only
        traceback.print_exc()
        emit(
            event="error",
            code="internal_error",
            message="An unexpected error occurred during conversion.",
            details={"exception": type(exc).__name__},
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
