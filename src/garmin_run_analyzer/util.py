from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from errno import errorcode
from pathlib import Path

from .config import AppError

ENRICHMENT_REQUEST = ".enrichment-request"
ENRICHMENT_CLAIM = ".enrichment-request.processing"
COACHING_REQUEST_PREFIX = ".coaching-request-"


def coaching_request_files(data: Path) -> Iterator[tuple[int, Path]]:
    for path in data.glob(f"{COACHING_REQUEST_PREFIX}*"):
        suffix = path.name.removeprefix(COACHING_REQUEST_PREFIX)
        if suffix.isascii() and suffix.isdecimal() and len(suffix) <= 19:
            activity_id = int(suffix)
            if 0 < activity_id < 2**63:
                yield activity_id, path


def operational_error_code(error: Exception) -> str:
    if isinstance(error, AppError):
        return error.code
    sqlite_code = getattr(error, "sqlite_errorname", None)
    if sqlite_code:
        return str(sqlite_code)
    if isinstance(error, OSError) and error.errno is not None:
        return errorcode.get(error.errno, type(error).__name__)
    return type(error).__name__


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_time(value: object) -> datetime:
    if not isinstance(value, str) or len(value) > 40 or len(value) < 19:
        raise AppError("invalid_activity_start")
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise AppError("invalid_activity_start") from None
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)


def compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def atomic_write(path: Path, content: str) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def process_lock(path: Path, *, busy_code: str = "worker_lock_busy") -> Iterator[None]:
    with path.open("a+b") as handle:
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AppError(busy_code) from None
        yield
