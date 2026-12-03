from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from math import ceil
from statistics import mean, median
from time import monotonic, sleep
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppError, Config
from .garmin import Source
from .health_data import (
    DATASETS,
    DETAIL_DATASETS,
    HISTORY_DATASETS,
    UNSUPPORTED_METRICS,
    WEIGH_IN_METRICS,
    WEIGH_IN_TIMESTAMPS,
    WEIGH_IN_VERSION,
    merge_weigh_in,
    metric_definitions,
    weigh_in_time,
)
from .normalize import pace, rounded
from .payload import bounded_activity_report
from .sports import stored_sport
from .store import Store, open_store
from .util import compact, iso_timestamp, parse_time, process_lock

type LiveSource = Callable[[Config, Callable[[float], None]], AbstractContextManager[Source]]
type Cache = dict[tuple[date, str], tuple[float, dict[str, Any] | None]]
DAY = timedelta(days=1)
MAX_HISTORY_DAYS = 90
TREND_METRICS = (
    *WEIGH_IN_METRICS,
    "hrv_nightly_average",
    "resting_heart_rate",
    "resting_or_min_heart_rate",
    "sleep_duration",
    "sleep_score",
    "stress_average",
    "body_battery_latest",
    "steps",
    "respiration_average",
    "spo2_average",
    "vo2_max_generic",
    "vo2_max_cycling",
    "vo2_max_rowing",
)


def calendar_days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=index) for index in range((end - start).days + 1)]


def previous_date(day: date, count: int) -> date:
    return date.fromordinal(max(1, day.toordinal() - count))


def read_health_cache(store: Store, timezone: str, start: date, end: date) -> Cache:
    return {
        (date.fromisoformat(row["day"]), row["dataset"]): (
            row["fetched"],
            json.loads(row["payload"]) if row["payload"] else None,
        )
        for row in store.cached_health(timezone, start.isoformat(), end.isoformat())
    }


def fresh(
    entry: tuple[float, dict[str, Any] | None], dataset: str, day: date, today: date, now: float
) -> bool:
    fetched, result = entry
    if (
        dataset == "weight"
        and result is not None
        and result.get("weigh_in_version") != WEIGH_IN_VERSION
    ):
        # Refetch pre-upgrade weigh-ins while retaining their last known weight.
        return False
    age = (today - day).days
    limit = 300 if age == 0 else 3600 if age == 1 else 7 * 86400
    if result is None:
        limit = min(limit, 86400)
    return 0 <= now - fetched < limit


def needs_health_check(
    entry: tuple[float, dict[str, Any] | None] | None,
    dataset: str,
    day: date,
    today: date,
    now: float,
    sync_started: float | None = None,
) -> bool:
    if entry is None:
        return True
    if dataset == "weight" and sync_started is not None:
        return entry[0] < sync_started
    return not fresh(entry, dataset, day, today, now)


def refresh_ranges(missing: list[date], limit: int) -> Iterator[tuple[date, date]]:
    if not missing:
        return
    last = first = missing[-1]
    for day in reversed(missing[:-1]):
        if (first - day).days != 1 or (last - day).days >= limit:
            yield first, last
            last = day
        first = day
    yield first, last


def status_summary(values: list[float]) -> dict[str, Any]:
    return {
        "sample_count": len(values),
        "mean": rounded(mean(values)) if values else None,
        "median": rounded(median(values)) if values else None,
    }


def statistics(days: list[dict[str, Any]], names: tuple[str, ...]) -> dict[str, Any]:
    split = len(days) // 2
    result = {}
    for name in names:
        early = [day["values"][name] for day in days[:split] if name in day["values"]]
        recent = [day["values"][name] for day in days[split:] if name in day["values"]]
        result[name] = {
            **status_summary(early + recent),
            "earlier_count": len(early),
            "recent_count": len(recent),
            "earlier_mean": rounded(mean(early)) if early else None,
            "recent_mean": rounded(mean(recent)) if recent else None,
            "recent_minus_earlier": rounded(mean(recent) - mean(early))
            if early and recent
            else None,
            "source": "local",
        }
    return result


def comparison(
    day: dict[str, Any], prior: list[dict[str, Any]], key: str, unit: str
) -> dict[str, Any]:
    values = [row["values"][key] for row in prior if key in row["values"]]
    summary = status_summary(values)
    baseline = summary["median"]
    current = day["values"].get(key)
    return {
        "unit": unit,
        "current_garmin_value": current,
        "baseline_median": baseline,
        "baseline_sample_count": summary["sample_count"],
        "difference_from_baseline": rounded(current - baseline)
        if current is not None and len(values) >= 3
        else None,
        "source": "local",
    }


