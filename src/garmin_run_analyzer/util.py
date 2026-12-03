from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from errno import errorcode
from pathlib import Path

from .config import AppError

ENRICHMENT_REQUEST = ".enrichment-request"
ENRICHMENT_CLAIM = ".enrichment-request.processing"
SYNC_REQUEST = ".sync-request"
SYNC_CLAIM = ".sync-request.processing"
ARCHIVE_REQUEST = ".archive-request"
RUN_RETRY_PREFIX = ".run-retry-"
TRAINING_REQUEST_PREFIX = ".training-request-"
ZONE_REQUEST_PREFIX = ".zone-request-"
HISTORY_WINDOWS = (42, 90, 180, 365)
HEALTH_WINDOWS = (7, 14, 28, 90)
RECENT_HEALTH_DAYS = 7


def history_request_path(data: Path, days: int) -> Path:
    return data / f".history-request-{days}"


def history_requests(data: Path) -> list[int]:
    return [days for days in HISTORY_WINDOWS if history_request_path(data, days).is_file()]


def health_request_path(data: Path, day: date, days: int) -> Path:
    return data / f".health-request-{day.isoformat()}-{days}"


def next_health_request(data: Path) -> tuple[Path, date, int] | None:
    for path in sorted(data.glob(".health-request-*")):
        match = re.fullmatch(
            r"\.health-request-([0-9]{4}-[0-9]{2}-[0-9]{2})-([0-9]{1,2})", path.name
        )
        if match and 1 <= int(match[2]) <= max(HEALTH_WINDOWS) and path.is_file():
            try:
                return path, date.fromisoformat(match[1]), int(match[2])
            except ValueError:
                continue
    return None


def run_retry_path(data: Path, activity_id: int) -> Path:
    return data / f"{RUN_RETRY_PREFIX}{activity_id}"


def run_retry_requests(data: Path) -> Iterator[tuple[int, Path]]:
    yield from activity_requests(data, RUN_RETRY_PREFIX)


def training_request_path(data: Path, activity_id: int) -> Path:
    return data / f"{TRAINING_REQUEST_PREFIX}{activity_id}"


def zone_request_path(data: Path, activity_id: int) -> Path:
    return data / f"{ZONE_REQUEST_PREFIX}{activity_id}"


def activity_requests(data: Path, prefix: str) -> Iterator[tuple[int, Path]]:
    for path in sorted(data.glob(f"{prefix}*")):
        suffix = path.name.removeprefix(prefix)
        if re.fullmatch(r"[1-9][0-9]{0,18}", suffix) and (activity_id := int(suffix)) < 2**63:
            yield activity_id, path


def next_training_request(data: Path) -> tuple[int, Path] | None:
    return next(activity_requests(data, TRAINING_REQUEST_PREFIX), None)


def next_zone_request(data: Path) -> tuple[int, Path] | None:
    return next(activity_requests(data, ZONE_REQUEST_PREFIX), None)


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


def iso_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat()


def calendar_period_start(day: date, period: str) -> date:
    if period == "month":
        return day.replace(day=1)
    if period == "week":
        return day - timedelta(days=day.weekday())
    raise AppError("invalid_calendar_period")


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
