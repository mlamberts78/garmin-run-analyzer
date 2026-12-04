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
from .sports import activity_sport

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
MINIMUM_CHANGE = {
    "pace": 0.015,
    "heart_rate": 2.0,
    "power": 0.02,
    "decoupling": 1.5,
    "power_at_heart_rate": 0.02,
    "heart_rate_at_power": 2.0,
    "pace_at_heart_rate": 0.015,
    "heart_rate_at_pace": 2.0,
    "pace_at_stroke_rate": 0.015,
}
RELATIVE_CHANGE = frozenset(
    {
        "pace",
        "power",
        "power_at_heart_rate",
        "pace_at_heart_rate",
        "pace_at_stroke_rate",
    }
)
LOWER_IS_BETTER = frozenset(
    {
        "pace",
        "heart_rate",
        "decoupling",
        "heart_rate_at_power",
        "pace_at_heart_rate",
        "heart_rate_at_pace",
        "pace_at_stroke_rate",
    }
)
HIGHER_IS_BETTER = frozenset({"power_at_heart_rate"})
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
    stroke_rate_spm: float | None = None


def steady_minutes(
    bins: list[dict[str, Any]],
    bin_s: int,
    key: str = "speed_mps",
    band: float = SPEED_BAND,
    lowest: float = MIN_SPEED_MPS,
) -> tuple[dict[int, dict[str, Any]], set[int]]:
    """Valid minutes after the start by index, and those within the band around their median."""
    minimum = bin_s * BIN_COVERAGE

    def valid(item: dict[str, Any]) -> bool:
        values, covered = item.get("values", {}), item.get("covered_s", {})
        load, heart = values.get(key), values.get("heart_rate_bpm")
        return (
            item.get("offset_s", 0) >= SKIP_S
            and covered.get(key, 0) >= minimum
            and covered.get("heart_rate_bpm", 0) >= minimum
            and load is not None
            and load >= lowest
            and heart is not None
            and 70 <= heart <= 220
        )

    by_index = {round(item["offset_s"] / bin_s): item for item in bins if valid(item)}
    if not by_index:
        return {}, set()
    typical = median(item["values"][key] for item in by_index.values())
    steady = {
        index for index, item in by_index.items() if abs(item["values"][key] / typical - 1) <= band
    }
    return by_index, steady


def steady_segment(
    bins: list[dict[str, Any]],
    bin_s: int,
    key: str = "speed_mps",
    band: float = SPEED_BAND,
    lowest: float = MIN_SPEED_MPS,
) -> list[dict[str, Any]]:
    """Return the first steady segment of at least 15 minutes, limited to 30 minutes."""
    by_index, steady = steady_minutes(bins, bin_s, key, band, lowest)
    if len(by_index) * bin_s < MIN_SEGMENT_S:
        return []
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
    minimum = MINIMUM_CHANGE[metric] * (first if metric in RELATIVE_CHANGE else 1)
    change = last - first
    if abs(change) < max(minimum, noise):
        status = "stable"
    elif metric in LOWER_IS_BETTER:
        status = "improving" if change < 0 else "declining"
    elif metric in HIGHER_IS_BETTER:
        status = "improving" if change > 0 else "declining"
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


def overall(
    trends: dict[str, dict[str, Any]], keys: tuple[str, ...] = ("pace", "heart_rate")
) -> str:
    statuses = [trends[key]["status"] for key in keys if key in trends]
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


def period_rows(
    store: Any, zone: ZoneInfo, start: date, end: date, sport: str = "running"
) -> list[sqlite3.Row]:
    first = datetime.combine(start, datetime.min.time(), zone).timestamp()
    last = datetime.combine(end + timedelta(days=1), datetime.min.time(), zone).timestamp()
    query = store.aerobic_runs if sport == "running" else store.aerobic_activities
    rows: list[sqlite3.Row] = query(first, last)
    return rows


