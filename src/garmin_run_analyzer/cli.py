from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppError, Config
from .fit import parse_activity
from .garmin import Garmin, Run, garmin_source
from .health_data import WEIGH_IN_METRICS
from .payload import build
from .store import open_store
from .tunnel_status import last_mcp_report, read_tunnel_status
from .util import (
    ARCHIVE_REQUEST,
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    HISTORY_WINDOWS,
    SYNC_CLAIM,
    SYNC_REQUEST,
    compact,
    history_request_path,
    history_requests,
    next_health_request,
    next_training_request,
    next_zone_request,
    operational_error_code,
    parse_time,
    process_lock,
    run_retry_requests,
    utcnow,
)
from .worker import Worker, heartbeat

LOG = logging.getLogger(__name__)
REQUEST_CHECK_SECONDS = 2


class Stopped(Exception):
    pass


class Stop:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.progress: Path | None = None
        self.last = 0.0

    def request(self, *_: object) -> None:
        self.event.set()

    def wait(self, seconds: float) -> None:
        if self.progress is not None and monotonic() - self.last >= 5:
            heartbeat(self.progress, "working")
            self.last = monotonic()
        if self.event.wait(seconds):
            raise Stopped()


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="garmin-run-analyzer")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("doctor").add_argument("--online", action="store_true")
    commands.add_parser("preview").add_argument("--latest", action="store_true", required=True)
    commands.add_parser("diagnose-weight").add_argument("--date", required=True)
    commands.add_parser("bootstrap").add_argument("--days", type=int)
    dashboard = commands.add_parser("dashboard")
    dashboard.add_argument("--port", type=int, default=2000)
    dashboard.add_argument("--container", action="store_true", help=argparse.SUPPRESS)
    mcp = commands.add_parser("mcp")
    mcp.add_argument("--port", type=int, default=8765)
    mcp.add_argument("--container", action="store_true", help=argparse.SUPPRESS)
    commands.add_parser("watch").add_argument("--bootstrap-if-needed", action="store_true")
    workouts = commands.add_parser(
        "workouts", help="Manage the optional Garmin Connect workout session"
    )
    actions = workouts.add_subparsers(dest="workout_action", required=True)
    for action in ("auth", "status", "check", "logout", "list"):
        actions.add_parser(action)
    actions.add_parser("preview").add_argument("file", type=Path)
    actions.add_parser("diagnose-event").add_argument("event_id", type=int)
    for name in ("once", "status", "health"):
        commands.add_parser(name)
    return parser.parse_args(argv)


def check_directory(path: Path) -> None:
    if not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        raise AppError("data_directory_unwritable")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise AppError("data_directory_not_private")


@contextmanager
def garmin_client(cfg: Config, stop: Stop) -> Iterator[Garmin]:
    with garmin_source(cfg, stop.wait) as client:
        yield client


def read_status(cfg: Config) -> dict[str, Any]:
    tunnel = read_tunnel_status(cfg.data)
    tunnel["last_report_at"] = last_mcp_report(cfg.data)
    requests = {
        "details": any(
            (cfg.data / name).is_file() for name in (ENRICHMENT_REQUEST, ENRICHMENT_CLAIM)
        ),
        "history": history_requests(cfg.data),
        "sync": any((cfg.data / name).is_file() for name in (SYNC_REQUEST, SYNC_CLAIM)),
    }
    if not (cfg.data / "analyzer.sqlite3").exists():
        return {
            "initialized": False,
            "history_request_result": None,
            "archive_result": None,
            "archive_queued": (cfg.data / ARCHIVE_REQUEST).is_file(),
            "sync_request_result": None,
            "garmin_retry_at": None,
            "tunnel": tunnel,
            "requests": requests,
            "last_successful_poll": None,
            "last_listing_error": None,
            "lookback_gap": None,
            "counts": dict.fromkeys(
                (
                    "seen",
                    "awaiting_import",
                    "awaiting_export",
                    "stored",
                    "pruned",
                    "awaiting_details",
                ),
                0,
            ),
            "recent_errors": [],
        }
    with open_store(cfg.data) as store:
        return {
            **store.status(utcnow().timestamp()),
            "archive_queued": (cfg.data / ARCHIVE_REQUEST).is_file(),
            "requests": requests,
            "tunnel": tunnel,
        }


