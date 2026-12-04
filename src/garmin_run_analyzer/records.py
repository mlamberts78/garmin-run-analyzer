"""Personal records: Garmin Connect records and locally calculated best efforts.

Garmin-confirmed records come from the existing python-garminconnect session, because the
official Personal API has no personal record endpoint. They are synchronised by the worker and
are never replaced by a local calculation. Additional best efforts are calculated locally
from the stored per-minute series. Only continuous recording counts: a minute with a timer stop
or missing samples ends an effort. Efforts must span at least five minutes, because shorter
efforts cannot be measured reliably from minute averages; 1 km running and 500 m and 1,000 m
rowing are therefore not calculated. Distance efforts use elapsed minutes
and interpolate only within the final minute; power efforts use the recorded time-weighted
average, which includes zero-power coasting. Longest activities, elevation gain and FTP come
from the Garmin activity summary. Results are cached per activity by the worker.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from functools import partial
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from .aerobic import ENVIRONMENTS, environment, performance, period_rows
from .intelligence import classify
from .sports import activity_sport
from .util import compact

if TYPE_CHECKING:
    from .workout_service import WorkoutManager

EFFORTS_VERSION = 1
GARMIN_RECORDS_META = "personal_records"  # Stored by WorkoutManager.meta with its prefix.
GARMIN_RECORD_LIMIT = 500
# python-garminconnect documents these running record types (activityType "running"):
# times in seconds for the distances and the distance in metres for the longest run.
GARMIN_RUNNING_TYPES = {
    1: ("distance_1000", "1 km", "s"),
    2: ("distance_1609.344", "1 mijl", "s"),
    3: ("distance_5000", "5 km", "s"),
    4: ("distance_10000", "10 km", "s"),
    5: ("distance_21097.5", "Halve marathon", "s"),
    6: ("distance_42195", "Marathon", "s"),
    7: ("longest_distance", "Langste loop", "m"),
}
FULL_COVERAGE = 0.95
MIN_EFFORT_BINS = 5
MAX_SPEED_MPS = {"running": 7.0, "rowing": 7.0}  # Faster minute averages are recording errors.
RACE_DISTANCE_TOLERANCE = 0.015
DISTANCES = {
    "running": (
        ("1 mijl", 1609.344),
        ("5 km", 5000.0),
        ("10 km", 10000.0),
        ("15 km", 15000.0),
        ("10 mijl", 16093.44),
        ("Halve marathon", 21097.5),
        ("Marathon", 42195.0),
    ),
    "rowing": (
        ("2.000 m", 2000.0),
        ("5.000 m", 5000.0),
        ("10.000 m", 10000.0),
    ),
}
POWER_DURATIONS = {
    "cycling": (("5 minuten", 300), ("20 minuten", 1200), ("60 minuten", 3600)),
    "rowing": (("5 minuten", 300), ("20 minuten", 1200)),
}
DISTANCE_DURATIONS = {"rowing": (("30 minuten", 1800), ("60 minuten", 3600))}


def record_unit(key: str) -> str:
    if key.startswith("distance_in") or key == "longest_distance" or key == "elevation_gain":
        return "m"
    if key.startswith("distance_") or key == "longest_duration":
        return "s"
    return "W"


def key_for(metres: float) -> str:
    return str(int(metres) if metres.is_integer() else metres)


def stretches(bins: list[dict[str, Any]], bin_s: int, key: str, limit: float) -> list[list[float]]:
    """Runs of consecutive, completely recorded minutes with valid values of one key."""
    result: list[list[float]] = []
    previous = None
    for item in sorted(bins, key=lambda row: row.get("offset_s", 0)):
        value = item.get("values", {}).get(key)
        covered = item.get("covered_s", {}).get(key, 0)
        index = round(item.get("offset_s", 0) / bin_s)
        if value is None or covered < FULL_COVERAGE * bin_s or not 0 <= value <= limit:
            previous = None
            continue
        if previous is None or index != previous + 1:
            result.append([])
        result[-1].append(value)
        previous = index
    return result


def fastest_time(speeds: list[float], bin_s: int, distance: float) -> float | None:
    """Fastest elapsed time for a distance; the effort starts at the beginning of a minute."""
    metres = [speed * bin_s for speed in speeds]
    best = None
    end = 0
    covered = 0.0
    for start in range(len(metres)):
        while end < len(metres) and covered < distance:
            covered += metres[end]
            end += 1
        if covered < distance:
            break
        last = metres[end - 1]
        if end - start >= MIN_EFFORT_BINS and last > 0:
            seconds = (end - start - 1) * bin_s + (distance - (covered - last)) / last * bin_s
            best = seconds if best is None else min(best, seconds)
        covered -= metres[start]
    return round(best, 1) if best is not None else None


def best_window(values: list[float], size: int) -> float | None:
    if size < MIN_EFFORT_BINS or len(values) < size:
        return None
    total = sum(values[:size])
    best = total
    for index in range(size, len(values)):
        total += values[index] - values[index - size]
        best = max(best, total)
    return best / size


def efforts(bins: list[dict[str, Any]], bin_s: int, sport: str) -> dict[str, dict[str, float]]:
    """Best efforts of one activity, keyed by distance in metres or duration in seconds."""
    result: dict[str, dict[str, float]] = {"distance_s": {}, "power_w": {}, "distance_m": {}}
    if not bins or bin_s <= 0:
        return result
    if sport in DISTANCES:
        moving = stretches(bins, bin_s, "speed_mps", MAX_SPEED_MPS[sport])
        for _, metres in DISTANCES[sport]:
            times = [time for speeds in moving if (time := fastest_time(speeds, bin_s, metres))]
            if times:
                result["distance_s"][key_for(metres)] = min(times)
        for _, seconds in DISTANCE_DURATIONS.get(sport, ()):
            if seconds % bin_s:
                continue
            found = [
                value * bin_s
                for speeds in moving
                if (value := best_window(speeds, seconds // bin_s)) is not None
            ]
            if found:
                result["distance_m"][str(seconds)] = round(max(found) * seconds / bin_s, 1)
    for _, seconds in POWER_DURATIONS.get(sport, ()):
        if seconds % bin_s:
            continue
        found = [
            value
            for powers in stretches(bins, bin_s, "power_w", 2500)
            if (value := best_window(powers, seconds // bin_s)) is not None
        ]
        if found:
            result["power_w"][str(seconds)] = round(max(found), 1)
    return result


def record_sport(row: sqlite3.Row) -> str:
    return activity_sport(row["kind"], bool(row["is_run"]), parent=row["parent"])


def personal_records(
    rows: list[sqlite3.Row],
    zone: ZoneInfo,
    sport: str,
    place: str,
    start: date,
    end: date,
    garmin: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """All-time and selected-period records for one sport and environment.

    A Garmin-confirmed record is the all-time record of its category; local best efforts are
    reported next to it and never replace it.
    """
    selected = [
        row
        for row in rows
        if record_sport(row) == sport and environment(sport, row["kind"]) == place
    ]
    entries: dict[str, dict[str, Any]] = {}

    def offer(
        key: str, label: str, row: sqlite3.Row, value: float, source: str, lower: bool
    ) -> None:
        day = datetime.fromtimestamp(row["started"], zone).date()
        candidate = {
            "label": label,
            "value": value,
            "activity_id": row["id"],
            "date": day.isoformat(),
            "source": source,
            "running": bool(row["is_run"]),
        }
        entry = entries.setdefault(key, {"label": label, "lower_is_better": lower})

        def better(current: dict[str, Any] | None) -> bool:
            if current is None:
                return True
            return value < current["value"] if lower else value > current["value"]

        if better(entry.get("all_time")):
            entry["all_time"] = candidate
        if start <= day <= end and better(entry.get("period")):
            entry["period"] = candidate

    pending = 0
    for row in selected:
        metrics = json.loads(row["metrics"] or "{}")
        if row["has_series"] and row["efforts_version"] != EFFORTS_VERSION:
            pending += 1
        found = (
            json.loads(row["efforts"] or "{}") if row["efforts_version"] == EFFORTS_VERSION else {}
        )
        race = (
            sport == "running"
            and classify(row["kind"], metrics, {"race": bool(row["race"])}).kind == "race"
        )
        for label, metres in DISTANCES.get(sport, ()):
            key = key_for(metres)
            measured = metrics.get("distance_m")
            elapsed = metrics.get("elapsed_s") or metrics.get("timer_s")
            if (
                race
                and measured
                and elapsed
                and abs(measured / metres - 1) <= RACE_DISTANCE_TOLERANCE
            ):
                # The official race time counts; an estimate from its own minutes does not.
                offer(f"distance_{key}", label, row, elapsed, "race_result", True)
            elif (seconds := found.get("distance_s", {}).get(key)) is not None:
                offer(f"distance_{key}", label, row, seconds, "best_effort", True)
        for label, seconds in DISTANCE_DURATIONS.get(sport, ()):
            if (metres := found.get("distance_m", {}).get(str(seconds))) is not None:
                offer(
                    f"distance_in_{seconds}",
                    f"Afstand in {label}",
                    row,
                    metres,
                    "best_effort",
                    False,
                )
        for label, seconds in POWER_DURATIONS.get(sport, ()):
            if (watts := found.get("power_w", {}).get(str(seconds))) is not None:
                offer(f"power_{seconds}", f"Vermogen {label}", row, watts, "best_effort", False)
        summary = {
            "running": (("longest_distance", "Langste loop", "distance_m"),),
            "cycling": (
                ("longest_distance", "Langste rit", "distance_m"),
                ("longest_duration", "Langste duur", "timer_s"),
                ("elevation_gain", "Meeste hoogtemeters", "elevation_gain_m"),
                ("ftp", "Hoogste FTP", "ftp_w"),
            ),
            "rowing": (
                ("longest_distance", "Langste afstand", "distance_m"),
                ("longest_duration", "Langste sessie", "timer_s"),
            ),
        }[sport]
        for key, label, field in summary:
            if (value := metrics.get(field)) is not None and value > 0:
                offer(key, label, row, value, "garmin_summary", False)
    known = {row["id"]: row for row in rows}
    garmin = garmin or {}
    for item in garmin.get("records", []) if sport == "running" else []:
        documented = GARMIN_RUNNING_TYPES.get(item.get("type_id"))
        if not documented or item.get("activity_type") != "running":
            continue
        key, label, _ = documented
        local = known.get(item.get("activity_id"))
        if local is not None and environment("running", local["kind"]) != place:
            continue
        if local is None and place != "outdoor":
            continue  # Without the activity its environment is unknown; Garmin lists it as running.
        day = datetime.fromtimestamp(local["started"], zone).date() if local else None
        candidate = {
            "label": label,
            "value": item["value"],
            "activity_id": item.get("activity_id"),
            "date": day.isoformat() if day else None,
            "source": "garmin_record",
            "running": True,
            "linked": local is not None,
        }
        lower = key != "longest_distance"
        entry = entries.setdefault(key, {"label": label, "lower_is_better": lower})
        current = entry.get("garmin")
        if current is None or (
            item["value"] < current["value"] if lower else item["value"] > current["value"]
        ):
            entry["garmin"] = candidate
        if day and start <= day <= end:
            period = entry.get("period")
            if period is None or (
                item["value"] < period["value"] if lower else item["value"] > period["value"]
            ):
                entry["period"] = candidate
    for entry in entries.values():
        if "garmin" in entry:
            # Garmin Connect is authoritative; the local best effort stays visible separately.
            entry["calculated"] = entry.get("all_time")
            entry["all_time"] = entry.pop("garmin")
    order = [
        "distance_1000",
        *(f"distance_{key_for(metres)}" for _, metres in DISTANCES.get(sport, ())),
        *(f"distance_in_{seconds}" for _, seconds in DISTANCE_DURATIONS.get(sport, ())),
        *(f"power_{seconds}" for _, seconds in POWER_DURATIONS.get(sport, ())),
        "ftp",
        "longest_distance",
        "longest_duration",
        "elevation_gain",
    ]
    first = min((row["started"] for row in selected), default=None)
    return {
        "sport": sport,
        "surface": place,
        "records": [
            {"key": key, "unit": record_unit(key), **entries[key]}
            for key in order
            if key in entries and "all_time" in entries[key]
        ],
        "history_since": datetime.fromtimestamp(first, zone).date().isoformat() if first else None,
        "activities": len(selected),
        "pending_calculations": pending,
        "method": "best_efforts_from_continuous_per_minute_recordings_of_at_least_5_minutes",
        "garmin_records_fetched": garmin.get("fetched"),
    }


def text_field(value: object, limit: int = 80) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


def normalize_garmin_records(raw: object, types: object) -> list[dict[str, Any]] | None:
    """Validate Garmin records; only fields the library documents are interpreted."""
    if not isinstance(raw, list) or not isinstance(types, list):
        return None
    definitions = {
        item["id"]: item
        for item in types
        if isinstance(item, dict) and isinstance(item.get("id"), int)
    }
    records = []
    for item in raw[:GARMIN_RECORD_LIMIT]:
        if not isinstance(item, dict):
            continue
        type_id, value = item.get("typeId"), item.get("value")
        activity = item.get("activityId")
        if (
            not isinstance(type_id, int)
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 < value < 10_000_000
        ):
            continue
        definition = definitions.get(type_id, {})
        activity_type = text_field(item.get("activityType"), 40)
        documented = GARMIN_RUNNING_TYPES.get(type_id) if activity_type == "running" else None
        records.append(
            {
                "type_id": type_id,
                "type_key": text_field(definition.get("key")),
                "sport": text_field(definition.get("sport"), 40) or activity_type,
                "activity_type": activity_type,
                "value": float(value),
                "unit": documented[2] if documented else None,
                "activity_id": activity
                if isinstance(activity, int) and not isinstance(activity, bool) and activity > 0
                else None,
            }
        )
    return records


def refresh_garmin_records(service: WorkoutManager) -> None:
    """Synchronise Garmin personal records; earlier records stay when Garmin fails."""
    with service.exclusive():
        service.meta("personal_records_attempt", str(service.now()))
        client = service.connect()
        list_types = getattr(client, "get_personal_record_types", None)
        list_records = getattr(client, "get_personal_record", None)
        if list_types is None or list_records is None:
            return  # The installed python-garminconnect version does not offer records.
        types = service.execute(list_types)
        raw = service.execute(partial(list_records, include_history=True))
        records = normalize_garmin_records(raw, types)
        if records is None:
            return  # An unexpected response keeps the previously synchronised records.
        service.meta(GARMIN_RECORDS_META, compact({"fetched": service.now(), "records": records}))


def garmin_records(store: Any) -> dict[str, Any]:
    saved = store.meta(f"workouts_{GARMIN_RECORDS_META}")
    try:
        result = json.loads(saved) if saved else {}
    except ValueError:
        result = {}
    return result if isinstance(result, dict) else {}


def undocumented_garmin_records(garmin: dict[str, Any]) -> list[dict[str, Any]]:
    """Garmin records whose unit the library does not document; returned as raw values."""
    return [item for item in garmin.get("records", []) if item.get("unit") is None]


def performance_overview(
    store: Any, zone: ZoneInfo, sport: str, place: str, start: date, end: date, *, detailed: bool
) -> dict[str, Any]:
    """The Performance page analysis for MCP; compact unless details are requested."""
    report = performance(period_rows(store, zone, start, end, sport), zone, sport, place)
    series = report.pop("series")
    garmin = garmin_records(store)
    records = personal_records(store.record_rows(), zone, sport, place, start, end, garmin)
    if detailed:
        report["observations"] = {
            metric: [{"date": day.isoformat(), "value": round(value, 1)} for day, value in values]
            for metric, values in series.items()
        }
    else:
        for entry in records["records"]:
            entry.pop("period", None)
            entry.pop("calculated", None)
    result: dict[str, Any] = {
        "sport": sport,
        "environment": place,
        "period": {"start_date": start.isoformat(), "end_date": end.isoformat()},
        "performance": report,
        "personal_records": records,
    }
    if detailed:
        result["garmin_records_with_undocumented_unit"] = undocumented_garmin_records(garmin)
    return result


def compact_overview(store: Any, zone: ZoneInfo, start: date, end: date) -> dict[str, Any]:
    """Cycling and rowing development and all-time records of every recorded sport."""
    present = {record_sport(row) for row in store.record_rows()}
    overview: dict[str, Any] = {}
    for sport, places in ENVIRONMENTS.items():
        if sport not in present:
            continue
        for place in places:
            item = performance_overview(store, zone, sport, place, start, end, detailed=False)
            if not item["personal_records"]["activities"]:
                continue
            if sport == "running":
                item.pop("performance")  # Running efficiency is already in aerobic_efficiency.
            overview.setdefault(sport, {})[place] = item
    return overview
