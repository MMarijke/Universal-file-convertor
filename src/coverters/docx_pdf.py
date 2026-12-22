"""DOCX <-> PDF.

DOCX -> PDF : headless LibreOffice, run as an isolated subprocess with its own
              throw-away profile so concurrent conversions never share state.
PDF -> DOCX : pdf2docx (layout-aware reconstruction on top of PyMuPDF).
"""

from __future__ import annotations

import contextlib
import importlib.util
import logging
import os
import shutil
import signal
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from ..config import Settings
from ..errors import ConversionFailedError, ConversionTimeoutError, CorruptInputError, DependencyMissingError

from ..pipeline import Context, Converter
from ._pdf import PAGES_OPTION, PASSWORD_OPTION, open_pdf, parse_pages

log = logging.getLogger(__name__)

_MAC_SOFFICE = "/Applications/LibreOffice.app/Contents/MacOS/soffice"


@lru_cache(maxsize=8)
def _find_soffice(configured: str | None) -> str | None:
    candidates = [configured] if configured else []
    candidates += ["soffice", "libreoffice", _MAC_SOFFICE]
    for cand in candidates:
        found = shutil.which(cand) if cand else None
        if found:
            return found
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def find_soffice(settings: Settings) -> str | None:
    return _find_soffice(settings.soffice_path)


class DocxToPdf(Converter):
    source, target, name = "docx", "pdf", "LibreOffice"
    cost = 2
    requires = "libreoffice"
    options = ()

    def available(self, settings: Settings) -> tuple[bool, str | None]:
        if find_soffice(settings):
            return True, None
        return False, "LibreOffice ('soffice') was not found; install it or set FILECONV_SOFFICE_PATH"

    def convert(self, src: Path, dst: Path, ctx: Context) -> None:
        soffice = find_soffice(ctx.settings)
        if not soffice:
            raise DependencyMissingError(self.available(ctx.settings)[1] or "LibreOffice is missing")
        work = ctx.scratch
        inp = work / "input.docx"  # fixed ASCII name: avoids quoting / unicode surprises
        shutil.copyfile(src, inp)
        out_dir, profile, home = work / "out", work / "profile", work / "home"
        for d in (out_dir, home):
            d.mkdir(exist_ok=True)
        cmd = [
            soffice,
            f"-env:UserInstallation={profile.as_uri()}",
            "--headless", "--norestore", "--nolockcheck", "--nodefault", "--nofirststartwizard",
            "--convert-to", "pdf:writer_pdf_Export",
            "--outdir", str(out_dir),
            str(inp),
        ]
        env = {**os.environ, "HOME": str(home)}
        # Standalone (CLI / library): give LibreOffice its own process group so a timeout can kill
        # the whole tree. Inside a managed worker the worker is already the group leader and the
        # task manager kills the entire group, so LibreOffice must stay in it.
        own_group = os.name == "posix" and not os.environ.get("FILECONV_WORKER")
        proc = subprocess.Popen(
            cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=own_group,
        )
        try:
            _, err = proc.communicate(timeout=ctx.remaining())
        except subprocess.TimeoutExpired:
            self._kill(proc, own_group)
            raise ConversionTimeoutError("LibreOffice did not finish in time.") from None
        result = out_dir / "input.pdf"
        if proc.returncode != 0 or not result.exists():
            log.error("soffice failed (rc=%s): %s", proc.returncode, err.decode(errors="replace")[-2000:])
            raise ConversionFailedError(
                "LibreOffice could not convert this document. It may be corrupt, password-protected or use unsupported features."
            )
        shutil.move(str(result), dst)

    @staticmethod
    def _kill(proc: subprocess.Popen, own_group: bool) -> None:
        try:
            if own_group:
                os.killpg(proc.pid, signal.SIGKILL)  # soffice is a wrapper script: kill the whole group
            else:
                proc.kill()  # the worker's group is swept by the task manager
        except ProcessLookupError:
            pass
        with contextlib.suppress(Exception):
            proc.communicate(timeout=5)


@contextlib.contextmanager
def _quiet_fd2():
    """Silence native-level stderr (PyMuPDF prints a one-off 'fitz is deprecated' notice when pdf2docx imports it)."""
    try:
        saved = os.dup(2)
        null = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        yield
        return
    try:
        os.dup2(null, 2)
        yield
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        os.close(null)


class PdfToDocx(Converter):
    source, target, name = "pdf", "docx", "pdf2docx"
    cost = 3
    requires = "pdf2docx"
    options = (PASSWORD_OPTION, PAGES_OPTION)

    def available(self, settings: Settings) -> tuple[bool, str | None]:
        if importlib.util.find_spec("pdf2docx") is not None:
            return True, None
        return False, "the 'pdf2docx' Python package is not installed (pip install pdf2docx)"

    def convert(self, src: Path, dst: Path, ctx: Context) -> None:
        o = ctx.options
        doc = open_pdf(src, o["password"], ctx.settings)
        try:
            pages = parse_pages(o["pages"], doc.page_count)
            total = doc.page_count
        finally:
            doc.close()

        root = logging.getLogger()
        previous = root.level
        root.setLevel(logging.ERROR)  # pdf2docx logs routine progress and benign warnings
        cv = None
        try:
            with contextlib.redirect_stdout(sys.stderr), contextlib.redirect_stderr(open(os.devnull, "w")):
                with _quiet_fd2():
                    from pdf2docx import Converter as Pdf2Docx  # import prints a deprecation notice

                cv = Pdf2Docx(str(src), password=o["password"] or None)
                cv.convert(str(dst), pages=None if len(pages) == total else pages)
        except Exception as exc:
            log.exception("pdf2docx failed")
            raise ConversionFailedError(
                "The PDF could not be converted to DOCX (it may be damaged or use unsupported structures)."
            ) from exc
        finally:
            root.setLevel(previous)
            if cv is not None:
                with contextlib.suppress(Exception):
                    cv.close()
        if not dst.exists():
            raise CorruptInputError("The PDF produced no convertible content.")
