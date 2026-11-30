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
from datetime import timedelta
from itertools import chain
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppError, Config
from .fit import parse_activity
from .garmin import Garmin, garmin_source
from .mail import LocalTransport, SMTPTransport
from .payload import build
from .store import open_store
from .util import (
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    coaching_request_files,
    compact,
    operational_error_code,
    parse_time,
    process_lock,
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
    commands.add_parser("bootstrap").add_argument("--days", type=int)
    commands.add_parser("enqueue").add_argument("--latest", action="store_true", required=True)
    commands.add_parser("retry-failed").add_argument("activity_id", type=int)
    dashboard = commands.add_parser("dashboard")
    dashboard.add_argument("--port", type=int, default=2000)
    dashboard.add_argument("--container", action="store_true", help=argparse.SUPPRESS)
    mcp = commands.add_parser("mcp")
    mcp.add_argument("--port", type=int, default=8765)
    mcp.add_argument("--container", action="store_true", help=argparse.SUPPRESS)
    commands.add_parser("watch").add_argument("--bootstrap-if-needed", action="store_true")
    for name in ("once", "status", "test-mail", "health"):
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
    requests = {
        "details": any(
            (cfg.data / name).is_file() for name in (ENRICHMENT_REQUEST, ENRICHMENT_CLAIM)
        ),
        "coaching": sum(1 for _ in coaching_request_files(cfg.data)),
    }
    if not (cfg.data / "analyzer.sqlite3").exists():
        return {
            "initialized": False,
            "delivery_mode": None,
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
            "delivery": {
                "pending": 0,
                "failed": 0,
                "sent": 0,
                "oldest_pending_seconds": None,
                "recent_failed": [],
            },
            "recent_errors": [],
        }
    with open_store(cfg.data) as store:
        return {**store.status(utcnow().timestamp()), "requests": requests}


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
    if cfg.mode == "smtp":
        cfg.check_smtp()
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
        runs = source.list_runs(now - timedelta(days=cfg.lookback), now)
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


def dashboard_requests(data: Path) -> set[tuple[Path, int]]:
    requests = set()
    for path in chain(
        (data / ENRICHMENT_REQUEST,), (path for _, _, path in coaching_request_files(data))
    ):
        try:
            requests.add((path, path.stat().st_mtime_ns))
        except FileNotFoundError:
            continue
    return requests


def watch(cfg: Config, stop: Stop, *, bootstrap_if_needed: bool = False) -> None:
    if not bootstrap_if_needed and not read_status(cfg)["initialized"]:
        raise AppError("bootstrap_required")
    path = cfg.data / "heartbeat.json"
    transport = SMTPTransport(cfg) if cfg.mode == "smtp" else LocalTransport()
    next_poll = monotonic()
    seen_requests: set[tuple[Path, int]] = set()
    with process_lock(cfg.data / ".watch.lock"), garmin_client(cfg, stop) as source:
        try:
            while True:
                requests = dashboard_requests(cfg.data)
                until_poll = next_poll - monotonic()
                scheduled = until_poll <= 0
                if not scheduled and not requests.difference(seen_requests):
                    stop.wait(min(REQUEST_CHECK_SECONDS, until_poll))
                    continue
                seen_requests = requests
                stop.progress, stop.last = path, 0
                stop.wait(0)
                sleep_phase = "sleeping"
                try:
                    with (
                        process_lock(cfg.data / ".worker.lock"),
                        open_store(cfg.data, write=True) as store,
                    ):
                        worker = Worker(cfg, store, source, transport, stop.wait)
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
                except AppError as exc:
                    LOG.warning("cycle %s", exc.code)
                    sleep_phase = "cycle_error"
                except sqlite3.Error as exc:
                    LOG.error("cycle database_error (%s)", operational_error_code(exc))
                    sleep_phase = "cycle_error"
                except OSError as exc:
                    LOG.error("cycle filesystem_error (%s)", operational_error_code(exc))
                    sleep_phase = "cycle_error"
                heartbeat(path, sleep_phase)
                stop.progress = None
                if scheduled:
                    next_poll = monotonic() + cfg.poll
        finally:
            heartbeat(path, "stopped")


def write_command(cfg: Config, args: argparse.Namespace, stop: Stop, command: str) -> int:
    check_directory(cfg.data)
    if command != "bootstrap" and not read_status(cfg)["initialized"]:
        raise AppError("bootstrap_required")
    with process_lock(cfg.data / ".worker.lock"), open_store(cfg.data, write=True) as store:
        if command == "enqueue":
            cfg.check_smtp()
            activity_id, added = store.queue_latest(utcnow().timestamp())
            print(compact({"activity_id": activity_id, "queued": added}))
        elif command == "retry-failed":
            cfg.check_smtp()
            with store.db:
                result = store.db.execute(
                    "UPDATE outbox SET state='pending',attempts=0,next_attempt=0,error=NULL "
                    "WHERE state='failed' AND activity_id=?",
                    (args.activity_id,),
                )
            if not result.rowcount:
                raise AppError("no_failed_delivery")
            print(compact({"activity_id": args.activity_id, "queued": True}))
        else:
            transport = SMTPTransport(cfg) if cfg.mode == "smtp" else LocalTransport()
            with garmin_client(cfg, stop) as source:
                worker = Worker(cfg, store, source, transport, stop.wait)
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
        elif command == "test-mail":
            check_directory(cfg.data)
            SMTPTransport(cfg).send_test()
            print('{"test_mail_accepted":true}')
        elif command == "watch":
            check_directory(cfg.data)
            watch(cfg, stop, bootstrap_if_needed=getattr(args, "bootstrap_if_needed", False))
        else:
            return write_command(cfg, args, stop, command)
    except Stopped:
        return 0 if command == "watch" else 130
    except AppError as exc:
        print(exc.code, file=sys.stderr)
        return 3 if exc.code in {"no_qualifying_run", "no_stored_run", "no_failed_delivery"} else 1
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
