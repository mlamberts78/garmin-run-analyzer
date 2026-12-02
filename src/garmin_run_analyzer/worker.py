from __future__ import annotations

import json
import logging
import os
from calendar import monthrange
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .config import AppError, Config
from .fit import FitRun, parse_activity
from .garmin import Activity, Run, Source, garmin_source
from .health import HealthReports, LiveSource, previous_date
from .health_data import DETAIL_DATASETS, HISTORY_DATASETS
from .normalize import Metrics
from .payload import build, build_activity
from .store import Store
from .training import friel_floors, time_in_zones, workout_laps, zone_sport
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
ARCHIVE_STOP_ERRORS = {"garmin_http_401", "garmin_token_expired", "missing_garmin_api_key"}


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
        )

    def imports(self, now: float, priority_ids: tuple[int, ...] = ()) -> bool:
        if self.store.garmin_retry_at() > now:
            return False
        successful = True
        for row in self.store.import_due(now, self.cfg.batch, priority_ids):
            self.wait(0)
            running = bool(row["is_run"])
            activity = (Run if running else Activity)(
                row["id"],
                row["kind"],
                datetime.fromtimestamp(row["started"], UTC),
                json.loads(row["metrics"]),
            )
            expired = now >= row["discovered"] + self.cfg.grace
            details = json.loads(row["details"]) if row["details"] is not None else None
            fit = None
            warnings = []
            stage = "details"
            failure: tuple[str | None, str | None] = (None, None)
            try:
                if details is None:
                    try:
                        details = self.source.details(
                            activity.id, activity_kind=None if running else activity.kind
                        )
                    except AppError as exc:
                        if not expired or exc.status in {401, 403, 429} or exc.retry_after:
                            raise
                        warnings.append("details_unavailable")
                        failure = (stage, exc.code)
                        self.report(stage, exc.code)
                    else:
                        with self.store.db:
                            self.store.save_details(activity.id, details, running=running)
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
            with self.store.db:
                if isinstance(activity, Run):
                    self.store.finish(
                        activity.id,
                        self.clock().timestamp(),
                        self.payload(activity, details or {}, fit, warnings),
                        failure=failure,
                    )
                else:
                    payload = build_activity(
                        activity, details or {}, fit, self.cfg.bin_seconds, warnings
                    )
                    self.store.finish_activity(activity.id, payload, failure)
        return successful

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
        if request is None or self.store.garmin_retry_at() > now.timestamp():
            return
        activity_id, marker = request
        run = self.store.run_state(activity_id)
        row = run or self.store.activity_summary(activity_id)
        if row is None:
            marker.unlink(missing_ok=True)
            return
        running = run is not None
        activity = (Run if running else Activity)(
            activity_id, row["kind"], datetime.fromtimestamp(row["started"], UTC), {}
        )
        errors: dict[str, str] = {}
        rate_limited = False

        def fetch[T](label: str, action: Callable[[], T]) -> T | None:
            nonlocal rate_limited
            if rate_limited:
                return None
            try:
                self.wait(0)
                return action()
            except AppError as exc:
                if label != "workout" or exc.status != 404:
                    errors[label] = exc.code
                if exc.status == 429 or exc.retry_after:
                    with self.store.db:
                        self.store.defer_garmin(self.clock().timestamp(), exc)
                    rate_limited = True
                return None

        snapshot = json.loads(self.store.meta("heart_rate_zones_snapshot") or "null")
        max_age = 900 if snapshot and snapshot.get("error") else 86400
        if (
            snapshot is None
            or "running_reference" not in snapshot
            or not 0 <= now.timestamp() - snapshot["fetched"] < max_age
        ):
            snapshot = None
            if (settings := fetch("zones", self.source.heart_rate_zones)) is not None:
                profiles, running_reference = settings
                snapshot = {
                    "fetched": self.clock().timestamp(),
                    "profiles": profiles,
                    "running_reference": running_reference,
                }
            elif not rate_limited and errors.get("zones") in {"garmin_http_401", "garmin_http_403"}:
                snapshot = {
                    "fetched": self.clock().timestamp(),
                    "profiles": {},
                    "running_reference": {},
                    "error": errors["zones"],
                }
            if snapshot is not None:
                with self.store.db:
                    self.store.set_meta("heart_rate_zones_snapshot", compact(snapshot))
        if snapshot and snapshot.get("error"):
            errors["zones"] = snapshot["error"]
        plans = (
            []
            if zones_only
            else (fetch("workout", lambda: self.source.workouts(activity_id)) or [])
        )
        sport = zone_sport(activity.kind, running)
        zones = None
        profiles = snapshot["profiles"] if snapshot else {}
        selected = sport if sport in profiles else "DEFAULT"
        friel: dict[str, Any] | None = None
        if running:
            reference = snapshot["running_reference"] if snapshot else {}
            lthr = reference.get("lthr_bpm")
            source = "garmin_profile"
            floors = friel_floors(lthr, reference) if lthr is not None else []
            if not floors:
                source = "garmin_activity"
                lthr = fetch(
                    "lactate_threshold", lambda: self.source.activity_lactate_threshold(activity_id)
                )
                floors = friel_floors(lthr, reference) if lthr is not None else []
            if floors:
                friel = {
                    "lthr_bpm": lthr,
                    "max_bpm": reference.get("max_bpm"),
                    "resting_bpm": reference.get("resting_bpm"),
                    "source": source,
                    "floors": floors,
                    "seconds": None,
                    "timer_s": None,
                }
        fit = (
            fetch("recording", lambda: self.fetch_fit(activity))
            if selected in profiles or plans or friel
            else None
        )
        if snapshot and selected in profiles:
            floors = profiles[selected]
            zones = {
                "sport": selected,
                "fetched": snapshot["fetched"],
                "floors": floors,
                "seconds": time_in_zones(fit, floors) if fit else None,
                "timer_s": fit.summary["timer_s"] if fit else None,
            }
        if friel and fit:
            friel["seconds"] = time_in_zones(fit, friel["floors"])
            friel["timer_s"] = fit.summary["timer_s"]
        if not zones_only and "activity_training_load" not in json.loads(row["metrics"] or "{}"):
            details = fetch(
                "activity",
                lambda: self.source.details(
                    activity_id, activity_kind=None if running else activity.kind
                ),
            )
            if details:
                with self.store.db:
                    self.store.fill_training_metrics(activity_id, details, running=running)
                self.store.export_pending()
        if not rate_limited:
            report = {
                "checked_at": now.isoformat(),
                "zones": zones,
                "workouts": plans,
                "matched_laps": workout_laps(fit, plans) if fit else [],
                "errors": errors,
            }
            previous = self.store.training_analysis(activity_id)
            if previous and zones_only:
                previous_errors = {
                    key: value
                    for key, value in previous["errors"].items()
                    if key not in {"zones", "recording"}
                }
                report.update(
                    workouts=previous["workouts"],
                    matched_laps=previous["matched_laps"],
                    errors={**previous_errors, **errors},
                )
            if previous and (zones is None or not zones["seconds"] or not sum(zones["seconds"])):
                report["zones"] = previous["zones"] or zones
            if running:
                last_friel = previous.get("friel") if previous else None
                if last_friel and (
                    friel is None
                    or any(last_friel["seconds"] or ())
                    and not any(friel["seconds"] or ())
                ):
                    friel = last_friel
                report["friel"] = friel
            with self.store.db:
                self.store.save_training_analysis(activity_id, now.timestamp(), report)
            marker.unlink(missing_ok=True)
            if not zones_only:
                zone_request_path(self.cfg.data, activity_id).unlink(missing_ok=True)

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
        if self.cfg.retain:
            self.store.prune(now.timestamp() - self.cfg.retain * 86400)
        return listed and imported and history_ok


def heartbeat(path: Path, phase: str) -> None:
    atomic_write(path, compact({"pid": os.getpid(), "at": utcnow().timestamp(), "phase": phase}))
