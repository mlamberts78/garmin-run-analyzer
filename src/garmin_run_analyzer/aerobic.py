"""Aerobic efficiency from steady running segments in stored time series.

One observation per run: the first steady aerobic segment of 15 to 30 minutes in the stored
per-minute time series, after the initial heart-rate stabilisation. Short stops only remove the
affected minutes and the minute after them. Observations are compared with the median heart rate
and the median speed of the selected period, so one atypical run cannot change the comparison
basis. Aerobic decoupling keeps the stricter whole-run eligibility of the FIT analysis.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from .intelligence import classify, running_surface

SKIP_S = 360  # Heart rate needs a few minutes to stabilise after the start.
MIN_SEGMENT_S = 900
MAX_SEGMENT_S = 1800  # A fixed maximum limits cardiac drift differences between runs.
BIN_COVERAGE = 0.75
MIN_SPEED_MPS = 1.8  # Slower minutes are walking or standing still.
SPEED_BAND = 0.10
MAX_GAP_BINS = 2  # Longer interruptions end a segment.
MAX_EXCLUDED_SHARE = 0.25
MAX_TERRAIN = 0.02  # Elevation gain plus loss per metre, as in the decoupling analysis.
AEROBIC_LTHR_SHARE = 0.90  # Friel running zones 1 and 2.
NON_AEROBIC = frozenset({"race", "interval", "threshold", "tempo"})
HEART_RATE_TOLERANCE_BPM = 7
SPEED_TOLERANCE = 0.05
DECOUPLING_MIN_S = 2400
MIN_TREND_OBSERVATIONS = 8
MIN_TREND_SPAN_DAYS = 28
MIN_GROUP_DISTANCE_DAYS = 21
MAX_TREND_GAP_DAYS = 45  # The displayed trend is not drawn across longer gaps without runs.
MINIMUM_CHANGE = {"pace": 0.015, "heart_rate": 2.0, "power": 0.02, "decoupling": 1.5}
LOWER_IS_BETTER = frozenset({"pace", "heart_rate", "decoupling"})
EXCLUSIONS = (
    "no_recording",
    "not_aerobic",
    "terrain",
    "heart_rate_coverage",
    "no_steady_segment",
)


@dataclass(frozen=True)
class Observation:
    activity_id: int
    day: date
    surface: str
    duration_s: float | None = None
    speed_mps: float | None = None
    heart_rate_bpm: float | None = None
    power_w: float | None = None
    decoupling_pct: float | None = None


def steady_segment(bins: list[dict[str, Any]], bin_s: int) -> list[dict[str, Any]]:
    """Return the first steady segment of at least 15 minutes, limited to 30 minutes."""
    minimum = bin_s * BIN_COVERAGE

    def valid(item: dict[str, Any]) -> bool:
        values, covered = item.get("values", {}), item.get("covered_s", {})
        speed, heart = values.get("speed_mps"), values.get("heart_rate_bpm")
        return (
            item.get("offset_s", 0) >= SKIP_S
            and covered.get("speed_mps", 0) >= minimum
            and covered.get("heart_rate_bpm", 0) >= minimum
            and speed is not None
            and speed >= MIN_SPEED_MPS
            and heart is not None
            and 70 <= heart <= 220
        )

    by_index = {round(item["offset_s"] / bin_s): item for item in bins if valid(item)}
    if len(by_index) * bin_s < MIN_SEGMENT_S:
        return []
    typical = median(item["values"]["speed_mps"] for item in by_index.values())
    steady = {
        index
        for index, item in by_index.items()
        if abs(item["values"]["speed_mps"] / typical - 1) <= SPEED_BAND
    }
    if not steady:
        return []
    segment: list[int] = []
    excluded = gap = 0
    for index in range(min(steady), max(steady) + 1):
        if index not in steady:
            gap += 1
            if gap > MAX_GAP_BINS:
                if len(segment) * bin_s >= MIN_SEGMENT_S:
                    break
                segment, excluded = [], 0
            continue
        if gap:
            # Skip the minute after an interruption: heart rate and speed are recovering.
            excluded += gap + 1 if segment else 0
            gap = 0
            continue
        segment.append(index)
        if len(segment) * bin_s >= MAX_SEGMENT_S:
            break
    if len(segment) * bin_s < MIN_SEGMENT_S or excluded > MAX_EXCLUDED_SHARE * len(segment):
        return []
    return [by_index[index] for index in segment]


def weighted(items: list[dict[str, Any]], key: str) -> float | None:
    pairs = [
        (item["values"][key], item["covered_s"][key])
        for item in items
        if key in item.get("values", {}) and item.get("covered_s", {}).get(key)
    ]
    total = sum(seconds for _, seconds in pairs)
    return sum(value * seconds for value, seconds in pairs) / total if total else None


def observe(row: sqlite3.Row, zone: ZoneInfo) -> tuple[Observation, str | None]:
    """Build one observation per run; the reason names why efficiency is unavailable."""
    metrics = json.loads(row["metrics"] or "{}")
    analysis = {
        "friel": json.loads(row["friel"]) if row["friel"] else None,
        "workouts": json.loads(row["workouts"] or "[]"),
        "race": bool(row["race"]),
        "interval_workout": bool(row["interval_workout"]),
    }
    kind = classify(row["kind"], metrics, analysis).kind
    surface = running_surface(row["kind"])
    day = datetime.fromtimestamp(row["started"], zone).date()
    trend = json.loads(row["trend"] or "null") or {}
    drift = trend.get("speed_hr_decoupling_pct")
    decoupling = (
        drift
        if drift is not None
        and kind not in NON_AEROBIC
        and metrics.get("timer_s", 0) >= DECOUPLING_MIN_S
        else None
    )
    base = Observation(row["id"], day, surface, decoupling_pct=decoupling)
    lthr = (analysis["friel"] or {}).get("lthr_bpm")
    if kind == "race" or (not lthr and kind in NON_AEROBIC):
        return base, "not_aerobic"
    bins = json.loads(row["bins"] or "[]")
    if not bins or not row["bin_s"]:
        return base, "no_recording"
    if surface != "indoor":
        distance = metrics.get("distance_m")
        gain, loss = metrics.get("elevation_gain_m"), metrics.get("elevation_loss_m")
        if not distance or gain is None or loss is None or (gain + loss) / distance > MAX_TERRAIN:
            return base, "terrain"
    segment = steady_segment(bins, int(row["bin_s"]))
    if not segment:
        minimum = row["bin_s"] * BIN_COVERAGE
        later = [item for item in bins if item.get("offset_s", 0) >= SKIP_S]
        moving = sum(item.get("covered_s", {}).get("speed_mps", 0) >= minimum for item in later)
        recorded = sum(
            item.get("covered_s", {}).get("heart_rate_bpm", 0) >= minimum for item in later
        )
        # Missing heart rate is only the reason when the run itself was long enough.
        short_heart = moving * row["bin_s"] >= MIN_SEGMENT_S > recorded * row["bin_s"]
        return base, "heart_rate_coverage" if short_heart else "no_steady_segment"
    speed, heart = weighted(segment, "speed_mps"), weighted(segment, "heart_rate_bpm")
    if speed is None or heart is None:
        return base, "heart_rate_coverage"
    if lthr and heart > AEROBIC_LTHR_SHARE * lthr:
        return base, "not_aerobic"
    with_power = [
        item
        for item in segment
        if item["covered_s"].get("power_w", 0) >= row["bin_s"] * BIN_COVERAGE
        and item["values"].get("power_w", 0) > 0
    ]
    power = weighted(with_power, "power_w") if len(with_power) >= 0.8 * len(segment) else None
    return (
        Observation(
            base.activity_id,
            base.day,
            surface,
            len(segment) * row["bin_s"],
            speed,
            heart,
            power,
            decoupling,
        ),
        None,
    )


def assess(values: list[tuple[date, float]], metric: str) -> dict[str, Any]:
    """Compare the earliest and latest third of independent observations."""
    count = len(values)
    if count < MIN_TREND_OBSERVATIONS:
        return {"status": "insufficient", "reason": "too_few_observations", "observations": count}
    ordered = sorted(values)
    if (ordered[-1][0] - ordered[0][0]).days < MIN_TREND_SPAN_DAYS:
        return {"status": "insufficient", "reason": "too_short_time_span", "observations": count}
    third = count // 3
    early, late = ordered[:third], ordered[-third:]
    middle_early, middle_late = early[len(early) // 2][0], late[len(late) // 2][0]
    if (middle_late - middle_early).days < MIN_GROUP_DISTANCE_DAYS:
        return {
            "status": "insufficient",
            "reason": "observations_concentrated_in_time",
            "observations": count,
        }
    first = median(value for _, value in early)
    last = median(value for _, value in late)
    # Typical scatter within each group; smaller changes are normal variation.
    noise = median(
        [abs(value - first) for _, value in early] + [abs(value - last) for _, value in late]
    )
    minimum = MINIMUM_CHANGE[metric] * (first if metric in {"pace", "power"} else 1)
    change = last - first
    if abs(change) < max(minimum, noise):
        status = "stable"
    elif metric in LOWER_IS_BETTER:
        status = "improving" if change < 0 else "declining"
    else:
        status = "higher" if change > 0 else "lower"
    return {
        "status": status,
        "observations": count,
        "earlier": {
            "from": early[0][0].isoformat(),
            "to": early[-1][0].isoformat(),
            "median": round(first, 1),
        },
        "recent": {
            "from": late[0][0].isoformat(),
            "to": late[-1][0].isoformat(),
            "median": round(last, 1),
        },
        "change": round(change, 1),
        "typical_variation": round(noise, 1),
    }


def rolling_median(values: list[tuple[date, float]], days: list[date]) -> list[float | None]:
    """A rolling median over neighbouring runs, drawn as one line through the measured range.

    The window counts runs rather than days, so sparse and dense periods both get a smooth line
    (about a quarter of the runs, between 5 and 15), followed by a three-point mean. Between runs
    the line is interpolated; it stops at the first and last run and breaks across gaps of more
    than 45 days.
    """
    if len(values) < 6:
        return [None] * len(days)
    ordered = sorted(values)
    half = max(5, min(15, len(ordered) // 4)) // 2
    smoothed: dict[date, list[float]] = {}
    for index, (day, _) in enumerate(ordered):
        window = ordered[max(0, index - half) : index + half + 1]
        smoothed.setdefault(day, []).append(median(value for _, value in window))
    medians = sorted((day, median(items)) for day, items in smoothed.items())
    # A light three-point mean removes the steps of the median; outliers are already handled.
    anchors = [
        (
            day,
            sum(value for _, value in medians[max(0, index - 1) : index + 2])
            / len(medians[max(0, index - 1) : index + 2]),
        )
        for index, (day, _) in enumerate(medians)
    ]
    result: list[float | None] = []
    position = 0
    for day in days:
        while position + 1 < len(anchors) and anchors[position + 1][0] <= day:
            position += 1
        left_day, left = anchors[position]
        if day < anchors[0][0] or day > anchors[-1][0]:
            result.append(None)
        elif day == left_day:
            result.append(left)
        else:
            right_day, right = anchors[position + 1]
            span = (right_day - left_day).days
            if span > MAX_TREND_GAP_DAYS:
                result.append(None)
            else:
                result.append(left + (right - left) * (day - left_day).days / span)
    return result


def overall(trends: dict[str, dict[str, Any]]) -> str:
    statuses = [trends[key]["status"] for key in ("pace", "heart_rate")]
    known = [status for status in statuses if status != "insufficient"]
    if not known:
        return "insufficient"
    if "improving" in known and "declining" not in known:
        return "improving"
    if "declining" in known and "improving" not in known:
        return "declining"
    return "stable" if set(known) == {"stable"} else "mixed"


def efficiency_report(results: list[tuple[Observation, str | None]]) -> dict[str, Any]:
    """Compare observations of one surface with the period's median heart rate and speed."""
    efficient = [item for item, reason in results if reason is None]
    series: dict[str, list[tuple[date, float]]] = {
        "pace": [],
        "heart_rate": [],
        "power": [],
        "decoupling": [
            (item.day, item.decoupling_pct)
            for item, _ in results
            if item.decoupling_pct is not None
        ],
    }
    anchors: dict[str, float | None] = {"heart_rate_bpm": None, "pace_s_per_km": None}
    if efficient:
        heart = round(median(item.heart_rate_bpm or 0 for item in efficient))
        speed = median(item.speed_mps or 0 for item in efficient)
        anchors = {"heart_rate_bpm": heart, "pace_s_per_km": round(1000 / speed, 1)}
        for item in efficient:
            assert item.speed_mps is not None and item.heart_rate_bpm is not None
            # Within the narrow bands, small residual differences are scaled to the comparison
            # heart rate or pace with the speed-to-heart-rate ratio (efficiency factor).
            if abs(item.heart_rate_bpm - heart) <= HEART_RATE_TOLERANCE_BPM:
                at_heart_rate = item.speed_mps * heart / item.heart_rate_bpm
                series["pace"].append((item.day, 1000 / at_heart_rate))
            if abs(item.speed_mps / speed - 1) <= SPEED_TOLERANCE:
                scale = speed / item.speed_mps
                series["heart_rate"].append((item.day, item.heart_rate_bpm * scale))
                if item.power_w is not None:
                    series["power"].append((item.day, item.power_w * scale))
    trends = {metric: assess(values, metric) for metric, values in series.items()}
    return {
        "assessment": overall(trends),
        "method": (
            "first_steady_aerobic_segment_of_15_to_30_min_per_run_scaled_to_the_period_median_"
            "heart_rate_or_pace_within_narrow_bands"
        ),
        "comparison_basis": {
            **anchors,
            "heart_rate_tolerance_bpm": HEART_RATE_TOLERANCE_BPM,
            "pace_tolerance_pct": round(SPEED_TOLERANCE * 100),
        },
        "counts": {
            "activities_evaluated": len(results),
            "eligible_efficiency_activities": len(efficient),
            **{metric: len(values) for metric, values in series.items()},
        },
        "exclusions": {
            reason: count
            for reason, count in Counter(reason for _, reason in results if reason).items()
        },
        "trends": trends,
        "series": series,
        "limitations": [
            "weather_terrain_fatigue_and_equipment_can_affect_results",
            "power_reflects_recorded_mechanical_demand_not_physiological_efficiency",
            "decoupling_requires_an_uninterrupted_steady_run_of_at_least_40_minutes",
        ],
    }


def aerobic_efficiency(rows: list[sqlite3.Row], zone: ZoneInfo, surface: str) -> dict[str, Any]:
    """Analyse the stored runs of one surface: running, treadmill and trail stay separate."""
    results = [observe(row, zone) for row in rows if running_surface(row["kind"]) == surface]
    return {"surface": surface, **efficiency_report(results)}


def period_rows(store: Any, zone: ZoneInfo, start: date, end: date) -> list[sqlite3.Row]:
    first = datetime.combine(start, datetime.min.time(), zone).timestamp()
    last = datetime.combine(end + timedelta(days=1), datetime.min.time(), zone).timestamp()
    rows: list[sqlite3.Row] = store.aerobic_runs(first, last)
    return rows
