"""The modular conversion pipeline.

* ``Converter``  - one directed edge (``source -> target``) with typed options.
* ``Registry``   - the graph of all registered converters; plans the cheapest
                   chain of converters between two formats (Dijkstra).
* ``Plan``       - an ordered chain of converters (``docx -> pdf -> md``).
* ``run_plan``   - executes a plan, wiring each step's output to the next.

Adding a format or a new conversion engine means writing a ``Converter``
subclass and registering it; nothing else changes.
"""

from __future__ import annotations

import heapq
import itertools
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .config import Settings
from .errors import (
    ConversionFailedError,
    ConversionTimeoutError,
    DependencyMissingError,
    FileConvError,
    NoConversionPathError,
)
from .formats import FORMATS
from .options import Option

log = logging.getLogger(__name__)


class Context:
    """Per-step execution context handed to ``Converter.convert``."""

    def __init__(
        self,
        settings: Settings,
        scratch: Path,
        options: dict[str, Any],
        deadline: float | None = None,
        warnings: list[str] | None = None,
    ) -> None:
        self.settings = settings
        self.scratch = scratch
        self.options = options
        self.deadline = deadline
        self.warnings = warnings if warnings is not None else []

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def check(self) -> None:
        """Cooperative deadline check; call inside long loops."""
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise ConversionTimeoutError("The conversion exceeded its time limit.")

    def remaining(self, default: float = 600.0) -> float:
        if self.deadline is None:
            return default
        return max(1.0, self.deadline - time.monotonic())


class Converter(ABC):
    source: str
    target: str
    name: str = "converter"
    cost: int = 1  # relative cost used for path planning
    options: Sequence[Option] = ()
    requires: str | None = None  # external dependency label, e.g. "libreoffice"

    def available(self, settings: Settings) -> tuple[bool, str | None]:
        """Whether this converter can run here, and why not if it cannot."""
        return True, None

    @abstractmethod
    def convert(self, src: Path, dst: Path, ctx: Context) -> None:
        """Read ``src``, write ``dst``. Raise a ``FileConvError`` on failure."""

    @property
    def label(self) -> str:
        return f"{self.source}→{self.target} ({self.name})"


@dataclass(frozen=True)
class Plan:
    source: str
    target: str
    steps: tuple[Converter, ...]

    @property
    def direct(self) -> bool:
        return len(self.steps) == 1

    @property
    def cost(self) -> int:
        return sum(s.cost for s in self.steps)

    @property
    def via(self) -> list[str]:
        return [s.target for s in self.steps[:-1]]

    def labels(self) -> list[str]:
        return [s.label for s in self.steps]

    def option_specs(self) -> list[Sequence[Option]]:
        return [s.options for s in self.steps]

    def merged_options(self) -> list[Option]:
        seen: dict[str, Option] = {}
        for step in self.steps:
            for opt in step.options:
                seen.setdefault(opt.name, opt)
        return list(seen.values())


