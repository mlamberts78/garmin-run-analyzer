from __future__ import annotations

import json
import logging
import os
import sqlite3
from calendar import monthrange
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppError, Config
from .fit import FitRun, parse_activity
from .garmin import Activity, Run, Source, garmin_source
from .health import HealthReports, LiveSource, previous_date
from .health_data import DETAIL_DATASETS, HISTORY_DATASETS
from .normalize import Metrics
from .payload import build, build_activity, validate_activity
from .planner_events import refresh_events
from .planner_reconciliation import reconcile
from .records import EFFORTS_VERSION, efforts, refresh_garmin_records
from .sports import INDOOR_TYPES, activity_sport, stored_sport
from .store import Store
from .training import (
    elevation_bins,
    heart_rate_time,
    select_threshold,
    workout_laps,
    zone_seconds,
    zone_sport,
)
from .util import (
    ARCHIVE_REQUEST,
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    SYNC_CLAIM,
    SYNC_REQUEST,
    atomic_write,
    compact,
    history_request_path,
    history_requests,
    next_health_request,
    next_training_request,
    next_zone_request,
    run_retry_requests,
    utcnow,
    zone_request_path,
)
from .workout_service import WorkoutManager

LOG = logging.getLogger(__name__)
GARMIN_IMPORT_BLOCKERS = {
    "garmin_http_401",
    "garmin_http_403",
    "garmin_http_429",
    "garmin_token_expired",
}
ARCHIVE_YEARS = 3
ARCHIVE_ACTIVITY_DAYS = 90
ARCHIVE_HEALTH_DAYS = 30
ARCHIVE_STEP_SECONDS = 2
PERSONAL_RECORDS_REFRESH_S = 86400
PERSONAL_RECORDS_RETRY_S = 3600
EFFORT_BATCH = 200  # Best efforts need no Garmin request; the batch only bounds one cycle.
ARCHIVE_STOP_ERRORS = {"garmin_http_401", "garmin_token_expired", "missing_garmin_api_key"}
# Garmin failures that stop every further analysis request until the shared backoff or next poll.
ANALYSIS_BLOCKERS = {"garmin_http_401", "garmin_http_429", *ARCHIVE_STOP_ERRORS}
ANALYSIS_RETRY_SECONDS = 3600
ANALYSIS_MAX_RETRY_SECONDS = 7 * 86400


def temporary_error(code: str) -> bool:
    """Return whether a stored Garmin error code may succeed on a later attempt."""
    # A 403 may come from a temporary permission problem, so it is retried with a long backoff.
    return code in {
        "garmin_connection_error",
        "garmin_cache_io_error",
        "garmin_http_403",
        "garmin_http_408",
    } or code.startswith("garmin_http_5")


def activity_from_row(row: sqlite3.Row, *, running: bool) -> Run | Activity:
    fields = (
        row["id"],
        row["kind"],
        datetime.fromtimestamp(row["started"], UTC),
        json.loads(row["metrics"] or "{}"),
    )
    if running:
        return Run(*fields)
    return Activity(*fields, sport=stored_sport(row))


