from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import zipfile
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as wait_for_futures
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from time import monotonic
from typing import Any

from .config import AppError, Config
from .normalize import CYCLING_METRICS, ROWING_METRICS, Metrics, fit_metrics, number

MAX_MESSAGES = 100_000
MAX_LAPS = 2000
MAX_MEMBERS = 8


@dataclass(frozen=True)
class FitRun:
    start: float
    summary: Metrics
    laps: list[tuple[float, Metrics]]
    records: list[tuple[float, Metrics]]
    events: list[tuple[float, bool]]
    interval_workout: bool
    lap_step_indexes: list[int | None] = field(default_factory=list)
    elevations: list[tuple[float, float]] = field(default_factory=list)


def unpack(data: bytes, limit: int) -> bytes:
    if not data.startswith(b"PK\x03\x04"):
        if len(data) > limit or data[8:12] != b".FIT":
            raise AppError("fit_invalid")
        return data
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_MEMBERS or sum(info.file_size for info in infos) > limit:
                raise AppError("fit_zip_limit")
            candidates = []
            for info in infos:
                raw = info.filename
                path = PurePosixPath(raw)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or "\\" in raw
                    or ":" in raw
                    or stat.S_ISLNK(info.external_attr >> 16)
                    or info.flag_bits & 1
                ):
                    raise AppError("fit_zip_unsafe")
                if not info.is_dir() and path.suffix.lower() == ".fit":
                    candidates.append(info)
            if len(candidates) != 1:
                raise AppError("fit_zip_member_count")
            with archive.open(candidates[0]) as member:
                result = member.read(limit + 1)
            if len(result) > limit:
                raise AppError("fit_zip_limit")
            return result
    except (OSError, EOFError, RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error):
        raise AppError("fit_zip_invalid") from None


def parse(
    data: bytes,
    config: Config,
    wait: Callable[[float], None],
    *,
    running: bool = True,
    sport: str = "other",
) -> FitRun:
    if len(data) > config.max_download:
        raise AppError("fit_download_limit")
    # Keep one pipe exchange open while the main thread checks the deadline and shutdown.
    deadline = monotonic() + config.fit_timeout
    with (
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "garmin_run_analyzer.fit",
                str(config.max_fit),
                str(config.fit_timeout),
                "run" if running else "activity",
                sport,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={
                key: value
                for key, value in os.environ.items()
                if key
                not in {
                    "GARMIN_API_KEY",
                    "SMTP_APP_PASSWORD",
                    "DASHBOARD_PASSWORD",
                    "MCP_ACCESS_TOKEN",
                }
            },
        ) as child,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        try:
            communication = executor.submit(child.communicate, data)
            while True:
                wait(0)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise AppError("fit_timeout")
                done, _ = wait_for_futures((communication,), timeout=min(0.25, remaining))
                if done:
                    output, _ = communication.result()
                    break
        finally:
            if child.poll() is None:
                child.kill()
    if child.returncode != 0:
        allowed = {
            b"fit_invalid",
            b"fit_zip_limit",
            b"fit_zip_unsafe",
            b"fit_zip_member_count",
            b"fit_zip_invalid",
            b"fit_unsupported_session",
            b"fit_resource_limit",
        }
        raise AppError(output.decode("ascii") if output in allowed else "fit_worker_failed")
    # The subprocess emits only normalized metrics and bounded collections.
    return FitRun(**json.loads(output))


def timestamp(value: object) -> float | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC).timestamp()


def parse_activity(
    data: bytes,
    expected_start: float,
    config: Config,
    wait: Callable[[float], None],
    *,
    running: bool = True,
    sport: str = "other",
) -> FitRun:
    fit = parse(data, config, wait, running=running, sport=sport)
    if abs(fit.start - expected_start) > 120:
        raise AppError("fit_activity_mismatch")
    return fit