def health(cfg: Config, status: dict[str, Any], *, same_pid_namespace: bool = True) -> str:
    try:
        worker = json.loads((cfg.data / "heartbeat.json").read_text(encoding="utf-8"))
        age = utcnow().timestamp() - worker["at"]
        if worker["phase"] not in {"working", "sleeping", "cycle_error"} or not 0 <= age <= (
            cfg.poll + 60
            if worker["phase"] in {"sleeping", "cycle_error"}
            else max(60, cfg.timeout * 6 + 30, cfg.fit_timeout + 30)
        ):
            return "worker_stalled_or_stopped"
        if not isinstance(worker["pid"], int) or worker["pid"] < 1:
            return "worker_stalled_or_stopped"
        if (
            same_pid_namespace
            and sys.platform.startswith("linux")
            and not Path(f"/proc/{worker['pid']}").exists()
        ):
            return "worker_stalled_or_stopped"
        # A stale working-phase heartbeat cannot be made healthy by a recent successful listing.
        lease = cfg.data / ".watch.lock"
        if not lease.is_file():
            return "worker_stalled_or_stopped"
        with process_lock(lease):
            return "worker_stalled_or_stopped"
    except AppError as exc:
        if exc.code != "worker_lock_busy":
            return "worker_stalled_or_stopped"
    except (OSError, ValueError, KeyError, TypeError):
        return "worker_stalled_or_stopped"
    if worker["phase"] == "cycle_error":
        return "worker_cycle_failed"
    if not status["initialized"] or not status["last_successful_poll"]:
        return "bootstrap_required"
    if status["last_listing_error"]:
        return "upstream_degraded"
    if utcnow() - parse_time(status["last_successful_poll"]) > timedelta(seconds=2 * cfg.poll + 60):
        return "stale_listing"
    return "healthy"


def doctor(cfg: Config, stop: Stop, online: bool) -> None:
    check_directory(cfg.data)
    exports = cfg.data / "exports"
    if exports.exists():
        check_directory(exports)
    cfg.secret("garmin_api_key")
    status = read_status(cfg)
    if (cfg.data / "analyzer.sqlite3").exists():
        with open_store(cfg.data) as store:
            if store.db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise AppError("database_integrity_error")
    if online:
        with process_lock(cfg.data / ".worker.lock"), garmin_client(cfg, stop) as source:
            source.check(utcnow().astimezone(ZoneInfo(cfg.timezone)).date())
    print(
        compact(
            {
                "configuration": "ok",
                "database": "initialized" if status["initialized"] else "uninitialized",
                "garmin": "ok" if online else "offline",
                "worker": health(cfg, status),
            }
        )
    )


def preview(cfg: Config, stop: Stop) -> None:
    check_directory(cfg.data)
    now = utcnow()
    with process_lock(cfg.data / ".worker.lock"), garmin_client(cfg, stop) as source:
        runs = [
            activity
            for activity in source.list_activities(now - timedelta(days=cfg.lookback), now)
            if isinstance(activity, Run)
        ]
        if not runs:
            raise AppError("no_qualifying_run")
        run = runs[-1]
        information = source.details(run.id)
        fit = parse_activity(source.download(run.id), run.start.timestamp(), cfg, stop.wait)
        history = []
        if (cfg.data / "analyzer.sqlite3").exists():
            with open_store(cfg.data) as store:
                history = store.history(run.start.timestamp())
        print(compact(build(run, information, fit, cfg, warnings=[], history=history)))