class Registry:
    def __init__(self) -> None:
        self._edges: dict[tuple[str, str], Converter] = {}

    # ------------------------------------------------------------------ build
    def register(self, converter: Converter) -> Converter:
        for fmt in (converter.source, converter.target):
            if fmt not in FORMATS:
                raise ValueError(f"Converter references unknown format {fmt!r}")
        key = (converter.source, converter.target)
        if key in self._edges:
            raise ValueError(f"Duplicate converter for {key[0]} -> {key[1]}")
        self._edges[key] = converter
        return converter

    def register_all(self, converters: Iterable[Converter]) -> None:
        for c in converters:
            self.register(c)

    # ------------------------------------------------------------------ query
    def converters(self) -> list[Converter]:
        return list(self._edges.values())

    def sources(self) -> list[str]:
        return sorted({s for s, _ in self._edges})

    def _adjacent(self, node: str) -> list[Converter]:
        return [c for (s, _), c in self._edges.items() if s == node]

    def _dijkstra(self, source: str, settings: Settings | None) -> dict[str, tuple[int, int, list[Converter]]]:
        counter = itertools.count()
        best: dict[str, tuple[int, int, list[Converter]]] = {source: (0, 0, [])}
        heap: list[tuple[int, int, int, str, list[Converter]]] = [(0, 0, next(counter), source, [])]
        done: set[str] = set()
        while heap:
            cost, hops, _, node, path = heapq.heappop(heap)
            if node in done:
                continue
            done.add(node)
            for conv in self._adjacent(node):
                if settings is not None and not conv.available(settings)[0]:
                    continue
                nxt = conv.target
                if nxt in done:
                    continue
                cand = (cost + conv.cost, hops + 1)
                if nxt not in best or cand < best[nxt][:2]:
                    best[nxt] = (cand[0], cand[1], path + [conv])
                    heapq.heappush(heap, (cand[0], cand[1], next(counter), nxt, path + [conv]))
        return best

    def plan(self, source: str, target: str, settings: Settings | None = None) -> Plan:
        """Cheapest runnable chain from ``source`` to ``target``."""
        if source == target:
            conv = self._edges.get((source, target))
            if conv is None:
                raise NoConversionPathError(
                    f"The input is already {source}; choose a different target format.",
                    details={"source": source, "target": target},
                )
            ok, reason = conv.available(settings) if settings is not None else (True, None)
            if not ok:
                raise DependencyMissingError(reason or "A required component is missing.")
            return Plan(source, target, (conv,))
        best = self._dijkstra(source, settings)
        if target in best and best[target][2]:
            return Plan(source, target, tuple(best[target][2]))
        # Distinguish "impossible" from "possible but a dependency is missing".
        if settings is not None:
            full = self._dijkstra(source, None)
            if target in full and full[target][2]:
                missing = []
                for conv in full[target][2]:
                    ok, reason = conv.available(settings)
                    if not ok:
                        missing.append(reason or conv.requires or conv.name)
                raise DependencyMissingError(
                    f"Converting {source} to {target} needs a component that is not installed: "
                    + "; ".join(missing),
                    details={"source": source, "target": target, "missing": missing},
                )
        reachable = sorted(t for t in self._dijkstra(source, None) if t != source)
        raise NoConversionPathError(
            f"No conversion from {source} to {target}."
            + (f" From {source} you can convert to: {', '.join(reachable)}." if reachable else ""),
            details={"source": source, "target": target, "supported_targets": reachable},
        )

    def reachable(self, source: str, settings: Settings | None = None) -> dict[str, Plan]:
        """All formats reachable from ``source`` (runnable ones only when settings given)."""
        best = self._dijkstra(source, settings)
        out = {t: Plan(source, t, tuple(v[2])) for t, v in best.items() if v[2]}
        if (source, source) in self._edges:
            out[source] = Plan(source, source, (self._edges[(source, source)],))
        return out

    def dependency_report(self, settings: Settings) -> dict[str, dict[str, Any]]:
        report: dict[str, dict[str, Any]] = {}
        for conv in self._edges.values():
            if not conv.requires:
                continue
            ok, reason = conv.available(settings)
            entry = report.setdefault(conv.requires, {"available": True, "detail": None})
            if not ok:
                entry["available"] = False
                entry["detail"] = reason
        return report


# ---------------------------------------------------------------------------
@dataclass
class PlanResult:
    output: Path
    warnings: list[str] = field(default_factory=list)


ProgressFn = Callable[[int, int, str], None]


def run_plan(
    plan: Plan,
    step_options: Sequence[dict[str, Any]],
    src: Path,
    out_path: Path,
    work_dir: Path,
    settings: Settings,
    *,
    deadline: float | None = None,
    progress: ProgressFn | None = None,
) -> PlanResult:
    """Execute every step of ``plan``; the last step writes ``out_path``."""
    warnings: list[str] = []
    if len(plan.steps) > 1:
        warnings.append(
            "Converted in several steps (" + " → ".join([plan.source, *plan.via, plan.target])
            + "); formatting fidelity may be reduced."
        )
    work_dir.mkdir(parents=True, exist_ok=True)
    current = src
    total = len(plan.steps)
    for index, (conv, opts) in enumerate(zip(plan.steps, step_options), start=1):
        is_last = index == total
        dst = out_path if is_last else work_dir / f"step{index}.{FORMATS[conv.target].ext}"
        if progress:
            progress(index, total, conv.label)
        scratch = work_dir / f"scratch{index}"
        scratch.mkdir(exist_ok=True)
        ctx = Context(settings, scratch, opts, deadline, warnings)
        ctx.check()
        try:
            conv.convert(current, dst, ctx)
        except (FileConvError, MemoryError):
            raise
        except OSError as exc:
            raise ConversionFailedError(f"Conversion step {conv.label} failed: {exc.strerror or exc}") from exc
        except Exception as exc:  # noqa: BLE001 - a converter bug must not crash the CLI or look like a server fault
            log.exception("Converter %s failed unexpectedly", conv.label)
            raise ConversionFailedError(
                f"Conversion step {conv.label} failed unexpectedly ({type(exc).__name__}).",
                details={"exception": type(exc).__name__},
            ) from exc
        if not dst.exists() or dst.stat().st_size == 0:
            raise ConversionFailedError(f"Conversion step {conv.label} produced no output.")
        current = dst
    return PlanResult(out_path, warnings)