def decode(data: bytes, *, running: bool = True, sport: str = "other") -> FitRun:
    from garmin_fit_sdk import Decoder, Stream

    stream = Stream.from_byte_array(bytearray(data))
    decoder = Decoder(stream)
    if not decoder.check_integrity():
        raise AppError("fit_invalid")
    stream.seek(0)
    sessions: list[tuple[float, Metrics, str | None]] = []
    laps: list[tuple[float, Metrics]] = []
    lap_step_indexes: list[int | None] = []
    records: list[tuple[float, Metrics]] = []
    elevations: list[tuple[float, float]] = []
    events: list[tuple[float, bool]] = []
    workout = False
    count = 0

    def listen(kind: int, message: dict[str, Any]) -> None:
        nonlocal count, workout
        count += 1
        if count > MAX_MESSAGES or len(laps) >= MAX_LAPS:
            raise AppError("fit_resource_limit")
        if kind == 18 and (start := timestamp(message.get("start_time"))) is not None:
            sessions.append(
                (
                    start,
                    fit_metrics(message, summary=True, running=running, sport=sport),
                    message.get("sport"),
                )
            )
        elif kind == 19 and (start := timestamp(message.get("start_time"))) is not None:
            laps.append((start, fit_metrics(message, summary=True, running=running, sport=sport)))
            index = message.get("wkt_step_index")
            lap_step_indexes.append(index if type(index) is int and 0 <= index < 4096 else None)
        elif kind == 20 and (when := timestamp(message.get("timestamp"))) is not None:
            records.append(
                (when, fit_metrics(message, summary=False, running=running, sport=sport))
            )
            if (running or sport in {"cycling", "walking", "hiking"}) and (
                height := number(
                    message.get("enhanced_altitude", message.get("altitude")), -500, 9500
                )
            ) is not None:
                elevations.append((when, height))
        elif kind == 21:
            when = timestamp(message.get("timestamp"))
            event = message.get("event_type")
            if when is not None and message.get("event") == "timer":
                if event == "start":
                    events.append((when, True))
                elif event in {"stop", "stop_all", "stop_disable", "stop_disable_all"}:
                    events.append((when, False))
        elif kind in {26, 27}:
            workout = True
        message.clear()

    _, errors = decoder.read(mesg_listener=listen, merge_heart_rates=False)
    if errors:
        if any(
            isinstance(error, AppError) and error.code == "fit_resource_limit" for error in errors
        ):
            raise AppError("fit_resource_limit")
        raise AppError("fit_invalid")
    if len(sessions) != 1 or (running and sessions[0][2] != "running"):
        raise AppError("fit_unsupported_session")
    start, summary, recorded_sport = sessions[0]
    if not running and sport in {"cycling", "rowing"} and recorded_sport != sport:
        # A mismatched session can still supply generic measurements.
        sport_fields = CYCLING_METRICS if sport == "cycling" else ROWING_METRICS
        for metrics in (summary, *(value for _, value in laps), *(value for _, value in records)):
            for key in sport_fields:
                metrics.pop(key, None)
    if not all(key in summary for key in ("elapsed_s", "timer_s")):
        raise AppError("fit_invalid")
    return FitRun(start, summary, laps, records, events, workout, lap_step_indexes, elevations)


if __name__ == "__main__":
    from dataclasses import asdict

    limit, timeout = map(int, sys.argv[1:3])
    running = sys.argv[3] != "activity"
    sport = sys.argv[4] if len(sys.argv) > 4 else "other"
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout + 1))
    try:
        raw = sys.stdin.buffer.read(64 * 1024**2 + 1)
        if len(raw) > 64 * 1024**2:
            raise AppError("fit_resource_limit")
        print(
            json.dumps(
                asdict(decode(unpack(raw, limit), running=running, sport=sport)),
                separators=(",", ":"),
                allow_nan=False,
            )
        )
    except AppError as exc:
        sys.stdout.write(exc.code)
        raise SystemExit(1) from None
    except MemoryError:
        sys.stdout.write("fit_resource_limit")
        raise SystemExit(1) from None