def diagnose_weight(cfg: Config, stop: Stop, value: str) -> int:
    check_directory(cfg.data)
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise AppError("invalid_health_date") from None
    now = utcnow()
    if day.isoformat() != value or day > now.astimezone(ZoneInfo(cfg.timezone)).date():
        raise AppError("invalid_health_date")
    checks: list[dict[str, Any]] = []
    with process_lock(cfg.data / ".worker.lock"):
        initialized = (cfg.data / "analyzer.sqlite3").is_file()
        if initialized:
            with open_store(cfg.data) as store:
                if store.garmin_retry_at() > now.timestamp():
                    raise AppError("garmin_backoff")
        with garmin_client(cfg, stop) as source:
            try:
                reports = source.weigh_ins(day, day, checks=checks)
            except AppError as exc:
                if initialized and (exc.retry_after or exc.status == 429):
                    with open_store(cfg.data, write=True) as store, store.db:
                        store.defer_garmin(utcnow().timestamp(), exc)
                print(compact({"date": value, "checks": checks, "error": exc.code}))
                return 1
    values = reports.get(value, {}).get("values", {})
    print(
        compact(
            {
                "date": value,
                "checks": checks,
                "fields": {key: key in values for key in WEIGH_IN_METRICS},
            }
        )
    )
    return 0


def dashboard_requests(data: Path) -> set[tuple[Path, int]]:
    requests = set()
    paths = [
        data / ENRICHMENT_REQUEST,
        data / SYNC_REQUEST,
        data / ARCHIVE_REQUEST,
        *(history_request_path(data, days) for days in HISTORY_WINDOWS),
        *(path for _, path in run_retry_requests(data)),
    ]
    if health := next_health_request(data):
        paths.append(health[0])
    if training := next_training_request(data):
        paths.append(training[1])
    if zones := next_zone_request(data):
        paths.append(zones[1])
    for path in paths:
        try:
            requests.add((path, path.stat().st_mtime_ns))
        except FileNotFoundError:
            continue
    return requests


def watch(cfg: Config, stop: Stop, *, bootstrap_if_needed: bool = False) -> None:
    if not bootstrap_if_needed:
        if not (cfg.data / "analyzer.sqlite3").is_file():
            raise AppError("bootstrap_required")
        with process_lock(cfg.data / ".worker.lock"), open_store(cfg.data, write=True) as store:
            if store.meta("initialized") is None:
                raise AppError("bootstrap_required")
    path = cfg.data / "heartbeat.json"
    next_poll = monotonic()
    next_background_step = float("inf")
    seen_requests: set[tuple[Path, int]] = set()
    with process_lock(cfg.data / ".watch.lock"), garmin_client(cfg, stop) as source:
        try:
            while True:
                requests = dashboard_requests(cfg.data)
                until_poll = next_poll - monotonic()
                scheduled = until_poll <= 0
                until_background_step = next_background_step - monotonic()
                if (
                    not scheduled
                    and until_background_step > 0
                    and not requests.difference(seen_requests)
                ):
                    stop.wait(min(REQUEST_CHECK_SECONDS, until_poll, until_background_step))
                    continue
                stop.progress, stop.last = path, 0
                stop.wait(0)
                sleep_phase = "sleeping"
                try:
                    with (
                        process_lock(cfg.data / ".worker.lock"),
                        open_store(cfg.data, write=True) as store,
                    ):
                        worker = Worker(cfg, store, source, stop.wait)
                        if not scheduled:
                            if store.meta("initialized") is not None:
                                worker.process_dashboard_requests()
                        elif bootstrap_if_needed and store.meta("initialized") is None:
                            try:
                                added = worker.bootstrap(cfg.history)
                            except AppError as exc:
                                store.error(utcnow().timestamp(), "bootstrap", exc.code)
                                raise
                            print(compact({"bootstrap_added": added}), flush=True)
                        else:
                            worker.once()
                        retry_at = min(
                            (
                                at
                                for at in (
                                    worker.health_retry_at,
                                    worker.archive_retry_at,
                                    worker.training_retry_at,
                                    worker.analysis_retry_at,
                                )
                                if at
                            ),
                            default=None,
                        )
                        next_background_step = (
                            monotonic() + max(0, retry_at - utcnow().timestamp())
                            if retry_at is not None
                            else float("inf")
                        )
                except AppError as exc:
                    if exc.code == "worker_lock_busy":
                        heartbeat(path, "sleeping")
                        stop.progress = None
                        stop.wait(REQUEST_CHECK_SECONDS)
                        continue
                    LOG.warning("cycle %s", exc.code)
                    sleep_phase = "cycle_error"
                except sqlite3.Error as exc:
                    LOG.error("cycle database_error (%s)", operational_error_code(exc))
                    sleep_phase = "cycle_error"
                except OSError as exc:
                    LOG.error("cycle filesystem_error (%s)", operational_error_code(exc))
                    sleep_phase = "cycle_error"
                seen_requests = requests
                heartbeat(path, sleep_phase)
                stop.progress = None
                if scheduled:
                    next_poll = monotonic() + cfg.poll
        finally:
            heartbeat(path, "stopped")


