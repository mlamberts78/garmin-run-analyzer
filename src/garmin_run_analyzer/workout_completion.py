from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .store import Store
from .workout_model import Repeat, RunningWorkout, Step, expanded, workout_summary


def signature(steps: list[Step]) -> list[tuple[str, int | None]]:
    return [
        (
            {"lap_button": "OPEN", "time": "TIME", "distance": "DISTANCE"}[step.duration.type],
            step.duration.value,
        )
        for step in steps
    ]


def completed_candidate(workout: RunningWorkout, plans: list[dict[str, Any]]) -> bool:
    if (
        len(plans) != 1
        or plans[0].get("name") != workout.name
        or plans[0].get("sport") != "RUNNING"
    ):
        return False
    recorded = [
        (
            step["duration_type"],
            round(step["duration"])
            if step["duration"] is not None and step["duration_type"] != "OPEN"
            else None,
        )
        for step in plans[0]["steps"]
        if step["duration_type"] != "REPEAT_UNTIL_STEPS_CMPLT"
    ]
    flat = [
        child
        for step in workout.steps
        for child in (step.steps if isinstance(step, Repeat) else [step])
    ]
    if recorded == signature(expanded(workout)):
        return True
    repeats = [step.repetitions for step in workout.steps if isinstance(step, Repeat)]
    reported_repeats = [
        round(step["duration"])
        for step in plans[0]["steps"]
        if step["duration_type"] == "REPEAT_UNTIL_STEPS_CMPLT" and step["duration"] is not None
    ]
    return recorded == signature(flat) and repeats == reported_repeats


def compare_period(
    store: Store, zone: ZoneInfo, start: date, end: date, now: datetime
) -> list[dict[str, Any]]:
    if end < start:
        return []
    occurrences = store.db.execute(
        """SELECT o.id, o.day, o.workout_id, o.state, o.definition FROM workout_occurrences o
           WHERE o.day BETWEEN ? AND ? ORDER BY o.day,o.id""",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    if not occurrences:
        return []
    actual: dict[str, list[sqlite3.Row]] = {}
    for row in store.activities_between(
        datetime.combine(start, time.min, zone).timestamp(),
        datetime.combine(end + timedelta(days=1), time.min, zone).timestamp(),
    ):
        if row["is_run"]:
            day = datetime.fromtimestamp(row["started"], zone).date().isoformat()
            actual.setdefault(day, []).append(row)
    preferred: dict[int, list[sqlite3.Row]] = {}
    definitions = {}
    for entry in occurrences:
        workout = RunningWorkout.model_validate_json(entry["definition"])
        definitions[entry["id"]] = workout
        preferred[entry["id"]] = [
            row
            for row in actual.get(entry["day"], [])
            if entry["state"] == "published"
            and row["report_ready"]
            and completed_candidate(workout, json.loads(row["workouts"] or "[]"))
        ]
    counts: dict[int, int] = {}
    for rows in preferred.values():
        for row in rows:
            counts[row["id"]] = counts.get(row["id"], 0) + 1
    result = []
    watermark = float(store.meta("watermark") or 0)
    for entry in occurrences:
        workout = definitions[entry["id"]]
        summary = workout_summary(workout)
        candidates = preferred[entry["id"]]
        matched = (
            candidates[0] if len(candidates) == 1 and counts[candidates[0]["id"]] == 1 else None
        )
        state = entry["state"]
        metrics = {}
        if matched is not None:
            state = "completed"
            metrics = json.loads(matched["metrics"] or "{}")
            for key, actual_value in (
                ("exact_duration_s", metrics.get("timer_s")),
                ("exact_distance_m", metrics.get("distance_m")),
            ):
                if summary[key] and actual_value is not None and actual_value < summary[key] * 0.9:
                    state = "partially_completed"
        elif (
            state == "published"
            and (local_date := date.fromisoformat(entry["day"])) < now.astimezone(zone).date()
        ):
            covered = (
                watermark
                >= datetime.combine(local_date + timedelta(days=1), time.min, zone).timestamp()
            )
            state = (
                "missed"
                if not actual.get(entry["day"]) and covered and not store.meta("lookback_gap")
                else "unmatched"
            )
        result.append(
            {
                "occurrence_id": entry["id"],
                "workout_id": entry["workout_id"],
                "date": entry["day"],
                "name": workout.name,
                "classification": workout.classification,
                "status": state,
                "match": "inferred_name_and_steps" if matched is not None else None,
                "activity_id": matched["id"] if matched is not None else None,
                "planned": summary,
                "actual_distance_m": metrics.get("distance_m"),
                "actual_duration_s": metrics.get("timer_s"),
            }
        )
    return result
