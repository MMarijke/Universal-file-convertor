"""fileconv - local-only universal file conversion."""

from __future__ import annotations

__version__ = "1.0.0"

from .config import Settings
from .core import convert_file, default_registry, prepare_job
from .errors import FileConvError

__all__ = ["Settings", "FileConvError", "convert_file", "default_registry", "prepare_job", "__version__"]