def training_volume(rows: list[Any], start: datetime, end: datetime) -> dict[str, Any]:
    times = [row["timer_s"] for row in rows if row["timer_s"] is not None]
    distances = [row["running_distance_m"] for row in rows if row["running_distance_m"] is not None]
    loads = [
        row["activity_training_load"] for row in rows if row["activity_training_load"] is not None
    ]
    return {
        "source": "local_activity_store",
        "start_time": start.isoformat(),
        "end_time_exclusive": end.isoformat(),
        "activity_count": len(rows),
        "timer_s": rounded(sum(times)) if times else None,
        "timer_activity_count": len(times),
        "run_count": sum(row["is_run"] for row in rows),
        "running_distance_m": rounded(sum(distances)) if distances else None,
        "distance_run_count": len(distances),
        "activity_training_load_sum": rounded(sum(loads)) if loads else None,
        "load_activity_count": len(loads),
    }


class HealthReports:
    def __init__(
        self,
        config: Config,
        source: LiveSource,
        clock: Callable[[], datetime],
        get_run: Callable[[int], dict[str, Any]] | None = None,
    ):
        self.config = config
        self.source = source
        self.clock = clock
        self.get_run = get_run
        self.zone = ZoneInfo(config.timezone)

    @contextmanager
    def stored(self) -> Iterator[Store | None]:
        if not (self.config.data / "analyzer.sqlite3").is_file():
            yield None
        else:
            with open_store(self.config.data) as store:
                yield store

    def day(self, value: str | None) -> date:
        today = self.clock().astimezone(self.zone).date()
        try:
            day = date.fromisoformat(value) if value is not None else today
        except ValueError:
            raise AppError("invalid_health_date") from None
        if day > today:
            raise AppError("future_health_date")
        return day

    def load_cache(self, start: date, end: date) -> Cache:
        with self.stored() as store:
            return read_health_cache(store, self.config.timezone, start, end) if store else {}

    def query(
        self,
        start: date,
        end: date,
        *,
        extra: tuple[str, ...] = (),
        include_series: bool = False,
        historical_resting_heart_rate: bool = False,
        worker_wait: Callable[[float], None] | None = None,
        sync_started: float | None = None,
        missing_only: bool = False,
    ) -> dict[str, Any]:
        now = self.clock()
        today = now.astimezone(self.zone).date()
        now_s = now.timestamp()
        dates = calendar_days(start, end)
        cache = self.load_cache(start, end)
        requested = HISTORY_DATASETS + extra

        def requested_days(dataset: str) -> list[date]:
            if dataset in HISTORY_DATASETS or (
                dataset == "heart_rate" and historical_resting_heart_rate
            ):
                return dates
            return [end]

        def needs_check(day: date, dataset: str) -> bool:
            entry = cache.get((day, dataset))
            if missing_only:
                return entry is None
            return needs_health_check(entry, dataset, day, today, now_s, sync_started)

        def jobs() -> list[tuple[str, date, date]]:
            ordered = (
                ("weight", *(name for name in requested if name != "weight"))
                if sync_started is not None
                else requested
            )
            return [
                (dataset, first, last)
                for dataset in ordered
                for first, last in refresh_ranges(
                    [day for day in requested_days(dataset) if needs_check(day, dataset)],
                    DATASETS[dataset].range_days,
                )
            ]

        failures: dict[tuple[date, str], str] = {}
        warnings: set[str] = set()
        retry = None
        if worker_wait is not None:
            # Dashboard requests are already running inside the worker lock.
            failures, warnings, retry = self.refresh(cache, jobs(), worker_wait)
        elif jobs():
            try:
                with process_lock(self.config.data / ".worker.lock"):
                    cache = self.load_cache(start, end)
                    failures, warnings, retry = self.refresh(cache, jobs())
            except AppError as exc:
                if exc.code != "worker_lock_busy":
                    raise
                warnings.add(exc.code)
                retry = 2

        # Include exact resting heart rate from earlier single-day queries in history and baselines.
        datasets = tuple(dict.fromkeys((*requested, "heart_rate")))
        output = []
        for day in dates:
            row: dict[str, Any] = {
                "date": day.isoformat(),
                "day_in_progress": day == today,
                "values": {},
                "timestamps": {},
                "datasets": {},
            }
            if include_series:
                row["series"] = {}
            for dataset in datasets:
                entry = cache.get((day, dataset))
                error = failures.get((day, dataset))
                wanted = dataset in requested and day in requested_days(dataset)
                status: dict[str, Any] = {"status": "unavailable" if wanted else "not_requested"}
                if entry:
                    fetched, data = entry
                    current = fresh(entry, dataset, day, today, self.clock().timestamp())
                    status = {
                        "status": ("available" if current else "stale")
                        if data
                        else ("missing" if current else "unavailable"),
                        "fetched_at": datetime.fromtimestamp(fetched, UTC).isoformat(),
                    }
                    if data:
                        row["values"].update(data["values"])
                        row["timestamps"].update(data["timestamps"])
                        if dataset == "weight":
                            for key, stamp in WEIGH_IN_TIMESTAMPS.items():
                                if key in data["values"] and (when := weigh_in_time(data, key)):
                                    row["timestamps"][stamp] = when
                        if data.get("sleep_window_confirmed"):
                            row["sleep_window_confirmed"] = True
                        if include_series:
                            row["series"].update(data["series"])
                if error:
                    status["error"] = error
                row["datasets"][dataset] = status
            output.append(row)
        return {
            "source": "garmin_personal_api",
            "timezone": self.config.timezone,
            "as_of": self.clock().isoformat(),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "metric_definitions": metric_definitions(datasets),
            "unsupported_metrics": UNSUPPORTED_METRICS,
            "warnings": sorted(warnings),
            "retry_after_seconds": retry,
            "days": output,
        }

    def refresh(
        self,
        cache: Cache,
        jobs: list[tuple[str, date, date]],
        worker_wait: Callable[[float], None] | None = None,
    ) -> tuple[dict[tuple[date, str], str], set[str], int | None]:
        failures: dict[tuple[date, str], str] = {}
        warnings: set[str] = set()
        if not jobs:
            return failures, warnings, None
        with self.stored() as store:
            retry_at = store.garmin_retry_at() if store else 0
        if (left := ceil(retry_at - self.clock().timestamp())) > 0:
            return failures, {"garmin_backoff"}, left
        deadline = monotonic() + 50

        def wait(seconds: float) -> None:
            if monotonic() + seconds >= deadline:
                raise AppError("health_refresh_time_budget")
            if worker_wait is not None:
                worker_wait(seconds)
            elif seconds:
                sleep(seconds)

        config = replace(self.config, timeout=min(self.config.timeout, 5))
        forbidden: set[str] = set()
        with self.source(config, wait) as source:
            for dataset, start, end in jobs:
                days = calendar_days(start, end)
                if dataset in forbidden:
                    failures.update({(day, dataset): "garmin_http_403" for day in days})
                    continue
                try:
                    wait(0)
                    fetched = source.health(dataset, start, end)
                except AppError as exc:
                    if exc.status == 404 and dataset not in HISTORY_DATASETS:
                        fetched = {}
                    else:
                        warnings.add(exc.code)
                        failures.update({(day, dataset): exc.code for day in days})
                        if exc.retry_after or exc.status == 429:
                            now = self.clock().timestamp()
                            with open_store(self.config.data, write=True) as store, store.db:
                                store.defer_garmin(now, exc)
                                return failures, warnings, ceil(store.garmin_retry_at() - now)
                        if exc.status == 403:
                            forbidden.add(dataset)
                        if exc.status == 401 or exc.code in {
                            "health_refresh_time_budget",
                            "garmin_connection_error",
                            "garmin_token_expired",
                            "garmin_cache_io_error",
                            "missing_garmin_api_key",
                        }:
                            break
                        continue
                at = self.clock().timestamp()
                records = []
                for day in days:
                    key = day.isoformat()
                    data = fetched.get(key)
                    # A sparse upstream response must not erase a previously seen measurement.
                    if data is None and cache.get((day, dataset), (0, None))[1] is not None:
                        warnings.add("missing_previously_recorded_health_data")
                        failures[day, dataset] = "missing_previously_recorded_health_data"
                        continue
                    if dataset == "weight" and data is not None:
                        previous = cache.get((day, dataset), (0, None))[1]
                        data = {
                            **data,
                            "values": dict(data["values"]),
                            "timestamps": dict(data["timestamps"]),
                            "weigh_in_version": WEIGH_IN_VERSION,
                        }
                        if previous is not None:
                            merge_weigh_in(data, previous)
                    cache[day, dataset] = (at, data)
                    records.append(
                        (self.config.timezone, key, dataset, at, compact(data) if data else None)
                    )
                if records:
                    with open_store(self.config.data, write=True) as store, store.db:
                        store.save_health(records)
        return failures, warnings, None

    def get_daily_health(self, day: str | None) -> dict[str, Any]:
        target = self.day(day)
        result = self.query(target, target, extra=DETAIL_DATASETS, include_series=True)
        result["day"] = result.pop("days")[0]
        result["missing_metrics"] = sorted(
            result["metric_definitions"].keys() - result["day"]["values"].keys()
        )
        return result

    def get_health_history(self, start: str, end: str) -> dict[str, Any]:
        first, last = self.day(start), self.day(end)
        if not 0 <= (last - first).days < MAX_HISTORY_DAYS:
            raise AppError("invalid_health_date_range")
        result = self.query(first, last)
        result["statistics"] = statistics(result["days"], TREND_METRICS)
        return result

    def get_recovery_status(self, day: str | None, baseline_days: int) -> dict[str, Any]:
        target = self.day(day)
        result = self.query(
            previous_date(target, baseline_days),
            target,
            extra=("heart_rate",),
            historical_resting_heart_rate=True,
        )
        days = result.pop("days")
        current, prior = days[-1], days[:-1]
        start = datetime.combine(previous_date(target, 7), time.min, self.zone)
        end = datetime.combine(target, time.min, self.zone)
        with self.stored() as store:
            rows = store.training_activities(start.timestamp(), end.timestamp()) if store else []
        result.update(
            {
                "day": current,
                "baseline_days": baseline_days,
                "comparisons": {
                    "hrv_nightly_average": comparison(current, prior, "hrv_nightly_average", "ms"),
                    "resting_heart_rate": comparison(current, prior, "resting_heart_rate", "bpm"),
                    "resting_or_min_heart_rate": comparison(
                        current, prior, "resting_or_min_heart_rate", "bpm"
                    ),
                },
                "recent_sleep": statistics(days[-7:], ("sleep_duration", "sleep_score")),
                "baseline_trends": statistics(
                    prior,
                    ("hrv_nightly_average", "resting_heart_rate", "resting_or_min_heart_rate"),
                ),
                "recent_training_volume": training_volume(rows, start, end),
            }
        )
        return result

    def get_training_context(self, activity_id: int, lookback_days: int) -> dict[str, Any]:
        run_result: dict[str, Any] = (
            self.get_run(activity_id) if self.get_run else {"source": "unavailable"}
        )
        report = run_result.get("report")
        source = run_result["source"]
        running = report is not None
        sport = "running"
        recording = None
        if report:
            start = parse_time(report["start_time"]).astimezone(self.zone)
            kind = report["activity_type"]
            metrics = {
                name: entry["value"]
                for name, entry in report["metrics"].items()
                if entry["value"] is not None
            }
        else:
            with self.stored() as store:
                run = store.run_state(activity_id) if store else None
                row = run or (store.activity_summary(activity_id) if store else None)
            if row is None:
                raise AppError("training_activity_not_found")
            source = "stored"
            running = run is not None
            sport = stored_sport(row, is_run=running)
            start = datetime.fromtimestamp(row["started"], self.zone)
            kind = row["kind"]
            metrics = json.loads(row["metrics"] or "{}")
            if row["payload"] and not running:
                recording = bounded_activity_report(json.loads(row["payload"]), 45 * 1024)
                metrics.update(recording["metrics"])
        started = start.astimezone(UTC)
        elapsed = metrics.get("elapsed_s")
        ended = (
            started + timedelta(seconds=elapsed)
            if elapsed is not None and elapsed > 0 and elapsed >= metrics.get("timer_s", 0)
            else None
        )
        day = start.date()
        first = previous_date(day, lookback_days)
        result = self.query(
            first,
            self.day(day.isoformat()),
            extra=DETAIL_DATASETS,
            include_series=True,
        )
        days = result.pop("days")
        current = days.pop()
        for prior in days:
            prior.pop("series", None)
        cutoff = datetime.combine(day, time.min, self.zone)
        earliest = datetime.combine(first, time.min, self.zone)
        with self.stored() as store:
            activities = (
                store.training_activities(earliest.timestamp(), cutoff.timestamp()) if store else []
            )
            has_analysis = bool(store and store.activity_analysis_ids({activity_id}))
            execution = store.training_analysis(activity_id) if store and not running else None
        zones = execution.get("zones") if execution else None
        result.update(
            {
                "activity": {
                    "activity_id": activity_id,
                    "activity_type": kind,
                    "sport": sport,
                    "source": source,
                    "start_time": start.isoformat(),
                    "end_time": ended.astimezone(self.zone).isoformat() if ended else None,
                    "outcome_metrics": metrics,
                    "activity_analysis_available": has_analysis,
                    "average_pace_s_per_km": pace(metrics.get("speed_mps")) if running else None,
                    **(
                        {
                            "recording": recording,
                            "recording_status": (
                                "summary_only"
                                if recording is None
                                else "partial"
                                if recording["partial"]
                                else "available"
                            ),
                            "heart_rate_zones": (
                                {
                                    "profile": zones["sport"],
                                    "profile_checked_at": iso_timestamp(zones["fetched"]),
                                    "zone_floors_bpm": zones["floors"],
                                    "recorded_seconds": zones["seconds"],
                                    "timer_s": zones["timer_s"],
                                }
                                if zones and zones["seconds"] is not None
                                else None
                            ),
                            "workout_execution": {
                                "matched_laps": execution["matched_laps"][:40],
                                "matched_laps_omitted": max(0, len(execution["matched_laps"]) - 40),
                            }
                            if execution and execution.get("matched_laps")
                            else None,
                        }
                        if not running
                        else {}
                    ),
                },
                "lookback_days": lookback_days,
                "prior_days": days,
                "prior_training_volume": training_volume(activities, earliest, cutoff),
                "activity_day": partition_day(current, started, ended),
                "temporal_caveat": "Timing uses measurement, sleep-end or Garmin summary-creation timestamps. A pre-start cache timestamp is direct evidence of availability. Other historical sync/visibility cannot be reconstructed. Whole-day aggregates can include training and later data.",
            }
        )
        return result


