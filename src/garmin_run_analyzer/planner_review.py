from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from .config import AppError
from .health import comparison, read_health_cache, statistics
from .intelligence import distribution, weekly_volume
from .planner_events import event_context
from .planner_preferences import rule_for_day
from .planner_reconciliation import reconciliation_status
from .planner_strategy import iso_timestamp, plan_week, strategies
from .store import Store, open_store
from .workout_completion import activity_sport
from .workout_model import StructuredWorkout, local_day, sport_capabilities, workout_summary

if TYPE_CHECKING:
    from .workout_service import WorkoutManager

ENDURANCE = ("running", "cycling", "rowing")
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
        for sport in ENDURANCE:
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


def activity_review(service: WorkoutManager, start: date, end: date) -> dict[str, Any]:
    first = datetime.combine(start, time.min, service.zone).timestamp()
    last = datetime.combine(end + timedelta(days=1), time.min, service.zone).timestamp()
    if not (service.cfg.data / "analyzer.sqlite3").is_file():
        return {
            "by_sport": {},
            "total_duration_s": None,
            "recent_activities": [],
            "recovery": None,
            "coverage": "unavailable",
        }
    with open_store(service.cfg.data) as store:
        records = store.activities_between(first, last)
        by_sport: dict[str, list[dict[str, Any]]] = {}
        intensity = []
        activities = []
        for row in records:
            sport = activity_sport(row["kind"], bool(row["is_run"]))
            metrics = json.loads(row["metrics"] or "{}")
            activity = {
                "activity_id": row["id"],
                "sport": sport,
                "type": row["kind"],
                "started_at": datetime.fromtimestamp(row["started"], service.zone).isoformat(),
                "distance_m": metrics.get("distance_m"),
                "duration_s": metrics.get("timer_s"),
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

        def summarize(items: list[dict[str, Any]], key: str) -> dict[str, Any]:
            values = [item[key] for item in items if item[key] is not None]
            return {
                "recorded_sum": round(sum(values), 2) if values else None,
                "measured": len(values),
                "activities": len(items),
            }

        return {
            "by_sport": {
                sport: {
                    "sessions": len(items),
                    **{
                        key: summarize(items, key)
                        for key in ("distance_m", "duration_s", "training_load")
                    },
                }
                for sport, items in by_sport.items()
            },
            "total_duration_s": summarize(
                [item for item in activities if item["sport"] in ENDURANCE], "duration_s"
            ),
            "training_load": summarize(activities, "training_load"),
            "running_friel_zones": asdict(distribution(intensity)),
            "recent_activities": activities[:15],
            "recovery": recovery,
            "last_activity_poll": iso_timestamp(checked) if checked else None,
            "coverage": "checked_through_reporting_cutoff" if complete else "partial_or_unchecked",
        }


def review_period(
    service: WorkoutManager, start: date, end: date, *, detailed: bool = True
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
    actual = activity_review(service, start, end)
    review = {
        "start_date": first,
        "end_date": last,
        "planned": planned_volume(entries),
        "actual": actual,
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


def coaching_context(
    service: WorkoutManager, day: str | None = None, *, detailed: bool = False
) -> dict[str, Any]:
    when = local_day(day) if day else service.today()
    monday = when - timedelta(days=when.weekday())
    sunday = monday + timedelta(days=6)
    preferences = service.preferences(monday.isoformat(), (sunday + timedelta(days=7)).isoformat())
    events = event_context(service, limit=8)
    active = strategies(service)["active_plan"]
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
    recent = activity_review(service, when - timedelta(days=13), when)
    reference = None
    if (service.cfg.data / "analyzer.sqlite3").is_file():
        with open_store(service.cfg.data) as store:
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
    planned_ahead = [
        {
            key: item[key]
            for key in (
                "occurrence_id",
                "date",
                "name",
                "sport",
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
        for sport in ENDURANCE
    }
    return {
        "date": when.isoformat(),
        "timezone": service.zone.key,
        "preferences": preferences,
        "availability": upcoming,
        "events": events,
        "event_conflicts": conflicts,
        "active_plan": active,
        "plan_week": plan_week(active, when) if active else None,
        "next_plan_week": plan_week(active, monday + timedelta(days=7)) if active else None,
        "planned_ahead": planned_ahead[:30],
        "planned_ahead_truncated": len(planned_ahead) > 30,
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
        "precedence": [
            "date_exception",
            "hard_constraints",
            "event_requirements",
            "active_plan",
            "weekly_routine",
            "general_preferences",
        ],
        "week": weekly,
        "historical_running_distance_range": reference,
        "recent": recent,
        "calendar": calendar,
        "sport_capabilities": sport_capabilities(),
        "watch_sync": "unknown",
    }
