from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil, floor
from statistics import median
from typing import Any

from .analysis import recorded_intervals
from .config import AppError, AthleteProfile
from .fit import FitRun
from .normalize import number, pace, rounded
from .sports import activity_sport

ZONE_SPORTS = {"DEFAULT", "RUNNING", "CYCLING", "SWIMMING", "ROWING"}
FRIEL_ZONE_LABELS = ("Zone 1", "Zone 2", "Zone 3", "Zone 4", "Zone 5a", "Zone 5b", "Zone 5c")
INTENSITIES = {"ACTIVE", "WARMUP", "COOLDOWN", "REST", "RECOVERY", "INTERVAL", "OTHER"}
DURATIONS = {"TIME", "DISTANCE", "REPS", "OPEN", "REPEAT_UNTIL_STEPS_CMPLT"}
TARGETS = {"OPEN", "SPEED", "POWER", "HEART_RATE", "CADENCE", "SWIM_STROKE"}


def zone_settings(raw: object) -> tuple[dict[str, list[int]], dict[str, float]]:
    if not isinstance(raw, list) or len(raw) > 30:
        raise AppError("invalid_garmin_zones")
    profiles = {}
    running_reference = {}
    for row in raw:
        if not isinstance(row, dict) or row.get("sport") not in tuple(ZONE_SPORTS):
            continue
        bounds = [
            value
            for i in range(1, 6)
            if type(value := row.get(f"zone{i}Floor")) is int and 1 <= value <= 255
        ]
        if len(bounds) == 5 and all(left < right for left, right in pairwise(bounds)):
            profiles[row["sport"]] = bounds
        if row["sport"] == "RUNNING":
            running_reference = {
                name: value
                for name, key in (
                    ("lthr_bpm", "lactateThresholdHeartRateUsed"),
                    ("max_bpm", "maxHeartRateUsed"),
                    ("resting_bpm", "restingHeartRateUsed"),
                )
                if (value := number(row.get(key), 1, 255)) is not None
            }
    return profiles, running_reference


def zone_sport(kind: str, running: bool, sport: str | None = None) -> str:
    category = activity_sport(kind, running, parent=sport).upper()
    return category if category in ZONE_SPORTS else "DEFAULT"


def heart_rate_time(fit: FitRun) -> dict[int, float]:
    finish = fit.start + fit.summary["elapsed_s"]
    records = sorted({t: values for t, values in fit.records if fit.start <= t <= finish}.items())
    events = sorted(
        ((t, state) for t, state in fit.events if fit.start <= t <= finish),
        key=lambda event: event[0],
    )
    seconds: dict[int, float] = {}
    for left, right, values, following in recorded_intervals(records, events):
        if "heart_rate_bpm" in values and "heart_rate_bpm" in following:
            bpm = int(values["heart_rate_bpm"])
            seconds[bpm] = seconds.get(bpm, 0) + right - left
    return seconds


def zone_seconds(histogram: dict[int, float], floors: list[int]) -> list[float]:
    seconds = [0.0] * (len(floors) + 1)
    for bpm, elapsed in histogram.items():
        seconds[bisect_right(floors, bpm)] += elapsed
    return [rounded(value) for value in seconds]


def time_in_zones(fit: FitRun, floors: list[int]) -> list[float]:
    return zone_seconds(heart_rate_time(fit), floors)