# Cycling and rowing reuse the steady segment selection, comparison and trend assessment above.
# Cycling compares power with heart rate, because outdoor speed depends on terrain and wind.
# Rowing compares power where it is recorded, otherwise pace, and pace at a similar stroke rate.
ASSISTED_CYCLING = frozenset({"e_bike_fitness", "e_bike_mountain"})
MOUNTAIN_BIKING = frozenset({"mountain_biking", "downhill_biking", "bmx", "cyclocross"})
INDOOR_ACTIVITIES = frozenset({"indoor_cycling", "virtual_ride", "indoor_rowing"})
ENVIRONMENTS = {
    "running": ("outdoor", "indoor", "trail"),
    "cycling": ("outdoor", "mountain", "indoor"),
    "rowing": ("indoor", "outdoor"),
}
CYCLING_POWER_BAND = 0.25  # Minute power varies with terrain and gear changes.
MIN_CYCLING_POWER_W = 40  # Lower minute averages are mostly coasting.
MIN_ROWING_SPEED_MPS = 1.5
POWER_TOLERANCE = 0.10
STROKE_RATE_TOLERANCE_SPM = 2
AEROBIC_FTP_SHARE = 0.80  # Endurance and lower tempo power.
SPORT_TRENDS = {
    "cycling": ("power_at_heart_rate", "heart_rate_at_power"),
    "rowing": (
        "power_at_heart_rate",
        "heart_rate_at_power",
        "pace_at_heart_rate",
        "heart_rate_at_pace",
    ),
}


def environment(sport: str, kind: str) -> str | None:
    """The comparison group of an activity; assisted cycling has none."""
    if sport == "running":
        return running_surface(kind)
    if sport == "cycling":
        if kind in ASSISTED_CYCLING:
            return None
        if kind in INDOOR_ACTIVITIES:
            return "indoor"
        return "mountain" if kind in MOUNTAIN_BIKING else "outdoor"
    return "indoor" if kind in INDOOR_ACTIVITIES else "outdoor"


def bin_decoupling(
    bins: list[dict[str, Any]], bin_s: int, key: str, band: float, lowest: float
) -> float | None:
    """Decoupling of the longest uninterrupted steady stretch of at least 40 minutes."""
    by_index, steady = steady_minutes(bins, bin_s, key, band, lowest)
    best: list[int] = []
    current: list[int] = []
    for index in sorted(steady):
        current = current + [index] if current and index == current[-1] + 1 else [index]
        best = current if len(current) > len(best) else best
    if len(best) * bin_s < DECOUPLING_MIN_S:
        return None
    half = len(best) // 2

    def factor(indices: list[int]) -> float:
        items = [by_index[index] for index in indices]
        load, heart = weighted(items, key), weighted(items, "heart_rate_bpm")
        return (load or 0) / heart if heart else 0

    first, second = factor(best[:half]), factor(best[-half:])
    return round(100 * (1 - second / first), 1) if first > 0 else None


def observe_activity(
    row: sqlite3.Row, zone: ZoneInfo, sport: str
) -> tuple[Observation, str | None]:
    """One cycling or rowing observation per activity from its first steady segment."""
    metrics = json.loads(row["metrics"] or "{}")
    day = datetime.fromtimestamp(row["started"], zone).date()
    place = environment(sport, row["kind"]) or "assisted"
    bins = json.loads(row["bins"] or "[]")
    bin_s = int(row["bin_s"] or 0)
    if not bins or not bin_s:
        return Observation(row["id"], day, place), "no_recording"
    key, band, lowest = (
        ("power_w", CYCLING_POWER_BAND, MIN_CYCLING_POWER_W)
        if sport == "cycling"
        else ("speed_mps", SPEED_BAND, MIN_ROWING_SPEED_MPS)
    )
    decoupling = None if row["interval_workout"] else bin_decoupling(bins, bin_s, key, band, lowest)
    base = Observation(row["id"], day, place, decoupling_pct=decoupling)
    if row["race"]:
        return base, "not_aerobic"
    segment = steady_segment(bins, bin_s, key, band, lowest)
    if not segment:
        return base, "no_steady_segment"
    heart = weighted(segment, "heart_rate_bpm")
    power_items = [
        item
        for item in segment
        if item.get("covered_s", {}).get("power_w", 0) >= bin_s * BIN_COVERAGE
    ]
    power = weighted(power_items, "power_w") if len(power_items) >= 0.8 * len(segment) else None
    lthr = (json.loads(row["friel"]) if row["friel"] else {}).get("lthr_bpm")
    ftp = metrics.get("ftp_w")
    if heart is None:
        return base, "heart_rate_coverage"
    if (lthr and heart > AEROBIC_LTHR_SHARE * lthr) or (
        ftp and power and power > AEROBIC_FTP_SHARE * ftp
    ):
        return base, "not_aerobic"
    return (
        Observation(
            row["id"],
            day,
            place,
            len(segment) * bin_s,
            weighted(segment, "speed_mps"),
            heart,
            power,
            decoupling,
            weighted(segment, "stroke_rate_spm") if sport == "rowing" else None,
        ),
        None,
    )