class Worker:
    def __init__(
        self,
        config: Config,
        store: Store,
        source: Source,
        wait: Callable[[float], None],
        clock: Callable[[], datetime] = utcnow,
        *,
        health_source: LiveSource = garmin_source,
    ):
        self.cfg = config
        self.store = store
        self.source = source
        self.wait = wait
        self.clock = clock
        self.health_source = health_source
        self.health_retry_at = 0.0
        self.archive_retry_at = 0.0
        self.training_retry_at = 0.0
        self.analysis_retry_at = 0.0

    def report(self, stage: str, code: str) -> None:
        now = self.clock().timestamp()
        self.store.error(now, stage, code)
        LOG.warning("%s %s", stage, code)

    def payload(self, run: Run, details: Metrics, fit: FitRun | None, warnings: list[str]) -> dict:
        return build(
            run,
            details,
            fit,
            self.cfg,
            warnings=warnings,
            history=self.store.history(run.start.timestamp()),
        )

    def bootstrap(self, days: int, *, before: datetime | None = None) -> int:
        started = self.clock()
        if self.store.garmin_retry_at() > started.timestamp():
            raise AppError("garmin_backoff")
        try:
            end = before if before is not None else started
            activities = self.source.list_activities(end - timedelta(days=days), end)
        except AppError as exc:
            with self.store.db:
                self.store.defer_garmin(self.clock().timestamp(), exc)
            raise
        with self.store.db:
            count = self.store_summaries(
                activities, started.timestamp(), restore_pruned=before is not None
            )
            if not self.store.meta("initialized"):
                self.store.set_meta("initialized", str(started.timestamp()))
                self.store.set_meta("watermark", str(started.timestamp()))
        self.store.export_pending()
        return count

    def store_summaries(
        self, activities: list[Run | Activity], now: float, *, restore_pruned: bool
    ) -> int:
        count = 0
        for activity in activities:
            self.wait(0)
            if isinstance(activity, Activity):
                count += self.store.discover_activity(activity, now)
            elif self.store.discover(activity, now, restore_pruned=restore_pruned):
                self.store.finish(
                    activity.id, now, self.payload(activity, {}, None, ["bootstrap_summary"])
                )
                count += 1
        return count

    def poll(self, now: datetime) -> bool:
        watermark = self.store.meta("watermark")
        if watermark is None:
            raise AppError("bootstrap_required")
        last = datetime.fromtimestamp(float(watermark), UTC)
        if now < last:
            raise AppError("clock_before_watermark")
        if self.store.garmin_retry_at() > now.timestamp():
            return False
        ideal = last - timedelta(days=self.cfg.overlap)
        earliest = now - timedelta(days=self.cfg.lookback)
        if ideal < earliest:
            with self.store.db:
                self.store.set_meta(
                    "lookback_gap", compact({"from": ideal.isoformat(), "to": earliest.isoformat()})
                )
            self.report("listing", "lookback_gap")
        try:
            activities = self.source.list_activities(max(ideal, earliest), now)
        except AppError as exc:
            with self.store.db:
                self.store.set_meta("listing_error", exc.code)
                self.store.defer_garmin(self.clock().timestamp(), exc)
            self.report("listing", exc.code)
            return False
        with self.store.db:
            for activity in activities:
                if isinstance(activity, Activity):
                    self.store.discover_activity(activity, now.timestamp(), fetch_details=True)
                else:
                    self.store.discover(activity, now.timestamp())
            self.store.set_meta("watermark", str(now.timestamp()))
            self.store.db.execute(
                "DELETE FROM meta WHERE key IN ('listing_error','poll_not_before')"
            )
        return True

    def fetch_fit(self, activity: Run | Activity) -> FitRun:
        return parse_activity(
            self.source.download(activity.id),
            activity.start.timestamp(),
            self.cfg,
            self.wait,
            running=isinstance(activity, Run),
            sport=activity_sport(activity.kind, parent=activity.sport)
            if isinstance(activity, Activity)
            else "running",
        )

    def imports(self, now: float, priority_ids: tuple[int, ...] = ()) -> bool:
        if self.store.garmin_retry_at() > now:
            return False
        successful = True
        for row in self.store.import_due(now, self.cfg.batch, priority_ids):
            self.wait(0)
            running = bool(row["is_run"])
            activity = activity_from_row(row, running=running)
            expired = now >= row["discovered"] + self.cfg.grace
            details = json.loads(row["details"]) if row["details"] is not None else None
            fit = None
            warnings = []
            stage = "details"
            failure: tuple[str | None, str | None] = (None, None)
            # Saved details imply their context was stored with the analysis before a FIT retry.
            context: dict[str, Any] | None = None if details is None else {}
            checked: dict[str, str] = {}
            try:
                if details is None:
                    try:
                        if running:
                            details, context = self.source.run_details(activity.id)
                        else:
                            details = self.source.details(
                                activity.id, activity_kind=row["sport"] or activity.kind
                            )
                            context = {}
                    except AppError as exc:
                        if not expired or exc.status in {401, 403, 429} or exc.retry_after:
                            raise
                        warnings.append("details_unavailable")
                        failure = (stage, exc.code)
                        checked["activity"] = exc.code
                        self.report(stage, exc.code)
                    else:
                        with self.store.db:
                            self.store.save_details(activity.id, details, running=running)
                            if any(context.values()):
                                saved = self.store.training_analysis(activity.id) or {}
                                saved.update(
                                    checked_at=self.clock().isoformat(),
                                    **context,
                                )
                                saved.setdefault("zones", None)
                                saved.setdefault("workouts", [])
                                saved.setdefault("matched_laps", [])
                                saved.setdefault("errors", {})
                                self.store.save_training_analysis(activity.id, now, saved)
                stage = "fit"
                fit = self.fetch_fit(activity)
                if not fit.records and (running or not fit.laps):
                    if not expired:
                        raise AppError("fit_records_unavailable")
                    failure = (stage, "fit_records_unavailable")
            except AppError as exc:
                successful = False
                failure = (stage, exc.code)
                self.report(stage, exc.code)
                if exc.status in {401, 403, 429} or exc.retry_after or not expired:
                    delay = max(exc.retry_after, min(3600, 60 * 2 ** min(row["attempts"], 6)))
                    if not expired:
                        delay = max(
                            exc.retry_after, min(delay, row["discovered"] + self.cfg.grace - now)
                        )
                    with self.store.db:
                        self.store.defer_import(
                            activity.id, self.clock().timestamp() + delay, failure, running=running
                        )
                    if exc.status in {401, 403, 429} or exc.retry_after:
                        with self.store.db:
                            self.store.set_meta("listing_error", exc.code)
                            self.store.defer_garmin(self.clock().timestamp(), exc)
                        break
                    continue
                warnings.append("fit_unavailable")
                checked["recording"] = exc.code
            with self.store.db:
                if isinstance(activity, Run):
                    self.store.finish(
                        activity.id,
                        self.clock().timestamp(),
                        self.payload(activity, details or {}, fit, warnings),
                        failure=failure,
                    )
                else:
                    old = json.loads(row["payload"] or "{}")
                    payload = build_activity(
                        activity,
                        {**old.get("metrics", {}), **(details or {})}
                        if fit is None
                        else details or {},
                        fit,
                        self.cfg.bin_seconds,
                        warnings,
                    )
                    payload["metrics"] = old.get("metrics", {}) | payload["metrics"]
                    if activity.kind in INDOOR_TYPES:
                        for key in ("elevation_gain_m", "elevation_loss_m"):
                            if not payload["metrics"].get(key):
                                payload["metrics"].pop(key, None)
                    if fit is None and (old.get("time_series", {}).get("bins") or old.get("laps")):
                        for key in ("time_series", "laps", "partial", "warnings"):
                            payload[key] = old[key]
                    validate_activity(payload)
                    self.store.finish_activity(activity.id, payload, failure)
            self.analyze(
                activity,
                activity.metrics,
                fit=fit,
                context=context if context is not None else {},
                checked=checked,
            )
            if self.store.garmin_retry_at() > self.clock().timestamp():
                break
        return successful

    def zone_snapshot(
        self,
        now: datetime,
        fetch: Callable[[], tuple[dict[str, list[int]], dict[str, float]] | None],
    ) -> dict[str, Any] | None:
        snapshot = json.loads(self.store.meta("heart_rate_zones_snapshot") or "null")
        max_age = 900 if snapshot and snapshot.get("error") else 86400
        if (
            snapshot
            and "running_reference" in snapshot
            and 0 <= now.timestamp() - snapshot["fetched"] < max_age
        ):
            return snapshot
        if (settings := fetch()) is None:
            return None
        profiles, reference = settings
        snapshot = {
            "fetched": now.timestamp(),
            "profiles": profiles,
            "running_reference": reference,
        }
        with self.store.db:
            self.store.set_meta("heart_rate_zones_snapshot", compact(snapshot))
        return snapshot

    def analyze(
        self,
        activity: Run | Activity,
        metrics: Metrics,
        *,
        zones_only: bool = False,
        fit: FitRun | None = None,
        context: dict[str, Any] | None = None,
        checked: dict[str, str] | None = None,
    ) -> bool:
        """Save every available training analysis field and return False when Garmin blocks.

        Imports pass their FIT recording, activity context and import errors so the same data is
        not requested twice. A full analysis is complete when every remaining error is permanent.
        """
        now = self.clock()
        running = isinstance(activity, Run)
        known = dict(checked or {})
        errors: dict[str, str] = {}
        blocked = False

        def fetch[T](label: str, action: Callable[[], T]) -> T | None:
            nonlocal blocked
            if blocked or label in known:
                return None
            try:
                self.wait(0)
                return action()
            except AppError as exc:
                if exc.code in ANALYSIS_BLOCKERS or exc.status == 429 or exc.retry_after:
                    with self.store.db:
                        self.store.defer_garmin(self.clock().timestamp(), exc)
                    blocked = True
                elif label != "workout" or exc.status != 404:
                    errors[label] = exc.code
                return None

        def zones() -> tuple[dict[str, list[int]], dict[str, float]] | None:
            settings = fetch("zones", self.source.heart_rate_zones)
            if settings is None and "zones" in errors:
                # Reuse the failed lookup briefly instead of repeating it for every activity.
                failed = {"profiles": {}, "running_reference": {}, "error": errors.pop("zones")}
                with self.store.db:
                    self.store.set_meta(
                        "heart_rate_zones_snapshot", compact({"fetched": now.timestamp(), **failed})
                    )
            return settings

        snapshot = self.zone_snapshot(now, zones)
        if snapshot is None and not blocked:
            snapshot = json.loads(self.store.meta("heart_rate_zones_snapshot") or "null")
        if snapshot and snapshot.get("error"):
            errors["zones"] = snapshot["error"]
        previous = self.store.training_analysis(activity.id) or {}
        report = {**previous, **(context or {})}
        plans = previous.get("workouts", [])
        found = None
        if not zones_only:
            found = fetch("workout", lambda: self.source.workouts(activity.id))
            if found is not None:
                plans = found
            elif not blocked and "workout" not in errors:
                plans = []  # Garmin confirmed that the activity has no structured workout.
        details = None
        if running and context is None and not report.get("activity_lthr"):
            known_threshold = report.get("friel") or {}
            if not (
                known_threshold.get("confidence") in {"recorded", "configured"}
                and known_threshold.get("seconds")
            ):
                found_context = fetch(
                    "lactate_threshold", lambda: self.source.run_details(activity.id)
                )
                if found_context is not None:
                    details = found_context[0]
                    report.update(found_context[1])
        if (
            not zones_only
            and context is None
            and details is None
            and "activity_training_load" not in metrics
        ):
            details = fetch(
                "activity",
                lambda: self.source.details(
                    activity.id,
                    activity_kind=None
                    if running
                    else (
                        activity.sport
                        if isinstance(activity, Activity) and activity.sport
                        else activity.kind
                    ),
                ),
            )
        if details:
            with self.store.db:
                self.store.fill_training_metrics(activity.id, details, running=running)
            self.store.export_pending()
        saved_histogram = report.get("heart_rate_time")
        # Download the recording again only for new workout steps that still need FIT laps.
        unmatched = bool(found) and (
            found != previous.get("workouts") or not previous.get("matched_laps")
        )
        if fit is None and (saved_histogram is None or unmatched):
            fit = fetch("recording", lambda: self.fetch_fit(activity))
        timer: float | None
        if fit is not None:
            histogram = heart_rate_time(fit)
            timer = fit.summary["timer_s"]
            report["interval_workout"] = fit.interval_workout
            report["heart_rate_time"] = {str(bpm): seconds for bpm, seconds in histogram.items()}
            report["heart_rate_timer_s"] = timer
            if running:
                report["elevation"] = elevation_bins(fit, self.cfg.bin_seconds)
                report["elevation_bin_s"] = self.cfg.bin_seconds
        else:
            histogram = {int(bpm): seconds for bpm, seconds in (saved_histogram or {}).items()}
            timer = report.get("heart_rate_timer_s")
        self.add_zone_results(activity, report, snapshot, histogram, timer)
        if fit is not None and not zones_only:
            matched = workout_laps(fit, plans, running=running)
        elif plans == previous.get("workouts"):
            matched = previous.get("matched_laps", [])
        else:
            matched = []
        errors = {**known, **errors}
        if zones_only:
            errors = {
                **{
                    key: code
                    for key, code in previous.get("errors", {}).items()
                    if key not in {"zones", "recording", "lactate_threshold"}
                },
                **errors,
            }
        report.update(
            checked_at=now.isoformat(), workouts=plans, matched_laps=matched, errors=errors
        )
        report.setdefault("zones", None)
        if blocked:
            # Keep a finished analysis unchanged and keep newly downloaded data of an unfinished one.
            if previous.get("status") != "complete" and (fit is not None or context):
                report.pop("status", None)
                with self.store.db:
                    self.store.save_training_analysis(activity.id, now.timestamp(), report)
            return False
        if not zones_only:
            report.pop("retry_at", None)
            if any(temporary_error(code) for code in errors.values()):
                attempts = int(previous.get("attempts", 0)) + 1
                delay = min(
                    ANALYSIS_MAX_RETRY_SECONDS, ANALYSIS_RETRY_SECONDS * 4 ** (attempts - 1)
                )
                report.update(status="retry", attempts=attempts, retry_at=now.timestamp() + delay)
            else:
                report.pop("attempts", None)
                report["status"] = "complete"
        with self.store.db:
            self.store.save_training_analysis(activity.id, now.timestamp(), report)
        return True

    def add_zone_results(
        self,
        activity: Run | Activity,
        report: dict[str, Any],
        snapshot: dict[str, Any] | None,
        histogram: dict[int, float],
        timer: float | None,
    ) -> None:
        profiles = snapshot["profiles"] if snapshot else {}
        sport = zone_sport(
            activity.kind,
            isinstance(activity, Run),
            activity.sport if isinstance(activity, Activity) else None,
        )
        selected = sport if sport in profiles else "DEFAULT"
        report.setdefault("zones", None)
        if snapshot and selected in profiles and histogram:
            floors = profiles[selected]
            report["zones"] = {
                "sport": selected,
                "fetched": snapshot["fetched"],
                "floors": floors,
                "seconds": zone_seconds(histogram, floors),
                "timer_s": timer,
            }
        if not isinstance(activity, Run):
            return
        existing = report.get("friel")
        if (
            existing
            and any(existing["seconds"] or ())
            and existing.get("effective")
            and (existing["confidence"] != "estimated" or not report.get("activity_lthr"))
        ):
            return
        historical = self.store.previous_threshold(activity.start.timestamp())
        chosen = select_threshold(
            activity.start.astimezone(ZoneInfo(self.cfg.timezone)),
            self.cfg.athlete,
            report.get("activity_lthr"),
            snapshot,
            historical,
        )
        if chosen and histogram:
            chosen.update(seconds=zone_seconds(histogram, chosen["floors"]), timer_s=timer)
        if (
            existing
            and any(existing["seconds"] or ())
            and (not histogram or not chosen or chosen["confidence"] == "estimated")
        ):
            chosen = existing
        report["friel"] = chosen or existing

    def queue_requested_enrichment(self, now: float) -> int:
        claim = self.cfg.data / ENRICHMENT_CLAIM
        if not claim.is_file():
            try:
                (self.cfg.data / ENRICHMENT_REQUEST).replace(claim)
            except FileNotFoundError:
                return 0
        count = self.store.queue_enrichment(now)
        claim.unlink()
        return count

    def process_dashboard_requests(self) -> None:
        listed = self.poll_for_sync(self.clock(), scheduled=False)
        if listed is not False:
            self.process_history_requests()
        now = self.clock().timestamp()
        priority = self.queue_run_retries(now)
        details = self.queue_requested_enrichment(now)
        if (
            listed
            or priority
            or (details and self.store.meta("listing_error") not in GARMIN_IMPORT_BLOCKERS)
        ):
            self.imports(self.clock().timestamp(), priority)
        self.store.export_pending()
        self.process_health_request()
        self.process_training_request()
        self.process_archive()
        self.backfill_analyses()

    def queue_run_retries(self, now: float) -> tuple[int, ...]:
        queued: list[int] = []
        for activity_id, request in run_retry_requests(self.cfg.data):
            if len(queued) >= self.cfg.batch:
                break
            if self.store.queue_run_retry(activity_id, now):
                queued.append(activity_id)
            request.unlink(missing_ok=True)
        return tuple(queued)

    def poll_for_sync(self, now: datetime, *, scheduled: bool) -> bool | None:
        claim = self.cfg.data / SYNC_CLAIM
        requested = claim.is_file()
        if not requested:
            try:
                (self.cfg.data / SYNC_REQUEST).replace(claim)
                requested = True
            except FileNotFoundError:
                pass
        if not scheduled and not requested:
            return None
        listed = self.poll(now)
        if requested:
            error = None
            if not listed:
                error = self.store.meta("listing_error") or "garmin_backoff"
            with self.store.db:
                self.store.set_meta(
                    "sync_request_result", compact({"at": self.clock().isoformat(), "error": error})
                )
            if listed:
                claim.unlink(missing_ok=True)
        return listed

    def process_history_requests(self) -> bool:
        requested = history_requests(self.cfg.data)
        watermark = self.store.meta("watermark")
        if not requested or watermark is None:
            return True
        if self.store.garmin_retry_at() > self.clock().timestamp():
            return False
        days = max(requested)
        added = None
        error = None
        try:
            added = self.bootstrap(days, before=datetime.fromtimestamp(float(watermark), UTC))
        except AppError as exc:
            error = exc.code
            self.report("history", error)
        with self.store.db:
            self.store.set_meta(
                "history_request_result",
                compact(
                    {"days": days, "at": self.clock().isoformat(), "added": added, "error": error}
                ),
            )
        if error is None:
            for period in requested:
                history_request_path(self.cfg.data, period).unlink(missing_ok=True)
        return error is None

    def process_health_request(self) -> None:
        request = next_health_request(self.cfg.data)
        if request is None:
            return
        marker, end, days = request
        reports = HealthReports(self.cfg, self.health_source, self.clock)
        now = self.clock()
        if end > now.astimezone(reports.zone).date():
            marker.unlink(missing_ok=True)
            return
        try:
            request_id = marker.stat().st_mtime_ns
            missing_only = marker.read_text(encoding="utf-8") == "missing"
        except FileNotFoundError:
            return
        previous = json.loads(self.store.meta("health_sync_result") or "{}")
        same_request = (
            previous.get("request_id") == request_id
            and previous["date"] == end.isoformat()
            and previous["days"] == days
        )
        if same_request and previous["state"] in {"complete", "partial"}:
            marker.unlink(missing_ok=True)
            return
        if same_request and previous.get("retry_at", 0) > now.timestamp():
            self.health_retry_at = previous["retry_at"]
            return
        started = float(previous["started_at"]) if same_request else now.timestamp()
        progress: dict[str, Any] = {
            "date": end.isoformat(),
            "days": days,
            "request_id": request_id,
            "started_at": started,
            "at": now.isoformat(),
            "state": "running",
            "warnings": [],
            "errors": {},
        }
        with self.store.db:
            self.store.set_meta("health_sync_result", compact(progress))
        result = reports.query(
            previous_date(end, days - 1),
            end,
            extra=DETAIL_DATASETS,
            worker_wait=self.wait,
            sync_started=started,
            missing_only=missing_only,
        )
        warnings = result["warnings"]
        retry = result["retry_after_seconds"] or (
            2 if "health_refresh_time_budget" in warnings else 0
        )
        self.health_retry_at = self.clock().timestamp() + retry if retry else 0.0
        errors: dict[str, dict[str, str]] = {}
        for day in result["days"]:
            for dataset, status in day["datasets"].items():
                if error := status.get("error"):
                    errors.setdefault(dataset, {})[day["date"]] = error
        progress.update(
            at=result["as_of"],
            state="waiting" if retry else "partial" if warnings else "complete",
            retry_at=self.health_retry_at,
            warnings=warnings,
            errors=errors,
        )
        with self.store.db:
            self.store.set_meta("health_sync_result", compact(progress))
        if not retry:
            marker.unlink(missing_ok=True)

    def process_archive(self) -> None:
        marker = self.cfg.data / ARCHIVE_REQUEST
        try:
            request_id = marker.stat().st_mtime_ns
        except FileNotFoundError:
            return
        reports = HealthReports(self.cfg, self.health_source, self.clock)
        now = self.clock()
        today = now.astimezone(reports.zone).date()
        progress = json.loads(self.store.meta("archive_result") or "{}")
        previous_request = progress.get("request_id") == request_id
        if progress.get("state") == "complete" or (
            previous_request and progress.get("state") == "partial"
        ):
            marker.unlink(missing_ok=True)
            return
        if previous_request and progress["retry_at"] > now.timestamp():
            self.archive_retry_at = progress["retry_at"]
            return
        if not progress:
            year = today.year - ARCHIVE_YEARS
            first = today.replace(year=year, day=min(today.day, monthrange(year, today.month)[1]))
            until = (today + timedelta(days=1)).isoformat()
            progress = {
                "start": first.isoformat(),
                "end": today.isoformat(),
                "activities_until": until,
                "health_until": until,
                "activities_added": 0,
            }
        elif not previous_request:
            # Revisit unchecked health dates while keeping confirmed data and activity progress.
            progress["health_until"] = (
                date.fromisoformat(progress["end"]) + timedelta(days=1)
            ).isoformat()
            progress.pop("activities_error", None)
            progress.pop("health_errors", None)
        progress.update(request_id=request_id, state="running", retry_at=0, warnings=[])
        self.save_archive(progress)
        first = date.fromisoformat(progress["start"])
        activities_until = date.fromisoformat(progress["activities_until"])
        health_until = date.fromisoformat(progress["health_until"])
        retry = self.store.garmin_retry_at()
        if retry > now.timestamp():
            self.save_archive(
                progress, state="waiting", retry_at=retry, warnings=["garmin_backoff"]
            )
            return
        try:
            if first < activities_until and "activities_error" not in progress:
                start = max(first, activities_until - timedelta(days=ARCHIVE_ACTIVITY_DAYS))
                try:
                    activities = self.source.list_activities(
                        datetime.combine(start, time.min, reports.zone),
                        min(now, datetime.combine(activities_until, time.min, reports.zone)),
                    )
                except AppError as exc:
                    if exc.status not in {400, 403} or exc.retry_after:
                        raise
                    progress["activities_error"] = exc.code
                else:
                    with self.store.db:
                        progress["activities_added"] += self.store_summaries(
                            activities, self.clock().timestamp(), restore_pruned=True
                        )
                        progress["activities_until"] = start.isoformat()
                        self.store.set_meta("archive_result", compact(progress))
                    self.store.export_pending()
            if first < health_until:
                start = max(first, health_until - timedelta(days=ARCHIVE_HEALTH_DAYS))
                result = reports.query(
                    start,
                    health_until - timedelta(days=1),
                    worker_wait=self.wait,
                    missing_only=True,
                )
                warnings = result["warnings"]
                if result["retry_after_seconds"] or "health_refresh_time_budget" in warnings:
                    self.save_archive(
                        progress,
                        state="waiting",
                        warnings=warnings,
                        retry_at=self.clock().timestamp()
                        + (result["retry_after_seconds"] or ARCHIVE_STEP_SECONDS),
                    )
                    return
                if ARCHIVE_STOP_ERRORS.intersection(warnings):
                    self.save_archive(progress, state="partial", warnings=warnings)
                    marker.unlink(missing_ok=True)
                    return
                for day in result["days"]:
                    for dataset, status in day["datasets"].items():
                        if error := status.get("error"):
                            progress.setdefault("health_errors", {})[dataset] = error
                progress["health_until"] = start.isoformat()
                progress["warnings"] = warnings
        except AppError as exc:
            with self.store.db:
                self.store.defer_garmin(self.clock().timestamp(), exc)
            if exc.status in {400, 401, 403} or exc.code in ARCHIVE_STOP_ERRORS:
                self.save_archive(progress, state="partial", warnings=[exc.code])
                marker.unlink(missing_ok=True)
            else:
                retry = max(self.store.garmin_retry_at(), self.clock().timestamp() + 30)
                self.save_archive(progress, state="waiting", retry_at=retry, warnings=[exc.code])
            return
        activities_done = (
            progress["activities_until"] == progress["start"] or "activities_error" in progress
        )
        if activities_done and progress["health_until"] == progress["start"]:
            self.save_archive(progress, state="complete")
            marker.unlink(missing_ok=True)
        else:
            self.save_archive(progress, retry_at=self.clock().timestamp() + ARCHIVE_STEP_SECONDS)

    def save_archive(
        self,
        progress: dict[str, Any],
        *,
        state: str = "running",
        retry_at: float = 0,
        warnings: list[str] | None = None,
    ) -> None:
        coverage = self.store.health_coverage(self.cfg.timezone, progress["start"], progress["end"])
        days = (
            date.fromisoformat(progress["end"]) - date.fromisoformat(progress["start"])
        ).days + 1
        progress["health"] = {
            dataset: {
                "saved": (counts := coverage.get(dataset, {})).get("saved", 0),
                "empty": counts.get("empty", 0),
                "unchecked": days - counts.get("saved", 0) - counts.get("empty", 0),
            }
            for dataset in HISTORY_DATASETS
        }
        if state == "complete" and (
            "activities_error" in progress
            or any(dataset["unchecked"] for dataset in progress["health"].values())
        ):
            state = "partial"
        progress.update(state=state, retry_at=retry_at, at=self.clock().isoformat())
        if warnings is not None:
            progress["warnings"] = warnings
        with self.store.db:
            self.store.set_meta("archive_result", compact(progress))
        self.archive_retry_at = retry_at

    def process_training_request(self) -> None:
        request = next_training_request(self.cfg.data)
        zones_only = request is None
        if zones_only:
            request = next_zone_request(self.cfg.data)
        now = self.clock()
        if request is None:
            return
        shared_retry = self.store.garmin_retry_at()
        zone_retry = float(self.store.meta("zone_queue_retry_at") or 0) if zones_only else 0
        retry_at = max(shared_retry, zone_retry)
        if retry_at > now.timestamp():
            self.training_retry_at = retry_at
            return
        activity_id, marker = request
        run = self.store.run_state(activity_id)
        row = run or self.store.activity_summary(activity_id)
        if row is None:
            marker.unlink(missing_ok=True)
            return
        activity = activity_from_row(row, running=run is not None)
        if not self.analyze(activity, json.loads(row["metrics"] or "{}"), zones_only=zones_only):
            self.training_retry_at = self.store.garmin_retry_at()
            return
        marker.unlink(missing_ok=True)
        if not zones_only:
            zone_request_path(self.cfg.data, activity_id).unlink(missing_ok=True)
        elif next_zone_request(self.cfg.data):
            self.training_retry_at = self.clock().timestamp() + 2
            with self.store.db:
                self.store.set_meta("zone_queue_retry_at", str(self.training_retry_at))

    def backfill_analyses(self) -> None:
        """Complete one bounded step of the historical training analysis backfill."""
        self.analysis_retry_at = 0.0
        now = self.clock().timestamp()
        if self.store.meta("listing_error") in GARMIN_IMPORT_BLOCKERS:
            return  # The next successful poll clears the Garmin block.
        if (retry := self.store.garmin_retry_at()) > now:
            self.analysis_retry_at = retry
            return
        if (
            self.store.import_due(now, 1)
            or self.store.queue_enrichment(
                now, limit=self.cfg.batch, discovered=now - self.cfg.grace
            )
            or self.store.queue_sport_enrichment(now, self.cfg.batch)
        ):
            # Summaries need their FIT recording, which the import also analyzes.
            self.imports(now)
            self.store.export_pending()
        elif row := self.store.next_analysis(now):
            started = self.store.run_state(row["id"]) if row["is_run"] else None
            summary = started or self.store.activity_summary(row["id"])
            if summary is None:
                return
            activity = activity_from_row(summary, running=started is not None)
            if not self.analyze(activity, json.loads(summary["metrics"] or "{}")):
                self.analysis_retry_at = self.store.garmin_retry_at()
                return
        else:
            return
        if self.store.meta("listing_error") in GARMIN_IMPORT_BLOCKERS:
            return  # An import hit an authentication or rate limit block.
        self.analysis_retry_at = max(
            self.store.garmin_retry_at(), self.clock().timestamp() + ARCHIVE_STEP_SECONDS
        )

    def update_efforts(self, limit: int = EFFORT_BATCH) -> int:
        """Cache best efforts for new or corrected recordings; no Garmin request is needed."""
        rows = self.store.pending_efforts(EFFORTS_VERSION, limit)
        with self.store.db:
            for row in rows:
                sport = activity_sport(row["kind"], bool(row["is_run"]), parent=row["parent"])
                found = efforts(json.loads(row["bins"] or "[]"), int(row["bin_s"] or 0), sport)
                self.store.save_efforts(row["id"], EFFORTS_VERSION, found)
        return len(rows)

    def once(self) -> bool:
        now = self.clock()
        listed = self.poll_for_sync(now, scheduled=True) is True
        history_ok = self.process_history_requests() if listed else False
        requested_at = self.clock().timestamp()
        priority = self.queue_run_retries(requested_at)
        self.queue_requested_enrichment(requested_at)
        upstream = self.store.meta("listing_error")
        imported = (
            self.imports(self.clock().timestamp(), priority)
            if listed or upstream not in GARMIN_IMPORT_BLOCKERS
            else False
        )
        self.store.export_pending()
        self.process_health_request()
        self.process_training_request()
        self.process_archive()
        self.backfill_analyses()
        self.update_efforts()
        if self.cfg.workouts.enabled and not self.cfg.workouts.error:
            self.refresh_planner()
        if self.cfg.retain:
            self.store.prune(now.timestamp() - self.cfg.retain * 86400)
        return listed and imported and history_ok

    def personal_records_due(self, service: WorkoutManager) -> bool:
        """Daily, and soon after an activity newer than the last synchronisation."""
        attempt = float(service.meta("personal_records_attempt") or 0)
        elapsed = service.now() - attempt
        if elapsed >= PERSONAL_RECORDS_REFRESH_S:
            return True
        latest = service.rows(
            """SELECT max(started) FROM (SELECT started FROM activities WHERE kind!='pruned'
               UNION ALL SELECT started FROM other_activities)"""
        )
        newest = latest[0][0] if latest and latest[0][0] is not None else 0
        return newest > attempt and elapsed >= PERSONAL_RECORDS_RETRY_S

    def refresh_planner(self) -> None:
        service = WorkoutManager(self.cfg, self.clock)
        try:
            if service.session.status() != "token_saved":
                return
            if (
                service.now() - float(service.meta("event_attempt") or 0)
                >= self.cfg.workouts.event_refresh_s
            ):
                try:
                    refresh_events(service)
                except AppError:
                    pass
            if self.personal_records_due(service):
                try:
                    refresh_garmin_records(service)
                except AppError:
                    pass  # Previously synchronised records stay available.
            previous = float(service.meta("reconcile_attempt") or 0)
            if service.now() - previous >= service.cfg.workouts.event_refresh_s and service.rows(
                "SELECT 1 FROM workout_occurrences WHERE state='published' AND day>=? LIMIT 1",
                (service.today() - timedelta(days=14)).isoformat(),
            ):
                reconcile(service)
        except (AppError, OSError, sqlite3.Error):
            return


def heartbeat(path: Path, phase: str) -> None:
    atomic_write(path, compact({"pid": os.getpid(), "at": utcnow().timestamp(), "phase": phase}))
