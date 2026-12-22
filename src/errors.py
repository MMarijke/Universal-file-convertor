"""Exception hierarchy.

Every error carries a stable, machine-readable ``code`` and the HTTP status the
API maps it to. Messages are written for end users; ``details`` holds
structured context (never stack traces or server paths).
"""

from __future__ import annotations

from typing import Any


class FileConvError(Exception):
    code = "internal_error"
    http_status = 500

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


# --- Request / input validation (the caller can fix these) -------------------
class ValidationError(FileConvError):
    code = "validation_error"
    http_status = 422


class UnsupportedFormatError(ValidationError):
    code = "unsupported_format"
    http_status = 415


class FormatMismatchError(ValidationError):
    code = "format_mismatch"


class NoConversionPathError(ValidationError):
    code = "no_conversion_path"


class InvalidOptionError(ValidationError):
    code = "invalid_option"


class FileTooLargeError(ValidationError):
    code = "file_too_large"
    http_status = 413


class EmptyFileError(ValidationError):
    code = "empty_file"


class CorruptInputError(ValidationError):
    """The file looked right at upload time but its content cannot be converted."""

    code = "invalid_input"


class NoExtractableTextError(CorruptInputError):
    code = "no_extractable_text"


class PasswordRequiredError(CorruptInputError):
    code = "password_required"


# --- Server-side / environment ----------------------------------------------
class DependencyMissingError(FileConvError):
    code = "dependency_missing"
    http_status = 501


class ConversionFailedError(FileConvError):
    code = "conversion_failed"
    http_status = 500


class ConversionTimeoutError(FileConvError):
    code = "timeout"
    http_status = 504


class ConversionCancelledError(FileConvError):
    code = "cancelled"
    http_status = 409


# --- API / task management ---------------------------------------------------
class QueueFullError(FileConvError):
    code = "queue_full"
    http_status = 429


class TaskNotFoundError(FileConvError):
    code = "task_not_found"
    http_status = 404


class TaskNotReadyError(FileConvError):
    code = "task_not_ready"
    http_status = 409


class UnauthorizedError(FileConvError):
    code = "unauthorized"
    http_status = 401
