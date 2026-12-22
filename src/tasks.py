"""Async task management.

Each submitted conversion becomes a ``Task``. Validation happens synchronously
at submit time (so bad requests fail fast with a 4xx); the conversion itself
runs later in an isolated worker process, at most ``max_concurrency`` at once.

State is held in memory and files on local disk, so run a single server
process (see README for scaling notes).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from .config import Settings
from .core import Job, prepare_job
from .errors import (
    FileConvError,
    QueueFullError,
    TaskNotFoundError,
)
from .pipeline import Registry

log = logging.getLogger(__name__)

_WORKER_GRACE_SECONDS = 5
_MAX_EVENT_BYTES = 1 << 20
_STORED_PER_PENDING = 4  # finished results kept = max_pending_tasks x this (older ones are evicted early)


class TaskState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def finished(self) -> bool:
        return self in (TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED)


@dataclass
class TaskResult:
    path: Path
    filename: str
    media_type: str
    size: int


@dataclass(eq=False)
class Task:
    id: str
    filename: str
    source: str
    target: str
    steps: list[str]
    dir: Path
    state: TaskState = TaskState.QUEUED
    step: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    warnings: list[str] = field(default_factory=list)
    error: dict[str, Any] | None = None
    result: TaskResult | None = None
    cancel_requested: bool = False
    _proc: asyncio.subprocess.Process | None = None
    _runner: asyncio.Task[None] | None = None

    @property
    def percent(self) -> int:
        if self.state is TaskState.SUCCEEDED:
            return 100
        if self.state is TaskState.RUNNING and self.steps:
            return int(max(self.step - 1, 0) / len(self.steps) * 100)
        return 0


class TaskManager:
    def __init__(self, settings: Settings, registry: Registry) -> None:
        self.settings = settings
        self.registry = registry
        self._tasks: dict[str, Task] = {}
        self._reserved: set[str] = set()
        self._sem: asyncio.Semaphore | None = None
        self._base: Path | None = None
        self._owns_base = False
        self._janitor: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self._sem = asyncio.Semaphore(self.settings.max_concurrency)
        configured = self.settings.base_work_dir()
        if configured:
            self._base = configured / "tasks"
            self._base.mkdir(parents=True, exist_ok=True)
            for stale in self._base.glob("task-*"):  # leftovers from a previous crash
                shutil.rmtree(stale, ignore_errors=True)
        else:
            self._base = Path(tempfile.mkdtemp(prefix="fileconv-"))
            self._owns_base = True
        self._janitor = asyncio.create_task(self._janitor_loop())

    async def stop(self) -> None:
        if self._janitor:
            self._janitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._janitor
        runners = []
        for task in self._tasks.values():
            self._kill(task)
            if task._runner and not task._runner.done():
                task._runner.cancel()
                runners.append(task._runner)
        if runners:
            await asyncio.gather(*runners, return_exceptions=True)
        if self._base:
            if self._owns_base:
                shutil.rmtree(self._base, ignore_errors=True)
            else:
                for task in self._tasks.values():
                    shutil.rmtree(task.dir, ignore_errors=True)
        self._tasks.clear()

    # ------------------------------------------------------------------ admission
    def active_count(self) -> int:
        return len(self._reserved) + sum(1 for t in self._tasks.values() if not t.state.finished)

    def stats(self) -> dict[str, int]:
        return {
            "queued": sum(1 for t in self._tasks.values() if t.state is TaskState.QUEUED),
            "running": sum(1 for t in self._tasks.values() if t.state is TaskState.RUNNING),
            "stored": len(self._tasks),
            "max_concurrency": self.settings.max_concurrency,
        }

    def reserve(self) -> tuple[str, Path]:
        """Claim a queue slot and a private directory for an incoming upload."""
        if self.active_count() >= self.settings.max_pending_tasks:
            raise QueueFullError(
                "The server is busy; too many conversions are pending. Try again shortly.",
                details={"retry_after": 5},
            )
        assert self._base is not None, "TaskManager.start() has not run"
        self._evict_finished(keep=self.settings.max_pending_tasks * _STORED_PER_PENDING - 1)
        task_id = uuid.uuid4().hex
        task_dir = self._base / f"task-{task_id}"
        (task_dir / "in").mkdir(parents=True)
        self._reserved.add(task_id)
        return task_id, task_dir

    def _evict_finished(self, keep: int) -> None:
        """Bound disk use: when too many results are stored, drop the oldest finished ones early."""
        excess = len(self._tasks) - keep
        if excess <= 0:
            return
        finished = sorted((t for t in self._tasks.values() if t.state.finished), key=lambda t: t.finished_at or 0)
        for task in finished[:excess]:
            self._tasks.pop(task.id, None)
            shutil.rmtree(task.dir, ignore_errors=True)

    def discard(self, task_id: str, task_dir: Path) -> None:
        self._reserved.discard(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)

    # ------------------------------------------------------------------ submit
    async def submit(
        self,
        task_id: str,
        task_dir: Path,
        input_path: Path,
        filename: str,
        target: str,
        source: str | None,
        options: Mapping[str, Any] | None,
    ) -> Task:
        try:
            job: Job = await asyncio.to_thread(
                prepare_job, input_path, filename, target,
                settings=self.settings, registry=self.registry, source=source, options=options,
            )
        except BaseException:
            self.discard(task_id, task_dir)
            raise
        task = Task(
            id=task_id,
            filename=filename,
            source=job.source.id,
            target=job.target.id,
            steps=job.plan.labels(),
            dir=task_dir,
            warnings=list(job.warnings),
        )
        self._reserved.discard(task_id)
        self._tasks[task_id] = task
        task._runner = asyncio.create_task(self._run(task, job, dict(options or {})))
        return task

    # ------------------------------------------------------------------ queries / control
    def get(self, task_id: str) -> Task:
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFoundError("No such task (it may have expired).", details={"task_id": task_id})
        return task

    async def cancel(self, task_id: str) -> Task:
        task = self.get(task_id)
        if task.state.finished:
            return task
        task.cancel_requested = True
        if task.state is TaskState.QUEUED:
            task.state = TaskState.CANCELLED
            task.finished_at = time.time()
            if task._runner:
                task._runner.cancel()
        else:
            self._kill(task)
        return task

    async def delete(self, task_id: str) -> None:
        task = self.get(task_id)
        if not task.state.finished:
            await self.cancel(task_id)
            if task._runner:
                await asyncio.gather(task._runner, return_exceptions=True)
        self._tasks.pop(task_id, None)
        await asyncio.to_thread(shutil.rmtree, task.dir, True)

    # ------------------------------------------------------------------ execution
    async def _run(self, task: Task, job: Job, raw_options: dict[str, Any]) -> None:
        assert self._sem is not None
        try:
            async with self._sem:
                if task.cancel_requested:
                    return
                task.state = TaskState.RUNNING
                task.started_at = time.time()
                task.step = 1
                await self._run_worker(task, job, raw_options)
        except asyncio.CancelledError:
            self._kill(task)
            if not task.state.finished:
                task.state = TaskState.CANCELLED
            raise
        except Exception:  # noqa: BLE001
            log.exception("Task %s failed unexpectedly", task.id)
            self._kill(task)  # never leave a worker running without a supervisor
            if task._proc is not None:
                self._sweep(task._proc.pid)
            task.state = TaskState.FAILED
            task.error = {"code": "internal_error", "message": "An unexpected server error occurred.", "details": {}}
        finally:
            if task.finished_at is None:
                task.finished_at = time.time()
            if not task.state.finished:
                task.state = TaskState.FAILED
                task.error = task.error or {"code": "internal_error", "message": "The task ended unexpectedly.", "details": {}}
            # inputs and scratch space are no longer needed once the task has ended
            for name in ("in", "work"):
                shutil.rmtree(task.dir / name, ignore_errors=True)

    async def _run_worker(self, task: Task, job: Job, raw_options: dict[str, Any]) -> None:
        timeout = self.settings.conversion_timeout_seconds
        spec = {
            "input": str(job.input_path),
            "filename": job.filename,
            "source": job.source.id,
            "target": job.target.id,
            "options": raw_options,
            "out_dir": str(task.dir / "out"),
            "work_dir": str(task.dir / "work"),
            "settings": self.settings.to_json(),
            "timeout": timeout,
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "fileconv.worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(os.name == "posix"),  # worker leads its own process group; children stay in it
            env={**os.environ, "FILECONV_WORKER": "1"},
            limit=1 << 20,
        )
        task._proc = proc
        if task.cancel_requested:  # cancelled between acquiring a slot and spawning
            self._kill(task)
        assert proc.stdin and proc.stdout and proc.stderr
        try:
            proc.stdin.write(json.dumps(spec).encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the worker died before reading its job; the exit status below explains why

        stderr_tail: deque[str] = deque(maxlen=40)
        final: dict[str, Any] | None = None

        async def read_events() -> None:
            nonlocal final
            buffer = b""
            while chunk := await proc.stdout.read(65536):  # type: ignore[union-attr]
                buffer += chunk
                *lines, buffer = buffer.split(b"\n")
                if len(buffer) > _MAX_EVENT_BYTES:
                    buffer = b""  # a runaway line without newline; the protocol never produces one
                for raw in lines:
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    kind = event.get("event")
                    if kind == "progress":
                        with contextlib.suppress(TypeError, ValueError):
                            task.step = int(event.get("step", task.step))
                    elif kind in ("done", "error"):
                        final = event

        async def drain_stderr() -> None:
            # Read raw chunks so an enormous line without a newline cannot overflow the stream buffer.
            tail = b""
            while chunk := await proc.stderr.read(65536):  # type: ignore[union-attr]
                tail = (tail + chunk)[-8192:]
                stderr_tail.clear()
                stderr_tail.extend(tail.decode(errors="replace").splitlines()[-40:])

        try:
            await asyncio.wait_for(asyncio.gather(read_events(), drain_stderr()), timeout + _WORKER_GRACE_SECONDS)
        except asyncio.TimeoutError:
            self._kill(task)
            await proc.wait()
            task.state = TaskState.FAILED
            task.error = {
                "code": "timeout",
                "message": f"The conversion exceeded the {timeout}s time limit and was stopped.",
                "details": {"limit_seconds": timeout},
            }
            return
        code = await proc.wait()
        self._sweep(proc.pid)  # anything the worker left behind (e.g. LibreOffice) dies with its group
        task.finished_at = time.time()

        if task.cancel_requested:
            task.state = TaskState.CANCELLED
            return
        if final and final.get("event") == "done":
            out = Path(final["output"])
            try:
                inside = out.resolve().is_relative_to((task.dir / "out").resolve())
            except OSError:
                inside = False
            if not inside or not out.is_file():
                raise RuntimeError("worker reported an output path outside the task directory")
            task.result = TaskResult(out, final["filename"], final["media_type"], int(final["size"]))
            for w in final.get("warnings", []):
                if w not in task.warnings:
                    task.warnings.append(w)
            task.state = TaskState.SUCCEEDED
            return
        if final and final.get("event") == "error":
            task.state = TaskState.FAILED
            task.error = {k: final.get(k) for k in ("code", "message")} | {"details": final.get("details") or {}}
            return
        # No verdict from the worker: it crashed or was killed.
        log.error("Worker for task %s exited with %s; stderr tail:\n%s", task.id, code, "\n".join(stderr_tail))
        reason = f"signal {-code}" if code < 0 else f"exit code {code}"
        task.state = TaskState.FAILED
        task.error = {
            "code": "worker_crashed",
            "message": "The conversion process terminated unexpectedly. The file may be malformed or too demanding to process.",
            "details": {"exit": reason},
        }

    @staticmethod
    def _sweep(pgid: int) -> None:
        if os.name != "posix":
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)

    @staticmethod
    def _kill(task: Task) -> None:
        proc = task._proc
        if proc is None or proc.returncode is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        except PermissionError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    # ------------------------------------------------------------------ housekeeping
    async def _janitor_loop(self) -> None:
        interval = max(5.0, min(60.0, self.settings.task_ttl_seconds / 4))
        while True:
            await asyncio.sleep(interval)
            cutoff = time.time() - self.settings.task_ttl_seconds
            for task in list(self._tasks.values()):
                if task.finished_at and task.finished_at < cutoff:
                    try:
                        await self.delete(task.id)
                    except FileConvError:
                        pass
                    except Exception:  # noqa: BLE001 - one bad task must not stop the cleanup loop
                        log.exception("Could not clean up task %s", task.id)
