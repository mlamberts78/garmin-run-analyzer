from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from .aerobic import aerobic_efficiency, period_rows
from .config import AppError
from .health import comparison, read_health_cache, statistics
from .intelligence import aerobic_sample, classify, distribution, running_surface, weekly_volume
from .planner_events import event_context
from .planner_preferences import rule_for_day
from .planner_reconciliation import reconciliation_status
from .records import compact_overview
from .sports import stored_sport
from .store import Store, open_store
from .util import iso_timestamp
from .workout_model import (
    SPORT_TARGETS,
    StructuredWorkout,
    local_day,
    sport_capabilities,
    workout_summary,
)

if TYPE_CHECKING:
    from .workout_service import WorkoutManager

RECOVERY_METRICS = ("hrv_nightly_average", "resting_heart_rate", "sleep_duration", "sleep_score")


def volume_metric(summaries: list[dict[str, Any]], unit: str) -> dict[str, Any]:
    exact, estimated, partial = 0, 0, 0
    known, low, high = 0.0, 0.0, 0.0
    unresolved = 0
    for summary in summaries:
        value = summary[f"exact_{unit}"]
        span = summary[f"estimated_{unit}"]
        available = summary[f"calculable_{unit}"]
        if value is not None:
            exact += 1
            known += value
            low += value
            high += value
        elif span is not None:
            estimated += 1
            known += (span[0] + span[1]) / 2
            low += span[0]
            high += span[1]
        else:
            unresolved += 1
            if available is not None:
                known += available
                partial += 1
    state = (
        "empty"
        if not summaries
        else "unavailable"
        if unresolved == len(summaries) and not partial
        else "partial"
        if unresolved
        else "estimated"
        if estimated
        else "exact"
    )
    return {
        "value": round(known, 1) if state in {"exact", "estimated"} else None,
        "known_or_estimated_parts": round(known, 1) if exact or estimated or partial else None,
        "range": [round(low, 1), round(high, 1)] if state == "estimated" else None,
        "quality": state,
        "exact_workouts": exact,
        "estimated_workouts": estimated,
        "unresolved_workouts": unresolved,
    }


