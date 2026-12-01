from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class AppError(Exception):
    """An operational error whose code is safe to print and store."""

    def __init__(self, code: str, *, status: int = 0, retry_after: float = 0):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after


def integer(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        raise AppError(f"invalid_{name}") from None
    if not minimum <= value <= maximum:
        raise AppError(f"invalid_{name}")
    return value


@dataclass(frozen=True)
class Config:
    data: Path = Path("/data")
    secrets: Path = Path("/run/secrets")
    timezone: str = "Europe/Amsterdam"
    poll: int = 900
    history: int = 42
    overlap: int = 7
    lookback: int = 90
    retain: int = 180
    timeout: int = 15
    http_interval_ms: int = 1000
    max_download: int = 16 * 1024 * 1024
    max_fit: int = 24 * 1024 * 1024
    fit_timeout: int = 25
    grace: int = 21600
    batch: int = 8
    bin_seconds: int = 60
    calendar_url: str = field(default="", repr=False)

    @classmethod
    def load(cls) -> Config:
        env = os.environ
        cfg = cls(
            data=Path(env.get("GRA_DATA_DIR", "/data")),
            secrets=Path(env.get("GRA_SECRETS_DIR", "/run/secrets")),
            timezone=env.get("TZ", "Europe/Amsterdam"),
            poll=integer("POLL_SECONDS", 900, 1, 86400),
            history=integer("HISTORY_DAYS", 42, 1, 365),
            overlap=integer("OVERLAP_DAYS", 7, 1, 365),
            lookback=integer("MAX_LOOKBACK_DAYS", 90, 1, 365),
            retain=integer("RETENTION_DAYS", 180, 1, 3650),
            timeout=integer("REQUEST_TIMEOUT_SECONDS", 15, 1, 120),
            http_interval_ms=integer("REQUEST_INTERVAL_MS", 1000, 100, 10000),
            max_download=integer("MAX_DOWNLOAD_BYTES", 16 * 1024**2, 1024, 64 * 1024**2),
            max_fit=integer("MAX_FIT_BYTES", 24 * 1024**2, 1024, 64 * 1024**2),
            fit_timeout=integer("FIT_TIMEOUT_SECONDS", 25, 1, 120),
            grace=integer("IMPORT_GRACE_SECONDS", 21600, 0, 604800),
            batch=integer("BATCH_SIZE", 8, 1, 100),
            bin_seconds=integer("BIN_SECONDS", 60, 15, 3600),
            calendar_url=env.get("GARMIN_CALENDAR_URL", "").strip(),
        )
        if cfg.overlap > cfg.lookback:
            raise AppError("overlap_exceeds_lookback")
        try:
            ZoneInfo(cfg.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise AppError("invalid_TZ") from None
        return cfg

    def secret(self, name: str) -> str:
        value = os.environ.get(name.upper(), "").strip()
        if not value:
            path = self.secrets / name
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and info.st_mode & 0o077):
                    raise AppError(f"unsafe_{name}_file")
                with path.open(encoding="utf-8") as stream:
                    value = stream.read(4097).strip()
            except FileNotFoundError:
                raise AppError(f"missing_{name}") from None
            except (OSError, UnicodeError):
                raise AppError(f"unreadable_{name}_file") from None
        if not value or len(value) > 4096 or any(not c.isprintable() for c in value):
            raise AppError(f"invalid_{name}")
        return value
