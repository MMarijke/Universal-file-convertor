"""Typed, self-describing converter options.

Each converter declares ``Option`` specs. The same specs drive validation of
API form fields / CLI ``-O key=value`` flags, defaults, the ``/v1/formats``
documentation endpoint, and the demo UI's dynamic option controls.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .errors import InvalidOptionError

_TRUE = {"1", "true", "yes", "on", "y", "t"}
_FALSE = {"0", "false", "no", "off", "n", "f"}


@dataclass(frozen=True)
class Option:
    name: str
    type: str  # "bool" | "int" | "float" | "str" | "choice"
    default: Any = None
    description: str = ""
    choices: tuple[str, ...] = ()
    min: float | None = None
    max: float | None = None
    secret: bool = False  # never echoed back in errors or API responses

    def _fail(self, raw: Any, expectation: str) -> InvalidOptionError:
        shown = "<hidden>" if self.secret else repr(raw)
        return InvalidOptionError(
            f"Option '{self.name}' must be {expectation}; got {shown}.",
            details={"option": self.name, "expected": expectation},
        )

    def coerce(self, raw: Any) -> Any:
        t = self.type
        if t == "bool":
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, str) and raw.strip().lower() in _TRUE:
                return True
            if isinstance(raw, str) and raw.strip().lower() in _FALSE:
                return False
            raise self._fail(raw, "a boolean (true/false)")
        if t in ("int", "float"):
            value: float
            if isinstance(raw, bool):
                raise self._fail(raw, f"a {t}")
            if isinstance(raw, (int, float)):
                value = raw
            elif isinstance(raw, str):
                try:
                    value = int(raw.strip()) if t == "int" else float(raw.strip())
                except ValueError:
                    raise self._fail(raw, f"a {t}") from None
            else:
                raise self._fail(raw, f"a {t}")
            if isinstance(value, float):
                if not math.isfinite(value):
                    raise self._fail(raw, f"a finite {t}")
                if t == "int":
                    if not value.is_integer():
                        raise self._fail(raw, "an integer")
                    value = int(value)
            if self.min is not None and value < self.min:
                raise self._fail(raw, f"a {t} >= {self.min:g}")
            if self.max is not None and value > self.max:
                raise self._fail(raw, f"a {t} <= {self.max:g}")
            return value
        if t == "str":
            if not isinstance(raw, str):
                raise self._fail(raw, "a string")
            return raw
        if t == "choice":
            if isinstance(raw, str) and raw.strip().lower() in self.choices:
                return raw.strip().lower()
            raise self._fail(raw, "one of: " + ", ".join(self.choices))
        raise AssertionError(f"unknown option type {t!r}")  # programming error

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "default": self.default,
            "description": self.description,
        }
        if self.choices:
            out["choices"] = list(self.choices)
        if self.min is not None:
            out["min"] = self.min
        if self.max is not None:
            out["max"] = self.max
        if self.secret:
            out["secret"] = True
        return out


def resolve_options(
    specs_per_step: Sequence[Sequence[Option]],
    provided: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Validate user-supplied options against every step of a plan.

    Returns one resolved ``{name: value}`` dict per step (defaults filled in).
    Unknown option names are rejected so typos never pass silently.
    """
    provided = dict(provided or {})
    for key in provided:
        if not isinstance(key, str):
            raise InvalidOptionError("Option names must be strings.")
    known = {o.name for specs in specs_per_step for o in specs}
    unknown = sorted(set(provided) - known)
    if unknown:
        raise InvalidOptionError(
            f"Unknown option(s) for this conversion: {', '.join(unknown)}."
            + (f" Available: {', '.join(sorted(known))}." if known else " This conversion has no options."),
            details={"unknown": unknown, "available": sorted(known)},
        )
    resolved: list[dict[str, Any]] = []
    for specs in specs_per_step:
        step: dict[str, Any] = {}
        for opt in specs:
            step[opt.name] = opt.coerce(provided[opt.name]) if opt.name in provided else opt.default
        resolved.append(step)
    return resolved