def planned_volume(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name in ("committed", "optional", "choices", "unselected"):
        items = [item for item in sessions if item["bucket"] == name]
        by_sport = {}
        for sport in SPORT_TARGETS:
            workouts = [item["summary"] for item in items if item["sport"] == sport]
            if not workouts:
                continue
            times = {
                key: sum(item["planned_intensity_s"][key] for item in workouts)
                for key in ("easy", "moderate", "high", "unclassified")
            }
            unknown = sum(item["intensity_duration_unresolved_steps"] for item in workouts)
            by_sport[sport] = {
                "sessions": len(workouts),
                "distance_m": volume_metric(workouts, "distance_m"),
                "duration_s": volume_metric(workouts, "duration_s"),
                "planned_intensity_s": times,
                "intensity_unresolved_steps": unknown,
                "intensity_source": "planned_step_purpose_sport_references_and_workout_classification",
            }
        result[name] = {
            "by_sport": by_sport,
            "total_duration_s": volume_metric([item["summary"] for item in items], "duration_s"),
        }
    return result


def review_recovery(store: Store, timezone: str, end: date) -> dict[str, Any]:
    start = end - timedelta(days=28)
    cache = read_health_cache(store, timezone, start, end)
    days: list[dict[str, Any]] = [{"values": {}} for _ in range(29)]
    fetched = 0.0
    for (day, _), (at, entry) in sorted(cache.items(), key=lambda item: item[1][0]):
        if not entry:
            continue
        selected = {
            key: value
            for key in RECOVERY_METRICS
            if type(value := entry["values"].get(key)) in {int, float}
        }
        if selected:
            days[(day - start).days]["values"].update(selected)
            fetched = max(fetched, at)
    return {
        "source": "local_garmin_health_cache",
        "latest_fetch": iso_timestamp(fetched) if fetched else None,
        "baseline": {
            key: comparison(days[-1], days[:-1], key, unit)
            for key, unit in (("hrv_nightly_average", "ms"), ("resting_heart_rate", "bpm"))
        },
        "recent": statistics(days[-7:], RECOVERY_METRICS),
    }


def recorded_total(items: list[dict[str, Any]], key: str) -> dict[str, Any]:
    values = [item[key] for item in items if item.get(key) is not None]
    return {
        "recorded_sum": round(sum(values), 2) if values else None,
        "measured": len(values),
        "activities": len(items),
    }


def workout_counts() -> dict[str, dict[str, int]]:
    return {
        "required": {"planned": 0, "completed": 0, "remaining": 0, "not_completed": 0},
        "optional": {"planned": 0, "completed": 0},
    }


def adherence(
    remote: list[dict[str, Any]],
    local: list[dict[str, Any]],
    activities: list[dict[str, Any]],
    today: date,
) -> dict[str, Any]:
    """Separate planned-workout adherence from total completed volume.

    Counts use the sport of the planned workout. Volumes use the linked activities.
    Only existing associations count as completions; unlinked activities are additional.
    Cancelled sessions, open choices and unselected alternatives are left out.
    """
    by_id = {item["activity_id"]: item for item in activities}
    sports: dict[str, dict[str, Any]] = {}
    linked: dict[str, list[dict[str, Any]]] = {}
    sessions = [
        (
            item.get("sport", "running"),
            item.get("role") == "optional",
            item["status"] in {"completed", "partially_completed"},
            item["date"],
            item["activity_id"],
        )
        for item in remote
        if item["status"] != "cancelled"
    ] + [
        (
            item["workout"]["sport_type"],
            item["role"] == "optional",
            item["activity_id"] is not None,
            item["day"],
            item["activity_id"],
        )
        for item in local
        if item["state"] == "planned"
    ]
    for sport, optional, done, day, activity_id in sessions:
        counts = sports.setdefault(sport, workout_counts())
        group = counts["optional" if optional else "required"]
        group["planned"] += 1
        if done:
            group["completed"] += 1
        elif not optional:
            group["remaining" if day >= today.isoformat() else "not_completed"] += 1
        if activity_id in by_id:
            activity = by_id[activity_id]
            linked.setdefault(activity["sport"], []).append(activity)
    linked_ids = {item[4] for item in sessions if item[4] is not None}
    additional: dict[str, list[dict[str, Any]]] = {}
    for activity in activities:
        if activity["activity_id"] not in linked_ids:
            additional.setdefault(activity["sport"], []).append(activity)
    result = {}
    for sport in sorted({*sports, *linked, *additional}):
        result[sport] = {
            **sports.get(sport, workout_counts()),
            **{
                name: {
                    "sessions": len(group.get(sport, [])),
                    "distance_m": recorded_total(group.get(sport, []), "distance_m"),
                    "duration_s": recorded_total(group.get(sport, []), "duration_s"),
                }
                for name, group in (("according_to_plan", linked), ("additional", additional))
            },
        }
    return {"by_sport": result, "source": "existing_workout_associations"}


def activity_review(
    service: WorkoutManager,
    start: date,
    end: date,
    *,
    performance: bool = False,
    activity_limit: int | None = 15,
) -> dict[str, Any]:
    first = datetime.combine(start, time.min, service.zone).timestamp()
    last = datetime.combine(end + timedelta(days=1), time.min, service.zone).timestamp()
    if not (service.cfg.data / "analyzer.sqlite3").is_file():
        return {
            "by_sport": {},
            "total_duration_s": None,
            "recent_activities": [],
            "recovery": None,
            "coverage": "unavailable",
            **({"performance": None} if performance else {}),
        }
    with open_store(service.cfg.data) as store:
        records = store.activities_between(first, last)
        by_sport: dict[str, list[dict[str, Any]]] = {}
        intensity = []
        activities = []
        for row in records:
            sport = stored_sport(row)
            metrics = json.loads(row["metrics"] or "{}")
            activity = {
                "activity_id": row["id"],
                "sport": sport,
                "type": row["kind"],
                "started_at": datetime.fromtimestamp(row["started"], service.zone).isoformat(),
                "distance_m": metrics.get("distance_m"),
                "duration_s": metrics.get("timer_s"),
                "speed_mps": metrics.get("speed_mps"),
                "heart_rate_bpm": metrics.get("heart_rate_bpm"),
                "power_w": metrics.get("power_w"),
                "stroke_rate_spm": metrics.get("stroke_rate_spm"),
                "training_load": metrics.get("activity_training_load"),
            }
            by_sport.setdefault(sport, []).append(activity)
            activities.append(activity)
            if row["is_run"]:
                intensity.append(
                    (json.loads(row["friel"]) if row["friel"] else None, metrics.get("timer_s"))
                )
        checked = float(store.meta("watermark") or 0)
        recovery_day = min(end, service.today())
        recovery = review_recovery(store, service.cfg.timezone, recovery_day)
        complete = checked >= min(last, service.now()) and not store.meta("lookback_gap")

        return {
            "by_sport": {
                sport: {
                    "sessions": len(items),
                    **{
                        key: recorded_total(items, key)
                        for key in ("distance_m", "duration_s", "training_load")
                    },
                }
                for sport, items in by_sport.items()
            },
            "total_duration_s": recorded_total(
                [item for item in activities if item["sport"] in SPORT_TARGETS], "duration_s"
            ),
            "training_load": recorded_total(activities, "training_load"),
            "running_friel_zones": asdict(distribution(intensity)),
            "recent_activities": activities[:activity_limit],
            "recovery": recovery,
            **(
                {"performance": performance_summary(service, store, records, start, recovery_day)}
                if performance
                else {}
            ),
            "last_activity_poll": iso_timestamp(checked) if checked else None,
            "coverage": "checked_through_reporting_cutoff" if complete else "partial_or_unchecked",
        }


def performance_summary(
    service: WorkoutManager, store: Store, records: list[sqlite3.Row], start: date, end: date
) -> dict[str, Any]:
    steady: dict[str, dict[str, Any]] = {}
    latest = longest = threshold = threshold_pace = None
    for row in records:
        if not row["is_run"]:
            continue
        metrics = json.loads(row["metrics"] or "{}")
        measured = {
            "activity_id": row["id"],
            "started_at": iso_timestamp(row["started"]),
            "source": "stored_activity",
        }
        if latest is None:
            latest = measured | {
                key: metrics[key]
                for key in (
                    "cadence_spm",
                    "step_length_m",
                    "ground_contact_ms",
                    "vertical_oscillation_mm",
                    "vertical_ratio_pct",
                )
                if key in metrics
            }
        if (value := metrics.get("distance_m")) is not None and (
            longest is None or value > longest["distance_m"]
        ):
            longest = measured | {"distance_m": value}
        reference = json.loads(row["friel"] or "null")
        if threshold is None and reference and reference.get("lthr_bpm") is not None:
            threshold = {
                key: reference.get(key) for key in ("lthr_bpm", "source", "effective", "confidence")
            }
        if threshold_pace is None and (speed := row["threshold_speed_mps"]):
            threshold_pace = measured | {
                "pace_s_per_km": round(1000 / speed, 1),
                "source": "garmin_activity",
            }
        surface = running_surface(row["kind"])
        analysis = {
            "friel": reference,
            "interval_workout": row["interval_workout"],
            "race": row["race"],
            "workouts": [item for item in json.loads(row["workouts"] or "[]") if item.get("steps")],
        }
        sample = aerobic_sample(
            json.loads(row["trend"] or "{}"), classify(row["kind"], metrics, analysis)
        )
        if sample is not None and surface not in steady:
            pace, heart, drift = sample
            steady[surface] = measured | {
                "pace_s_per_km": round(pace, 1),
                "heart_rate_bpm": round(heart, 1),
                "speed_hr_decoupling_pct": drift,
            }
    cache = read_health_cache(store, service.cfg.timezone, start, end)
    vo2 = next(
        (
            {
                "date": day.isoformat(),
                "value_ml_kg_min": entry["values"]["vo2_max_generic"],
                "fetched_at": iso_timestamp(at),
                "source": "garmin_health_cache",
            }
            for (day, _), (at, entry) in sorted(cache.items(), reverse=True)
            if entry and "vo2_max_generic" in entry["values"]
        ),
        None,
    )
    return {
        "latest_running_dynamics": latest,
        "longest_run": longest,
        "lactate_threshold": threshold,
        "threshold_pace": threshold_pace,
        "latest_steady_run_by_surface": steady,
        "vo2max": vo2,
    }


def review_period(
    service: WorkoutManager,
    start: date,
    end: date,
    *,
    detailed: bool = True,
    activity_limit: int | None = 15,
) -> dict[str, Any]:
    if not 0 <= (end - start).days < 90:
        raise AppError("invalid_workout_calendar_range")
    first, last = start.isoformat(), end.isoformat()
    remote = service.completed(first, last)["workouts"]
    local = service.local_structured(first, last)
    references = service.preferences(first, last)["preferences"].get("sport_references", {})
    entries = [
        {
            "sport": item.get("sport", "running"),
            "summary": item["planned"],
            "bucket": "optional" if item.get("role") == "optional" else "committed",
        }
        for item in remote
        if item["status"] != "cancelled"
    ]
    entries.extend(
        {
            "sport": item["workout"]["sport_type"],
            "summary": workout_summary(
                StructuredWorkout.model_validate(item["workout"]),
                references.get(item["workout"]["sport_type"]),
            ),
            "bucket": "unselected"
            if item["state"] == "unselected"
            else "choices"
            if item["state"] == "choice"
            else "optional"
            if item["role"] == "optional"
            else "committed",
        }
        for item in local
        if item["state"] in {"choice", "planned", "unselected"}
    )
    actual = activity_review(service, start, end, activity_limit=None)
    completion = adherence(remote, local, actual["recent_activities"], service.today())
    actual["recent_activities"] = actual["recent_activities"][:activity_limit]
    review = {
        "start_date": first,
        "end_date": last,
        "planned": planned_volume(entries),
        "actual": actual,
        "adherence": completion,
        "required_missed": sum(
            item["status"] == "missed" and item.get("role") != "optional" for item in remote
        ),
        "linked_completions": sum(item["activity_id"] is not None for item in [*remote, *local]),
        "open_future_required": sum(
            item["status"] == "published"
            and item["date"] >= service.today().isoformat()
            and item.get("role") != "optional"
            for item in remote
        ),
    }
    if detailed:
        review.update(workouts=remote, local_workouts=local)
    return review


def aerobic_summary(rows: list[sqlite3.Row], zone: Any) -> dict[str, Any]:
    """The website's aerobic efficiency analysis per surface, without the chart series."""
    return {
        surface: {key: value for key, value in report.items() if key not in {"series", "surface"}}
        for surface in ("outdoor", "indoor", "trail")
        if (report := aerobic_efficiency(rows, zone, surface))["counts"]["activities_evaluated"]
    }


def coaching_context(
    service: WorkoutManager,
    day: str | None = None,
    *,
    detailed: bool = False,
    history_days: int = 14,
) -> dict[str, Any]:
    when = local_day(day) if day else service.today()
    monday = when - timedelta(days=when.weekday())
    sunday = monday + timedelta(days=6)
    preferences = service.preferences(monday.isoformat(), (sunday + timedelta(days=7)).isoformat())
    events = event_context(service, limit=8)
    upcoming = []
    for offset in range(14):
        date_value = monday + timedelta(days=offset)
        upcoming.append({"date": date_value.isoformat(), **rule_for_day(preferences, date_value)})
    conflicts = []
    for event in events["upcoming_events"]:
        event_day = date.fromisoformat(event["date"])
        if rule_for_day(service.preferences(event["date"], event["date"]), event_day)["blocked"]:
            conflicts.append(
                {
                    "event_id": event["event_id"],
                    "date": event["date"],
                    "code": "event_conflicts_with_availability",
                }
            )
    weekly = review_period(service, monday, sunday, detailed=detailed)
    recent = activity_review(
        service, when - timedelta(days=history_days - 1), when, performance=True
    )
    reference = None
    efficiency: dict[str, Any] = {}
    multisport: dict[str, Any] = {}
    if (service.cfg.data / "analyzer.sqlite3").is_file():
        with open_store(service.cfg.data) as store:
            efficiency = aerobic_summary(
                period_rows(store, service.zone, when - timedelta(days=89), when), service.zone
            )
            multisport = compact_overview(store, service.zone, when - timedelta(days=89), when)
            first = monday - timedelta(weeks=service.cfg.athlete.volume_weeks)
            runs = store.completed_metrics(
                datetime.combine(first, time.min, service.zone).timestamp(),
                datetime.combine(monday, time.min, service.zone).timestamp(),
            )
            reference = asdict(
                weekly_volume(
                    monday,
                    (
                        (
                            datetime.fromtimestamp(row["started"], service.zone).date(),
                            row["distance_m"],
                        )
                        for row in runs
                    ),
                    service.cfg.athlete,
                )
            )
    calendar = reconciliation_status(service)
    final = sunday + timedelta(days=7)
    future = service.completed(when.isoformat(), final.isoformat())["workouts"]
    local_future = service.local_structured(when.isoformat(), final.isoformat())
    key_workouts = service.completed((when - timedelta(days=13)).isoformat(), when.isoformat())[
        "workouts"
    ]
    latest_execution = next(
        (
            {
                key: item[key]
                for key in (
                    "occurrence_id",
                    "date",
                    "activity_id",
                    "classification",
                    "match",
                    "status",
                    "execution",
                )
            }
            for item in reversed(key_workouts)
            if item["activity_id"] is not None
            and item["classification"] in {"long", "tempo", "threshold", "interval", "race"}
        ),
        None,
    )
    planned_ahead = [
        {
            key: item[key]
            for key in (
                "occurrence_id",
                "date",
                "name",
                "sport",
                "activity_type",
                "classification",
                "role",
                "status",
            )
        }
        for item in future
        if item["status"] == "published"
    ] + [
        {
            "local_id": item["id"],
            "date": item["day"],
            "name": item["workout"]["name"],
            "sport": item["workout"]["sport_type"],
            "activity_type": item["workout"].get("activity_type"),
            "classification": item["workout"]["classification"],
            "role": item["role"],
            "status": item["state"],
        }
        for item in local_future
        if item["state"] in {"planned", "choice"}
    ]
    planned_ahead.sort(key=lambda item: item["date"])
    latest = {
        sport: next((item for item in recent["recent_activities"] if item["sport"] == sport), None)
        for sport in SPORT_TARGETS
    }
    return {
        "date": when.isoformat(),
        "timezone": service.zone.key,
        "calendar_week": {"year": monday.isocalendar().year, "week": monday.isocalendar().week},
        "preferences": preferences,
        "availability": upcoming,
        "events": events,
        "event_conflicts": conflicts,
        "planned_ahead": planned_ahead[:30],
        "planned_ahead_truncated": len(planned_ahead) > 30,
        "today_workouts": [item for item in planned_ahead if item["date"] == when.isoformat()][:12],
        "next_key_workout": next(
            (
                item
                for item in planned_ahead
                if item["status"] != "choice"
                and item["classification"] in {"long", "tempo", "threshold", "interval", "race"}
            ),
            None,
        ),
        "next_long_run": next(
            (
                item
                for item in planned_ahead
                if item["status"] != "choice"
                and item["sport"] == "running"
                and item["classification"] == "long"
            ),
            None,
        ),
        "latest_activities_by_sport": latest,
        "latest_key_workout_execution": latest_execution,
        "precedence": [
            "date_exception",
            "hard_constraints",
            "event_requirements",
            "weekly_routine",
            "general_preferences",
        ],
        "week": weekly,
        "historical_running_distance_range": reference,
        "aerobic_efficiency": {
            "period": {
                "start_date": (when - timedelta(days=89)).isoformat(),
                "end_date": when.isoformat(),
            },
            "by_surface": efficiency,
        },
        # Cycling and rowing development and all-time records per sport; details are available
        # with get_performance_history.
        "performance_and_records": multisport,
        "recent": recent,
        "recent_history_days": history_days,
        "calendar": calendar,
        "sport_capabilities": sport_capabilities(),
        "watch_sync": "unknown",
    }