def partition_day(day: dict[str, Any], start: datetime, end: datetime | None) -> dict[str, Any]:
    partitions: dict[str, list[dict[str, Any]]] = {
        "before_start": [],
        "during_activity": [],
        "after_end": [],
        "at_or_after_start_end_unknown": [],
    }
    unknown = dict(day["values"])

    def place(values: dict[str, Any], stamped: str, basis: str) -> None:
        if not values:
            return
        at = parse_time(stamped)
        period = (
            "before_start"
            if at < start
            else "at_or_after_start_end_unknown"
            if end is None
            else "after_end"
            if at >= end
            else "during_activity"
        )
        partitions[period].append(
            {"timestamp": stamped, "timestamp_basis": basis, "values": values}
        )

    for stamp, names in (
        ("hrv_summary_created", tuple(key for key in unknown if key.startswith("hrv_"))),
        ("hrv_sleep_end", ("hrv_nightly_average",)),
        (
            "sleep_end",
            tuple(key for key in unknown if key.startswith("sleep_"))
            if day.get("sleep_window_confirmed")
            else (),
        ),
        ("respiration_latest", ("respiration_latest",)),
        ("spo2_latest", ("spo2_latest",)),
        ("spo2_report_latest", ("spo2_report_latest",)),
    ):
        if at := day["timestamps"].get(stamp):
            place({name: unknown.pop(name) for name in names if name in unknown}, at, stamp)
    weigh_ins: dict[str, dict[str, Any]] = {}
    for key, stamp in WEIGH_IN_TIMESTAMPS.items():
        if key in unknown and (at := day["timestamps"].get(stamp)):
            weigh_ins.setdefault(at, {})[key] = unknown.pop(key)
    for at, values in weigh_ins.items():
        place(values, at, "weight_measured_at")
    for name, series in day.get("series", {}).items():
        for at, reading in series["points"]:
            place({name: reading}, at, "garmin_recording")
    return {
        "date": day["date"],
        "day_in_progress": day["day_in_progress"],
        "datasets": day["datasets"],
        "datasets_cached_before_start": [
            name
            for name, meta in day["datasets"].items()
            if meta["status"] in {"available", "stale"} and parse_time(meta["fetched_at"]) < start
        ],
        "whole_day_or_unknown_time": unknown,
        "series_units": {name: series["unit"] for name, series in day.get("series", {}).items()},
        **{
            period: sorted(entries, key=lambda entry: entry["timestamp"])
            for period, entries in partitions.items()
        },
    }