def sport_report(results: list[tuple[Observation, str | None]], sport: str) -> dict[str, Any]:
    """Cycling or rowing development, compared with the period's median values."""
    efficient = [item for item, reason in results if reason is None]
    keys = (
        ("power_at_heart_rate", "heart_rate_at_power")
        if sport == "cycling"
        else (
            "power_at_heart_rate",
            "heart_rate_at_power",
            "pace_at_heart_rate",
            "heart_rate_at_pace",
            "pace_at_stroke_rate",
        )
    )
    series: dict[str, list[tuple[date, float]]] = {key: [] for key in keys}
    series["decoupling"] = [
        (item.day, item.decoupling_pct) for item, _ in results if item.decoupling_pct is not None
    ]
    basis: dict[str, float | None] = {}
    powered = [item for item in efficient if item.power_w]
    if efficient:
        heart = round(median(item.heart_rate_bpm or 0 for item in efficient))
        basis["heart_rate_bpm"] = heart
        if powered:
            power = median(item.power_w or 0 for item in powered)
            basis["power_w"] = round(power)
            for item in powered:
                assert item.power_w is not None and item.heart_rate_bpm is not None
                if abs(item.heart_rate_bpm - heart) <= HEART_RATE_TOLERANCE_BPM:
                    series["power_at_heart_rate"].append(
                        (item.day, item.power_w * heart / item.heart_rate_bpm)
                    )
                if abs(item.power_w / power - 1) <= POWER_TOLERANCE:
                    series["heart_rate_at_power"].append(
                        (item.day, item.heart_rate_bpm * power / item.power_w)
                    )
        moving = [item for item in efficient if item.speed_mps]
        if sport == "rowing" and moving:
            speed = median(item.speed_mps or 0 for item in moving)
            basis["pace_s_per_500_m"] = round(500 / speed, 1)
            for item in moving:
                assert item.speed_mps is not None and item.heart_rate_bpm is not None
                if abs(item.heart_rate_bpm - heart) <= HEART_RATE_TOLERANCE_BPM:
                    at_heart_rate = item.speed_mps * heart / item.heart_rate_bpm
                    series["pace_at_heart_rate"].append((item.day, 500 / at_heart_rate))
                if abs(item.speed_mps / speed - 1) <= SPEED_TOLERANCE:
                    series["heart_rate_at_pace"].append(
                        (item.day, item.heart_rate_bpm * speed / item.speed_mps)
                    )
            strokes = [item for item in moving if item.stroke_rate_spm]
            if strokes:
                rate = round(median(item.stroke_rate_spm or 0 for item in strokes))
                basis["stroke_rate_spm"] = rate
                series["pace_at_stroke_rate"] = [
                    (item.day, 500 / (item.speed_mps or 1))
                    for item in strokes
                    if abs((item.stroke_rate_spm or 0) - rate) <= STROKE_RATE_TOLERANCE_SPM
                ]
    if sport == "rowing" and len(series["power_at_heart_rate"]) >= MIN_TREND_OBSERVATIONS:
        # With reliable power, pace comparisons at the same heart rate repeat the same information.
        series.pop("pace_at_heart_rate")
        series.pop("heart_rate_at_pace")
    trends = {metric: assess(values, metric) for metric, values in series.items()}
    return {
        "assessment": overall(trends, SPORT_TRENDS[sport]),
        "method": "first_steady_aerobic_segment_of_15_to_30_min_compared_with_period_medians",
        "comparison_basis": {
            **basis,
            "heart_rate_tolerance_bpm": HEART_RATE_TOLERANCE_BPM,
            "power_tolerance_pct": round(POWER_TOLERANCE * 100),
            **(
                {"stroke_rate_tolerance_spm": STROKE_RATE_TOLERANCE_SPM}
                if sport == "rowing"
                else {}
            ),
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
            *(
                [
                    "rowing_machine_and_app_are_not_identified_so_measurements_may_differ_between_sources"
                ]
                if sport == "rowing"
                else ["outdoor_speed_is_not_compared_because_terrain_and_wind_dominate_it"]
            ),
            "decoupling_requires_an_uninterrupted_steady_effort_of_at_least_40_minutes",
        ],
    }


def performance(rows: list[sqlite3.Row], zone: ZoneInfo, sport: str, place: str) -> dict[str, Any]:
    """The shared website and MCP analysis for one sport and environment."""
    if sport == "running":
        return aerobic_efficiency(rows, zone, place)
    results = [
        observe_activity(row, zone, sport)
        for row in rows
        if activity_sport(row["kind"], parent=row["parent"]) == sport
        and environment(sport, row["kind"]) == place
    ]
    return {"sport": sport, "surface": place, **sport_report(results, sport)}
