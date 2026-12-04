from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit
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
class AthleteProfile:
    weekly_km: int = 0
    volume_weeks: int = 6
    volume_min_weeks: int = 3
    weekly_runs: int = 5
    easy_min: int = 75
    easy_max: int = 85
    min_coverage: int = 70
    min_zone_runs: int = 2
    threshold_bpm: int = 0
    threshold_from: date | None = None
    weekly_km_range: tuple[float, float] | None = None

    def distance_target(self) -> tuple[float, float] | None:
        """Return the preferred weekly running distance range in kilometres, if any."""
        if self.weekly_km_range is not None:
            return self.weekly_km_range
        return (self.weekly_km, self.weekly_km) if self.weekly_km else None

    @classmethod
    def load(cls) -> AthleteProfile:
        easy_min = integer("GRA_EASY_MIN_PERCENT", 75, 1, 100)
        easy_max = integer("GRA_EASY_MAX_PERCENT", 85, easy_min, 100)
        volume_weeks = integer("GRA_VOLUME_WEEKS", 6, 3, 10)
        threshold = integer("GRA_LTHR_BPM", 0, 0, 255)
        threshold_from = os.environ.get("GRA_LTHR_FROM", "")
        try:
            effective = date.fromisoformat(threshold_from) if threshold_from else None
        except ValueError:
            raise AppError("invalid_GRA_LTHR_FROM") from None
        if (
            bool(effective) != bool(threshold)
            or 0 < threshold < 60
            or (effective is not None and threshold_from != effective.isoformat())
        ):
            raise AppError("invalid_lactate_threshold_override")
        return cls(
            weekly_km=integer("GRA_WEEKLY_KM", 0, 0, 500),
            volume_weeks=volume_weeks,
            volume_min_weeks=integer("GRA_VOLUME_MIN_WEEKS", 3, 3, volume_weeks),
            weekly_runs=integer("GRA_WEEKLY_RUNS", 5, 1, 30),
            easy_min=easy_min,
            easy_max=easy_max,
            min_coverage=integer("GRA_ZONE_MIN_COVERAGE", 70, 1, 95),
            min_zone_runs=integer("GRA_ZONE_MIN_RUNS", 2, 1, 20),
            threshold_bpm=threshold,
            threshold_from=effective,
        )


@dataclass(frozen=True)
class WorkoutConfig:
    enabled: bool = False
    tokens: Path | None = None
    timezone: str = ""
    batch: int = 30
    timeout: int = 15
    cooldown: int = 300
    error: str | None = None
    dashboard_url: str = ""
    event_days: int = 365
    event_refresh_s: int = 21600

    @classmethod
    def load(cls) -> WorkoutConfig:
        try:
            return cls.from_environment()
        except AppError as exc:
            return cls(enabled=True, error=exc.code)

    @classmethod
    def from_environment(cls) -> WorkoutConfig:
        env = os.environ
        if env.get("GRA_WORKOUTS_ENABLED", "0") != "1":
            return cls()
        zone = env.get("GRA_WORKOUTS_TZ", "")
        try:
            if zone:
                ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise AppError("invalid_GRA_WORKOUTS_TZ") from None
        tokens = env.get("GRA_WORKOUTS_TOKEN_DIR", "").strip()
        dashboard_url = env.get("GRA_WORKOUTS_DASHBOARD_URL", "").strip().rstrip("/")
        if dashboard_url:
            try:
                parsed = urlsplit(dashboard_url)
                if (
                    parsed.scheme not in {"https", "http"}
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                    or parsed.path
                    or parsed.query
                    or parsed.fragment
                ):
                    raise ValueError
                _ = parsed.port
            except ValueError:
                raise AppError("invalid_GRA_WORKOUTS_DASHBOARD_URL") from None
        return cls(
            enabled=True,
            tokens=Path(tokens) if tokens else None,
            timezone=zone,
            batch=integer("GRA_WORKOUTS_BATCH", 30, 1, 30),
            timeout=integer("GRA_WORKOUTS_TIMEOUT", 15, 2, 30),
            event_days=integer("GRA_EVENT_DAYS", 365, 30, 730),
            event_refresh_s=integer("GRA_EVENT_REFRESH_SECONDS", 21600, 900, 604800),
            cooldown=integer("GRA_WORKOUTS_COOLDOWN", 300, 30, 86400),
            dashboard_url=dashboard_url,
        )


@dataclass(frozen=True)
class Config:
    data: Path = Path("/data")
    secrets: Path = Path("/run/secrets")
    timezone: str = "Europe/Amsterdam"
    poll: int = 900
    history: int = 42
    overlap: int = 7
    lookback: int = 90
    retain: int = 0
    timeout: int = 15
    http_interval_ms: int = 1000
    max_download: int = 16 * 1024 * 1024
    max_fit: int = 24 * 1024 * 1024
    fit_timeout: int = 25
    grace: int = 21600
    batch: int = 8
    bin_seconds: int = 60
    calendar_url: str = field(default="", repr=False)
    athlete: AthleteProfile = field(default_factory=AthleteProfile)
    workouts: WorkoutConfig = field(default_factory=WorkoutConfig)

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
            retain=integer("RETENTION_DAYS", 0, 0, 3650),
            timeout=integer("REQUEST_TIMEOUT_SECONDS", 15, 1, 120),
            http_interval_ms=integer("REQUEST_INTERVAL_MS", 1000, 100, 10000),
            max_download=integer("MAX_DOWNLOAD_BYTES", 16 * 1024**2, 1024, 64 * 1024**2),
            max_fit=integer("MAX_FIT_BYTES", 24 * 1024**2, 1024, 64 * 1024**2),
            fit_timeout=integer("FIT_TIMEOUT_SECONDS", 25, 1, 120),
            grace=integer("IMPORT_GRACE_SECONDS", 21600, 0, 604800),
            batch=integer("BATCH_SIZE", 8, 1, 100),
            bin_seconds=integer("BIN_SECONDS", 60, 15, 3600),
            calendar_url=env.get("GARMIN_CALENDAR_URL", "").strip(),
            athlete=AthleteProfile.load(),
            workouts=WorkoutConfig.load(),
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