def elevation_bins(fit: FitRun, interval: int) -> dict[str, float]:
    grouped: dict[int, list[float]] = {}
    for when, height in dict(fit.elevations).items():
        offset = when - fit.start
        if 0 <= offset < min(fit.summary["elapsed_s"], interval * 720):
            grouped.setdefault(int(offset // interval) * interval, []).append(height)
    return {str(offset): rounded(median(heights)) for offset, heights in grouped.items()}


def friel_floors(lthr_bpm: float, reference: dict[str, float]) -> list[int]:
    if not reference.get("resting_bpm", 0) < lthr_bpm < reference.get("max_bpm", 256):
        return []
    floors = [ceil(lthr_bpm * percent / 100) for percent in (85, 90, 95, 100, 103)]
    floors.append(floor(lthr_bpm * 106 / 100) + 1)
    return floors if all(a < b for a, b in pairwise(floors)) else []


def select_threshold(
    activity: datetime,
    profile: AthleteProfile,
    activity_bpm: float | None,
    snapshot: dict[str, Any] | None,
    historical: dict[str, Any] | None,
) -> dict[str, Any] | None:
    reference = (snapshot or {}).get("running_reference", {})
    effective = profile.threshold_from
    candidates: list[tuple[float | None, str, str, str, dict[str, float]]] = []
    if effective and effective <= activity.date():
        candidates.append(
            (profile.threshold_bpm, "manual", effective.isoformat(), "configured", {})
        )
    candidates.append((activity_bpm, "garmin_activity", activity.isoformat(), "recorded", {}))
    if historical:
        candidates.append(
            (historical["lthr_bpm"], "garmin_history", historical["effective"], "estimated", {})
        )
    if (
        snapshot
        and abs(snapshot["fetched"] - activity.timestamp()) <= timedelta(days=14).total_seconds()
    ):
        observed = datetime.fromtimestamp(snapshot["fetched"], activity.tzinfo)
        candidates.append(
            (
                reference.get("lthr_bpm"),
                "garmin_profile",
                observed.isoformat(),
                "estimated",
                reference,
            )
        )
    for value, source, effective_label, confidence, sanity in candidates:
        floors = friel_floors(value, sanity) if value is not None and 60 <= value <= 255 else []
        if floors:
            return {
                "lthr_bpm": value,
                "source": source,
                "effective": effective_label,
                "confidence": confidence,
                "floors": floors,
                "max_bpm": reference.get("max_bpm"),
                "resting_bpm": reference.get("resting_bpm"),
                "seconds": None,
                "timer_s": None,
            }
    return None


def workout_steps(raw: object) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) > 16:
        raise AppError("invalid_garmin_workout")
    workouts = []
    for workout in raw:
        if not isinstance(workout, dict) or not isinstance(steps := workout.get("steps"), list):
            continue
        if len(steps) > 300:
            raise AppError("workout_steps_limit")
        selected = {}
        for step in steps:
            if not isinstance(step, dict):
                continue
            index = step.get("stepIndex")
            if type(index) is not int or not 0 <= index < 4096:
                continue
            duration_type = step.get("durationType")
            target_type = step.get("targetType")
            intensity = step.get("intensity")
            selected[index] = {
                "index": index,
                "intensity": intensity if intensity in tuple(INTENSITIES) else None,
                "duration_type": duration_type if duration_type in tuple(DURATIONS) else None,
                "duration": number(step.get("durationValue"), 0, 100000),
                "target_type": target_type if target_type in tuple(TARGETS) else None,
                "target": number(step.get("targetValue"), 0, 100000),
                "low": number(step.get("targetValueLow"), 0, 10000),
                "high": number(step.get("targetValueHigh"), 0, 10000),
            }
        if selected:
            sport = workout.get("sport")
            entry = {
                "sport": sport if sport in tuple(ZONE_SPORTS) else None,
                "steps": [selected[index] for index in sorted(selected)],
            }
            name = workout.get("workoutName")
            if isinstance(name, str) and 1 <= len(name) <= 80 and name.isprintable():
                entry["name"] = name
            for output, field in (
                ("workout_id", "workoutId"),
                ("schedule_id", "workoutScheduleId"),
            ):
                value = workout.get(field)
                if type(value) is int and 0 < value < 2**63:
                    entry[output] = value
            workouts.append(entry)
    return workouts


def workout_laps(
    fit: FitRun, workouts: list[dict[str, Any]], *, running: bool = True
) -> list[dict[str, Any]]:
    if len(workouts) != 1:
        return []
    steps = {
        step["index"]
        for step in workouts[0]["steps"]
        if step["duration_type"] != "REPEAT_UNTIL_STEPS_CMPLT"
    }
    finish = fit.start + fit.summary["elapsed_s"]
    candidates = sorted(zip(fit.laps, fit.lap_step_indexes), key=lambda row: row[0][0])
    heart_rates = sorted(
        (timestamp, metrics["heart_rate_bpm"])
        for timestamp, metrics in fit.records
        if "heart_rate_bpm" in metrics
    )
    heart_times = [item[0] for item in heart_rates]
    laps = []
    for lap_no, ((start, metrics), step) in enumerate(
        ((lap, index) for lap, index in candidates if fit.start <= lap[0] <= finish), 1
    ):
        if step not in steps:
            continue
        elapsed = metrics.get("timer_s")
        speed = metrics.get("speed_mps")
        if speed is None and elapsed and "distance_m" in metrics:
            speed = metrics["distance_m"] / elapsed
        end = start + metrics["elapsed_s"] if "elapsed_s" in metrics else None
        heart_index = bisect_right(heart_times, end) - 1 if end is not None else -1
        end_heart = (
            heart_rates[heart_index][1]
            if end is not None
            and heart_index >= 0
            and max(start, end - 5) <= heart_times[heart_index]
            else None
        )
        laps.append(
            {
                "lap": lap_no,
                "step": step,
                "offset_s": start - fit.start,
                "elapsed_s": metrics.get("elapsed_s"),
                "timer_s": elapsed,
                "distance_m": metrics.get("distance_m"),
                "pace_s_per_km": pace(speed) if running else None,
                "speed_mps": speed,
                "heart_rate_bpm": metrics.get("heart_rate_bpm"),
                "max_heart_rate_bpm": metrics.get("max_heart_rate_bpm"),
                "end_heart_rate_bpm": end_heart,
                "cadence_spm": metrics.get("cadence_spm"),
                **(
                    {"cycling_cadence_rpm": metrics["cycling_cadence_rpm"]}
                    if "cycling_cadence_rpm" in metrics
                    else {}
                ),
                "stroke_rate_spm": metrics.get("stroke_rate_spm"),
                "power_w": metrics.get("power_w"),
            }
        )
    return laps
