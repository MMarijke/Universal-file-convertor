"""Runtime settings, loaded from ``FILECONV_*`` environment variables."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping


def _default_concurrency() -> int:
    return max(1, min(4, os.cpu_count() or 1))


@dataclass(frozen=True)
class Settings:
    # --- limits ---
    max_upload_mb: int = 50
    max_pdf_pages: int = 1000
    max_image_pixels: int = 100_000_000
    max_image_frames: int = 300
    max_zip_uncompressed_mb: int = 300
    # --- task handling ---
    max_concurrency: int = field(default_factory=_default_concurrency)
    max_pending_tasks: int = 100
    task_ttl_seconds: int = 3600
    conversion_timeout_seconds: int = 180
    worker_memory_limit_mb: int = 0  # 0 = unlimited (RLIMIT_AS, POSIX only)
    # --- environment ---
    work_dir: str | None = None
    soffice_path: str | None = None
    # --- API ---
    api_key: str | None = None
    cors_origins: tuple[str, ...] = ()

    # ------------------------------------------------------------------
    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def max_zip_uncompressed_bytes(self) -> int:
        return self.max_zip_uncompressed_mb * 1024 * 1024

    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ
        kwargs: dict[str, Any] = {}
        minimums = {
            "max_upload_mb": 1,
            "max_pdf_pages": 1,
            "max_image_pixels": 1_000,
            "max_image_frames": 1,
            "max_zip_uncompressed_mb": 1,
            "max_concurrency": 1,
            "max_pending_tasks": 1,
            "task_ttl_seconds": 10,
            "conversion_timeout_seconds": 1,
            "worker_memory_limit_mb": 0,
        }
        for name, minimum in minimums.items():
            raw = env.get(f"FILECONV_{name.upper()}")
            if raw is None or raw == "":
                continue
            try:
                value = int(raw)
            except ValueError:
                raise ValueError(f"FILECONV_{name.upper()} must be an integer, got {raw!r}") from None
            if value < minimum:
                raise ValueError(f"FILECONV_{name.upper()} must be >= {minimum}, got {value}")
            kwargs[name] = value
        for name in ("work_dir", "soffice_path", "api_key"):
            raw = env.get(f"FILECONV_{name.upper()}")
            if raw:
                kwargs[name] = raw
        origins = env.get("FILECONV_CORS_ORIGINS", "")
        if origins.strip():
            kwargs["cors_origins"] = tuple(o.strip() for o in origins.split(",") if o.strip())
        return cls(**kwargs)

    # --- (de)serialisation, used to hand limits to the worker process ---
    def to_json(self) -> str:
        data = asdict(self)
        data["cors_origins"] = list(self.cors_origins)
        data["api_key"] = None  # workers never need the credential
        return json.dumps(data)

    @classmethod
    def from_json(cls, raw: str) -> "Settings":
        data = json.loads(raw)
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in data.items() if k in known}
        if "cors_origins" in data:
            data["cors_origins"] = tuple(data["cors_origins"])
        return cls(**data)

    def base_work_dir(self) -> Path | None:
        return Path(self.work_dir).expanduser() if self.work_dir else None