def write_command(cfg: Config, args: argparse.Namespace, stop: Stop, command: str) -> int:
    check_directory(cfg.data)
    if command != "bootstrap" and not (cfg.data / "analyzer.sqlite3").is_file():
        raise AppError("bootstrap_required")
    with (
        process_lock(cfg.data / ".worker.lock"),
        open_store(cfg.data, write=True) as store,
        garmin_client(cfg, stop) as source,
    ):
        if command != "bootstrap" and store.meta("initialized") is None:
            raise AppError("bootstrap_required")
        worker = Worker(cfg, store, source, stop.wait)
        if command == "bootstrap":
            days = cfg.history if args.days is None else args.days
            if not 1 <= days <= 365:
                raise AppError("invalid_bootstrap_days")
            print(compact({"added": worker.bootstrap(days)}))
        else:
            return 0 if worker.once() else 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    logging.basicConfig(
        level=logging.WARNING, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    if os.name == "posix":
        os.umask(0o077)
    stop = Stop()
    signals = (
        (signal.SIGINT, signal.SIGTERM)
        if threading.current_thread() is threading.main_thread()
        else ()
    )
    handlers = {sig: signal.signal(sig, stop.request) for sig in signals}
    command = args.command or "watch"
    try:
        cfg = Config.load()
        if command == "status":
            value = read_status(cfg)
            print(compact({**value, "worker": health(cfg, value)}))
        elif command == "health":
            condition = health(cfg, read_status(cfg))
            print(condition)
            return 0 if condition == "healthy" else 1
        elif command == "doctor":
            doctor(cfg, stop, args.online)
        elif command == "preview":
            preview(cfg, stop)
        elif command == "diagnose-weight":
            return diagnose_weight(cfg, stop, args.date)
        elif command == "workouts":
            from .workout_cli import workout_command

            print(compact(workout_command(cfg, args)))
        elif command == "dashboard":
            from .dashboard import serve

            check_directory(cfg.data)

            def dashboard_status() -> dict[str, Any]:
                status = read_status(cfg)
                return {
                    **status,
                    "worker": health(cfg, status, same_pid_namespace=not args.container),
                }

            serve(cfg, args.port, args.container, stop.event, dashboard_status)
        elif command == "mcp":
            from .mcp_server import serve_mcp

            check_directory(cfg.data)
            serve_mcp(cfg, port=args.port, container=args.container)
        elif command == "watch":
            check_directory(cfg.data)
            watch(cfg, stop, bootstrap_if_needed=getattr(args, "bootstrap_if_needed", False))
        else:
            return write_command(cfg, args, stop, command)
    except Stopped:
        return 0 if command == "watch" else 130
    except AppError as exc:
        print(exc.code, file=sys.stderr)
        return 3 if exc.code == "no_qualifying_run" else 1
    except sqlite3.Error:
        print("database_error", file=sys.stderr)
        return 1
    except OSError:
        print("filesystem_error", file=sys.stderr)
        return 1
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    return 0
