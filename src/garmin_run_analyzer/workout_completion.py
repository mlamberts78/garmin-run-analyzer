from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppError
from .store import Store
from .workout_model import Repeat, Step, StructuredWorkout, expanded, workout_summary


def activity_sport(kind: str, is_run: bool) -> str:
    if is_run:
        return "running"
    normalized = kind.casefold()
    if any(key in normalized for key in ("cycling", "biking", "bicycle")):
        return "cycling"
    if "row" in normalized:
        return "rowing"
    return "other"


def signature(steps: list[Step]) -> list[tuple[str, int | None]]:
    return [
        (
            {"lap_button": "OPEN", "time": "TIME", "distance": "DISTANCE"}[step.duration.type],
            step.duration.value,
        )
        for step in steps
    ]


def completed_candidate(workout: StructuredWorkout, plans: list[dict[str, Any]]) -> bool:
    if (
        len(plans) != 1
        or plans[0].get("name") != workout.name
        or plans[0].get("sport") != workout.sport_type.upper()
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


def interval_execution(workout: StructuredWorkout, analysis: dict[str, Any]) -> dict[str, Any]:
    actual = analysis.get("matched_laps", [])
    plans = analysis.get("workouts", [])
    expected = expanded(workout)
    total_work = sum(step.kind == "run" for step in expected)
    result: dict[str, Any] = {
        "planned_work_intervals": total_work,
        "matched_work_intervals": 0,
        "matched_steps": 0,
        "status": "insufficient_data",
        "steps": [],
    }
    if len(plans) != 1 or not actual:
        return result
    steps = [
        step
        for step in plans[0]["steps"]
        if step.get("duration_type") != "REPEAT_UNTIL_STEPS_CMPLT"
    ]
    if not completed_candidate(workout, plans):
        return result
    if len(steps) == len(expected):
        indexes = [step["index"] for step in steps]
    else:
        indexes = []
        offset = 0
        for item in workout.steps:
            length = len(item.steps) if isinstance(item, Repeat) else 1
            child_indexes = [step["index"] for step in steps[offset : offset + length]]
            offset += length
            if isinstance(item, Repeat):
                child_indexes *= item.repetitions
                if item.skips():
                    child_indexes.pop()
            indexes.extend(child_indexes)
    rows: list[dict[str, Any]] = []
    position = 0
    previous: dict[str, Any] | None = None
    for index, step in zip(indexes, expected, strict=True):
        lap = actual[position] if position < len(actual) else None
        if lap is None or lap.get("step") != index:
            rows.append({"kind": step.kind, "status": "unmatched", "planned": step.model_dump()})
            previous = None
            continue
        position += 1
        desired = step.duration.value
        actual_value = (
            lap.get("timer_s" if step.duration.type == "time" else "distance_m")
            if desired is not None
            else None
        )
        speed = lap.get("speed_mps")
        measured = {
            "pace": lap.get("pace_s_per_km"),
            "heart_rate": lap.get("heart_rate_bpm"),
            "power": lap.get("power_w"),
            "cadence": lap.get("cadence_spm"),
            "speed": speed * 3.6 if speed is not None else None,
            "rowing_pace": 500 / speed if speed else None,
            "stroke_rate": lap.get("stroke_rate_spm"),
        }
        target = step.target
        actual_target = measured[target.type] if target else None
        achieved = None
        if target and actual_target is not None:
            achieved = float(target.low) <= actual_target <= float(target.high)
        end_heart = lap.get("end_heart_rate_bpm")
        before_heart = (
            previous.get("end_heart_rate_bpm")
            if previous and previous.get("kind") == "run"
            else None
        )
        row = {
            "kind": step.kind,
            "status": "matched",
            "planned": step.model_dump(),
            "lap": lap.get("lap"),
            "actual_duration_s": lap.get("timer_s"),
            "actual_distance_m": lap.get("distance_m"),
            "actual_target_value": actual_target,
            "target_achieved_by_average": achieved,
            "deviation": round(actual_value - desired, 2)
            if actual_value is not None and desired is not None
            else None,
            "speed_mps": speed,
            "heart_rate_bpm": measured["heart_rate"],
            "power_w": measured["power"],
            "cadence_spm": measured["cadence"],
            "stroke_rate_spm": measured["stroke_rate"],
            "end_heart_rate_bpm": end_heart,
            "recovery_heart_rate_drop_bpm": round(before_heart - end_heart, 1)
            if step.kind in {"recovery", "rest"}
            and before_heart is not None
            and end_heart is not None
            else None,
        }
        rows.append(row)
        previous = row
    matched = [row for row in rows if row["status"] == "matched"]
    work = [row for row in matched if row["kind"] == "run"]
    targets = [
        row["target_achieved_by_average"]
        for row in work
        if row["target_achieved_by_average"] is not None
    ]
    return {
        **result,
        "status": "matched"
        if len(matched) == len(expected) and position == len(actual)
        else "partial",
        "matching_source": "recorded_step_indices",
        "matched_steps": len(matched),
        "matched_work_intervals": len(work),
        "unmatched_recorded_laps": len(actual) - position,
        "evaluated_work_targets": len(targets),
        "work_targets_achieved": sum(targets) if targets else None,
        "first_to_last_work_change": {
            key: round(work[-1][key] - work[0][key], 2)
            for key in ("speed_mps", "heart_rate_bpm", "power_w")
            if len(work) >= 2 and work[-1][key] is not None and work[0][key] is not None
        },
        "steps": rows,
    }


def save_association(
    store: Store,
    occurrence_id: int | str,
    activity_id: int | None,
    reason: str,
    now: float,
    *,
    substitution: bool = False,
) -> dict[str, Any]:
    local = isinstance(occurrence_id, str)
    planned_table, state = (
        ("local_training_sessions", "planned") if local else ("workout_occurrences", "published")
    )
    planned = store.db.execute(
        f"SELECT definition FROM {planned_table} WHERE id=? AND state=?",
        (occurrence_id, state),
    ).fetchone()
    if not planned:
        raise AppError("workout_occurrence_not_managed")
    table, field, history = (
        ("training_local_associations", "session_id", "training_local_association_history")
        if local
        else ("training_associations", "occurrence_id", "training_association_history")
    )
    if activity_id is not None:
        activity = store.run_state(activity_id)
        other = store.activity_summary(activity_id) if not activity else None
        actual = activity or other
        if actual is None:
            raise AppError("training_activity_not_found")
        sport = activity_sport(actual["kind"], bool(activity))
        if sport != json.loads(planned["definition"])["sport_type"] and (
            not substitution or not reason.strip()
        ):
            raise AppError("workout_substitution_confirmation_required")
        existing = store.db.execute(
            """SELECT occurrence_id AS linked_id FROM training_associations WHERE activity_id=?
               UNION ALL SELECT session_id FROM training_local_associations WHERE activity_id=?""",
            (activity_id, activity_id),
        ).fetchone()
        if existing and existing["linked_id"] != occurrence_id:
            raise AppError("workout_activity_already_linked")
        store.db.execute(
            f"""INSERT INTO {table} VALUES (?,?,?,?) ON CONFLICT({field}) DO UPDATE SET
                           activity_id=excluded.activity_id,reason=excluded.reason,updated=excluded.updated""",
            (occurrence_id, activity_id, reason, now),
        )
    else:
        store.db.execute(f"DELETE FROM {table} WHERE {field}=?", (occurrence_id,))
    store.db.execute(
        f"INSERT INTO {history}({field},activity_id,reason,updated) VALUES (?,?,?,?)",
        (occurrence_id, activity_id, reason, now),
    )
    return {field: occurrence_id, "activity_id": activity_id, "source": "manual"}


def compare_period(
    store: Store,
    zone: ZoneInfo,
    start: date,
    end: date,
    now: datetime,
    references: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if end < start:
        return []
    occurrences = store.db.execute(
        """SELECT o.id, o.day, o.workout_id, o.state, o.definition, o.role, o.strategy_id, o.alternative_group
           FROM workout_occurrences o
           WHERE o.day BETWEEN ? AND ? ORDER BY o.day,o.id""",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    if not occurrences:
        return []
    actual: dict[str, list[sqlite3.Row]] = {}
    by_schedule: dict[int, list[sqlite3.Row]] = {}
    for row in store.activities_between(
        datetime.combine(start - timedelta(days=7), time.min, zone).timestamp(),
        datetime.combine(end + timedelta(days=8), time.min, zone).timestamp(),
    ):
        day = datetime.fromtimestamp(row["started"], zone).date().isoformat()
        actual.setdefault(day, []).append(row)
        for schedule in {plan.get("schedule_id") for plan in json.loads(row["workouts"] or "[]")}:
            if schedule is not None:
                by_schedule.setdefault(schedule, []).append(row)
    manual = {
        row["occurrence_id"]: row
        for row in store.db.execute(
            """SELECT a.* FROM training_associations a JOIN workout_occurrences o ON o.id=a.occurrence_id
               WHERE o.day BETWEEN ? AND ?""",
            (start.isoformat(), end.isoformat()),
        )
    }
    suppressed = {
        row[0]
        for row in store.db.execute(
            """SELECT h.occurrence_id FROM training_association_history h JOIN workout_occurrences o ON o.id=h.occurrence_id
               WHERE o.day BETWEEN ? AND ? AND h.activity_id IS NULL
                 AND h.id=(SELECT max(latest.id) FROM training_association_history latest WHERE latest.occurrence_id=h.occurrence_id)""",
            (start.isoformat(), end.isoformat()),
        )
    }
    reserved = {
        row[0]
        for row in store.db.execute(
            "SELECT activity_id FROM training_associations UNION SELECT activity_id FROM training_local_associations"
        )
    }
    preferred: dict[int, tuple[str, list[sqlite3.Row]]] = {}
    definitions = {}
    for entry in occurrences:
        workout = StructuredWorkout.model_validate_json(entry["definition"])
        definitions[entry["id"]] = workout
        candidates = [
            row
            for row in actual.get(entry["day"], [])
            if entry["state"] == "published"
            and row["id"] not in reserved
            and activity_sport(row["kind"], bool(row["is_run"])) == workout.sport_type
            and row["report_ready"]
        ]
        explicit = [
            row
            for row in candidates
            if any(
                plan.get("schedule_id") == entry["id"]
                or (
                    plan.get("schedule_id") is None
                    and plan.get("workout_id") == entry["workout_id"]
                )
                for plan in json.loads(row["workouts"] or "[]")
            )
        ]
        if entry["state"] == "published":
            known_ids = {row["id"] for row in explicit}
            explicit.extend(
                row
                for row in by_schedule.get(entry["id"], ())
                if row["id"] not in known_ids
                and row["id"] not in reserved
                and row["report_ready"]
                and activity_sport(row["kind"], bool(row["is_run"])) == workout.sport_type
            )
        inferred = [
            row
            for row in candidates
            if not any(
                plan.get("schedule_id") is not None or plan.get("workout_id") is not None
                for plan in json.loads(row["workouts"] or "[]")
            )
            and completed_candidate(workout, json.loads(row["workouts"] or "[]"))
        ]
        preferred[entry["id"]] = (
            ("removed_locally", [])
            if entry["id"] in suppressed
            else (
                ("explicit_garmin", explicit) if explicit else ("inferred_name_and_steps", inferred)
            )
        )
    counts: dict[int, int] = {}
    for _, candidate_rows in preferred.values():
        for row in candidate_rows:
            counts[row["id"]] = counts.get(row["id"], 0) + 1
    result = []
    watermark = float(store.meta("watermark") or 0)
    for entry in occurrences:
        workout = definitions[entry["id"]]
        role = entry["role"]
        summary = workout_summary(workout, (references or {}).get(workout.sport_type))
        match_type, candidates = preferred[entry["id"]]
        matched = (
            candidates[0] if len(candidates) == 1 and counts[candidates[0]["id"]] == 1 else None
        )
        state = entry["state"]
        metrics = {}
        analysis = None
        manual_id = (
            manual[entry["id"]]["activity_id"]
            if entry["id"] in manual and state == "published"
            else None
        )
        if manual_id:
            match_type = "manual"
            matched = store.run_state(manual_id) or store.activity_summary(manual_id)
        if matched is not None:
            state = "completed"
            metrics = json.loads(matched["metrics"] or "{}")
            analysis = interval_execution(workout, store.training_analysis(matched["id"]) or {})
            analysis.pop("steps")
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
                if role != "optional"
                and entry["id"] not in suppressed
                and not any(
                    activity_sport(item["kind"], bool(item["is_run"])) == workout.sport_type
                    for item in actual.get(entry["day"], ())
                )
                and covered
                and not store.meta("lookback_gap")
                else "unmatched"
            )
        result.append(
            {
                "occurrence_id": entry["id"],
                "workout_id": entry["workout_id"],
                "date": entry["day"],
                "name": workout.name,
                "classification": workout.classification,
                "sport": workout.sport_type,
                "role": role,
                "strategy_id": entry["strategy_id"],
                "alternative_group": entry["alternative_group"],
                "status": state,
                "match": match_type if matched is not None else None,
                "association_removed_locally": entry["id"] in suppressed,
                "candidate_activity_ids": [item["id"] for item in candidates][:8]
                if matched is None
                else [],
                "execution": analysis,
                "activity_id": matched["id"] if matched is not None else None,
                "planned": summary,
                "actual_distance_m": metrics.get("distance_m"),
                "actual_duration_s": metrics.get("timer_s"),
            }
        )
    return result
