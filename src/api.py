"""FastAPI application: async conversion tasks over HTTP, plus the demo UI."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, FastAPI, File, Form, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .config import Settings
from .core import conversion_table, default_registry
from .errors import (
    FileConvError,
    FileTooLargeError,
    InvalidOptionError,
    TaskNotReadyError,
    UnauthorizedError,
)
from .formats import FORMATS, sanitize_filename
from .pipeline import Registry
from .tasks import Task, TaskManager, TaskState

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
_MULTIPART_OVERHEAD = 1024 * 1024  # headroom for form fields and multipart framing


# --------------------------------------------------------------------------- models
class ErrorBody(BaseModel):
    code: str = Field(examples=["unsupported_format"])
    message: str
    details: dict[str, Any] = {}


class ErrorResponse(BaseModel):
    error: ErrorBody


class Progress(BaseModel):
    step: int
    steps: int
    percent: int


class ResultInfo(BaseModel):
    filename: str
    media_type: str
    size: int
    url: str


class TaskModel(BaseModel):
    id: str
    state: str = Field(description="queued | running | succeeded | failed | cancelled")
    filename: str
    source: str
    target: str
    steps: list[str] = Field(description="The converters that will run, in order.")
    progress: Progress
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    warnings: list[str] = []
    error: ErrorBody | None = None
    result: ResultInfo | None = None


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds") if ts else None


def task_to_model(task: Task) -> TaskModel:
    return TaskModel(
        id=task.id,
        state=task.state.value,
        filename=task.filename,
        source=task.source,
        target=task.target,
        steps=task.steps,
        progress=Progress(step=task.step, steps=len(task.steps), percent=task.percent),
        created_at=_iso(task.created_at) or "",
        started_at=_iso(task.started_at),
        finished_at=_iso(task.finished_at),
        warnings=task.warnings,
        error=ErrorBody(**task.error) if task.error else None,
        result=ResultInfo(
            filename=task.result.filename,
            media_type=task.result.media_type,
            size=task.result.size,
            url=f"/v1/tasks/{task.id}/result",
        )
        if task.result
        else None,
    )


# --------------------------------------------------------------------------- middleware
class BodyLimitMiddleware:
    """Reject oversized uploads while they stream in, before they are spooled to disk.

    It sits outside FastAPI's exception handling, so it writes the JSON 413 itself.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _error(self) -> FileTooLargeError:
        mb = self.max_bytes // (1024 * 1024)
        return FileTooLargeError(f"The upload is larger than the {mb} MB limit.", details={"limit_mb": mb})

    @staticmethod
    async def _respond(send: Send, exc: FileTooLargeError) -> None:
        body = json.dumps({"error": exc.to_dict()}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": exc.http_status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or not scope["path"].startswith("/v1/tasks"):
            await self.app(scope, receive, send)
            return
        limit = self.max_bytes + _MULTIPART_OVERHEAD
        declared = dict(scope["headers"]).get(b"content-length")
        try:
            if declared is not None and int(declared) > limit:
                await self._respond(send, self._error())
                return
        except ValueError:
            pass  # malformed header: the streaming check below still applies
        received = 0
        exceeded = False
        started = False
        suppress = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise self._error()  # stops body parsing; the app may turn this into a generic 400
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started, suppress
            if suppress:
                return
            if message["type"] == "http.response.start":
                if exceeded and not started:
                    # Whatever the app made of the aborted body, the real reason is the size limit.
                    suppress = started = True
                    await self._respond(send, self._error())
                    return
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except FileTooLargeError as exc:
            if not started:
                await self._respond(send, exc)
            elif not suppress:
                raise


def _security_headers(app: FastAPI) -> None:
    csp = (
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )

    @app.middleware("http")
    async def add_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith("/v1/"):
            response.headers.setdefault("Cache-Control", "no-store")
        elif response.headers.get("content-type", "").startswith("text/html"):
            response.headers.setdefault("Content-Security-Policy", csp)
        return response


# --------------------------------------------------------------------------- app factory
def create_app(settings: Settings | None = None, registry: Registry | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    registry = registry or default_registry()
    manager = TaskManager(settings, registry)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await manager.start()
        try:
            yield
        finally:
            await manager.stop()

    app = FastAPI(
        title="fileconv",
        version=__version__,
        summary="Local-only universal file conversion API",
        description=(
            "Upload a file, receive a task id, poll the task, download the result. "
            "All processing happens on this server; nothing is sent to third parties."
        ),
        lifespan=lifespan,
    )
    app.state.manager = manager
    app.state.settings = settings
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_upload_bytes)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["*"],
            expose_headers=["Content-Disposition", "Location", "Retry-After"],
        )
    _security_headers(app)

    # ------------------------------------------------------------------ error handling
    @app.exception_handler(FileConvError)
    async def conv_error_handler(_: Request, exc: FileConvError) -> JSONResponse:
        headers = {"Retry-After": str(exc.details.get("retry_after", 5))} if exc.http_status == 429 else None
        return JSONResponse({"error": exc.to_dict()}, status_code=exc.http_status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        problems = [
            {"field": ".".join(str(p) for p in e["loc"] if p != "body"), "problem": e["msg"]} for e in exc.errors()
        ]
        summary = "; ".join(f"{p['field']}: {p['problem']}" for p in problems) or "Invalid request."
        return JSONResponse(
            {"error": {"code": "invalid_request", "message": summary, "details": {"errors": problems}}},
            status_code=422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return JSONResponse(
            {"error": {"code": code, "message": str(exc.detail), "details": {}}},
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    # ------------------------------------------------------------------ auth
    async def require_key(request: Request) -> None:
        if not settings.api_key:
            return
        supplied = request.headers.get("x-api-key") or ""
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = supplied or auth[7:].strip()
        if not secrets.compare_digest(supplied.encode(), settings.api_key.encode()):
            raise UnauthorizedError("A valid API key is required (X-API-Key header).")

    errors: dict[int | str, dict[str, Any]] = {
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        415: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    }
    v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_key)], responses=errors)

    # ------------------------------------------------------------------ meta endpoints
    @app.get("/v1/health", tags=["meta"], summary="Liveness and dependency status")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "auth_required": bool(settings.api_key),
            "max_upload_mb": settings.max_upload_mb,
            "dependencies": registry.dependency_report(settings),
            "queue": manager.stats(),
        }

    formats_cache: dict[str, Any] = {}

    @v1.get("/formats", tags=["meta"], summary="Supported formats, conversions and their options")
    async def formats() -> dict[str, Any]:
        if not formats_cache:
            formats_cache["data"] = {
                "formats": [
                    {
                        "id": f.id,
                        "label": f.label,
                        "category": f.category,
                        "extensions": list(f.extensions),
                        "media_type": f.media_type,
                    }
                    for f in FORMATS.values()
                ],
                "conversions": conversion_table(registry, settings),
            }
        return formats_cache["data"]

    # ------------------------------------------------------------------ tasks
    async def save_upload(upload: UploadFile, dest: Path, max_bytes: int) -> int:
        def copy() -> int:
            written = 0
            with dest.open("wb") as out:
                while chunk := upload.file.read(1024 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        raise FileTooLargeError(
                            f"The file is larger than the {settings.max_upload_mb} MB limit.",
                            details={"limit_mb": settings.max_upload_mb},
                        )
                    out.write(chunk)
            return written

        try:
            return await asyncio.to_thread(copy)
        finally:
            await upload.close()

    def parse_options(raw: str | None) -> dict[str, Any]:
        if raw is None or not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise InvalidOptionError("The 'options' field must be a JSON object, e.g. {\"quality\": 80}.") from None
        if not isinstance(parsed, dict):
            raise InvalidOptionError("The 'options' field must be a JSON object, e.g. {\"quality\": 80}.")
        return parsed

    @v1.post(
        "/tasks",
        status_code=202,
        response_model=TaskModel,
        tags=["tasks"],
        summary="Upload a file and start a conversion",
        description=(
            "Validates the file, format pair and options immediately (errors come back as 4xx) "
            "and then converts asynchronously. Poll `GET /v1/tasks/{id}` until `state` is "
            "`succeeded` or `failed`."
        ),
    )
    async def create_task(
        response: Response,
        file: UploadFile = File(..., description="The file to convert."),
        target: str = Form(..., description="Target format id or extension, e.g. `pdf`, `json`, `webp`."),
        source: str | None = Form(None, description="Override source-format detection."),
        options: str | None = Form(None, description='JSON object of converter options, e.g. `{"quality": 80}`.'),
    ) -> TaskModel:
        parsed_options = parse_options(options)
        task_id, task_dir = manager.reserve()
        try:
            filename = sanitize_filename(file.filename or "", default="upload")
            input_path = task_dir / "in" / filename
            await save_upload(file, input_path, settings.max_upload_bytes)
            task = await manager.submit(task_id, task_dir, input_path, filename, target, source, parsed_options)
        except BaseException:
            manager.discard(task_id, task_dir)  # no-op if submit already cleaned up
            raise
        response.headers["Location"] = f"/v1/tasks/{task.id}"
        return task_to_model(task)

    @v1.get("/tasks/{task_id}", response_model=TaskModel, tags=["tasks"], summary="Task status")
    async def get_task(task_id: str) -> TaskModel:
        return task_to_model(manager.get(task_id))

    @v1.get(
        "/tasks/{task_id}/result",
        tags=["tasks"],
        summary="Download the converted file",
        response_class=FileResponse,
        responses={409: {"model": ErrorResponse, "description": "Task has not succeeded (yet)."}},
    )
    async def get_result(task_id: str) -> FileResponse:
        task = manager.get(task_id)
        if task.state is not TaskState.SUCCEEDED or task.result is None:
            raise TaskNotReadyError(
                f"The task is {task.state.value}; there is no result to download.",
                details={"state": task.state.value, "error": task.error},
            )
        return FileResponse(
            task.result.path,
            media_type=task.result.media_type,
            filename=task.result.filename,  # served as an attachment, never rendered inline
        )

    @v1.delete("/tasks/{task_id}", status_code=204, tags=["tasks"], summary="Cancel (if running) and delete a task")
    async def delete_task(task_id: str) -> Response:
        await manager.delete(task_id)
        return Response(status_code=204)

    app.include_router(v1)

    # ------------------------------------------------------------------ demo UI
    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
