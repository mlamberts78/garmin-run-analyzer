from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppError
from .normalize import number, rounded
from .util import parse_time


@dataclass(frozen=True)
class Dataset:
    method: str
    range_days: int


DATASETS = {
    "daily_summary": Dataset("get_daily_summaries", 30),
    "hrv": Dataset("get_daily_hrv_summaries", 30),
    "sleep": Dataset("get_daily_sleep_summaries", 30),
    "vo2_max": Dataset("get_daily_vo2_max", 30),
    "weight": Dataset("get_weight_measurements", 30),
    "hrv_night": Dataset("get_daily_hrv", 1),
    "heart_rate": Dataset("get_daily_heart_rate", 1),
    "body_battery": Dataset("get_daily_body_battery", 1),
    "pulse_ox": Dataset("get_daily_spo2", 1),
}
SINGLE_DATE_METHODS = {"hrv_night", "heart_rate", "pulse_ox"}
HISTORY_DATASETS = ("daily_summary", "hrv", "sleep", "vo2_max", "weight")
DETAIL_DATASETS = tuple(dataset for dataset in DATASETS if dataset not in HISTORY_DATASETS)
UNSUPPORTED_METRICS = dict.fromkeys(
    ("training_readiness", "training_status", "acute_training_load", "load_focus", "recovery_time"),
    "not_exposed_by_garmin_personal_api",
)


@dataclass(frozen=True)
class Metric:
    key: str
    unit: str
    low: float
    high: float


SUMMARY = {
    "resting_or_min_heart_rate": Metric("heartRate.restingValue", "bpm", 1, 255),
    "min_heart_rate": Metric("heartRate.minValue", "bpm", 1, 255),
    "max_heart_rate": Metric("heartRate.maxValue", "bpm", 1, 255),
    "steps": Metric("movement.steps.value", "steps", 0, 250000),
    "step_goal": Metric("movement.steps.goal", "steps", 0, 250000),
    "step_distance": Metric("movement.steps.distanceInMeters", "m", 0, 1000000),
    "moderate_intensity": Metric("intensityMinutes.moderate", "min", 0, 1500),
    "vigorous_intensity": Metric("intensityMinutes.vigorous", "min", 0, 1500),
    "active_energy": Metric("calories.burnedActive", "kcal", 0, 30000),
    "stress_average": Metric("stress.avgLevel", "score_0_100", 0, 100),
    "stress_max": Metric("stress.maxLevel", "score_0_100", 0, 100),
    "stress_high_duration": Metric("stress.highStressDurationInMillis", "ms", 0, 90000000),
    "body_battery_latest": Metric("bodyBattery.latestValue", "score_0_100", 0, 100),
    "body_battery_min": Metric("bodyBattery.minValue", "score_0_100", 0, 100),
    "body_battery_max": Metric("bodyBattery.maxValue", "score_0_100", 0, 100),
    "body_battery_charged": Metric("bodyBattery.chargedValue", "points", 0, 300),
    "body_battery_drained": Metric("bodyBattery.drainedValue", "points", 0, 300),
    "respiration_average": Metric("respiration.avgValue", "breaths/min", 1, 100),
    "respiration_min": Metric("respiration.minValue", "breaths/min", 1, 100),
    "respiration_max": Metric("respiration.maxValue", "breaths/min", 1, 100),
    "respiration_latest": Metric("respiration.latestValue", "breaths/min", 1, 100),
    "spo2_average": Metric("pulseOx.avgValue", "%", 0, 100),
    "spo2_min": Metric("pulseOx.minValue", "%", 0, 100),
    "spo2_latest": Metric("pulseOx.latestValue", "%", 0, 100),
}
HRV = {
    "hrv_nightly_average": Metric("lastNightAvg", "ms", 1, 500),
    "hrv_7_day_average": Metric("weeklyAvg", "ms", 1, 500),
    "hrv_baseline_balanced_low": Metric("baseline.balancedLow", "ms", 1, 500),
    "hrv_baseline_balanced_high": Metric("baseline.balancedUpper", "ms", 1, 500),
    "hrv_baseline_low_upper": Metric("baseline.lowUpper", "ms", 1, 500),
}
HRV_STATUSES = {"POOR", "LOW", "UNBALANCED", "BALANCED"}
SLEEP = {
    "sleep_duration": Metric("sleepTimeSeconds", "s", 0, 90000),
    "sleep_deep": Metric("deepSleepSeconds", "s", 0, 90000),
    "sleep_light": Metric("lightSleepSeconds", "s", 0, 90000),
    "sleep_rem": Metric("remSleepSeconds", "s", 0, 90000),
    "sleep_awake": Metric("awakeSleepSeconds", "s", 0, 90000),
    "nap_duration": Metric("napTimeSeconds", "s", 0, 90000),
    "sleep_score": Metric("sleepScores.overall.value", "score_0_100", 0, 100),
    "sleep_respiration_average": Metric("averageRespirationValue", "breaths/min", 1, 100),
    "sleep_spo2_average": Metric("averageSpO2Value", "%", 0, 100),
}
HEART_RATE = {
    "resting_heart_rate": Metric("restingHeartRate", "bpm", 1, 255),
    "resting_heart_rate_7_day_average": Metric("lastSevenDaysAvgRestingHeartRate", "bpm", 1, 255),
    "heart_rate_daily_min": Metric("minHeartRate", "bpm", 1, 255),
    "heart_rate_daily_max": Metric("maxHeartRate", "bpm", 1, 255),
}
BODY_BATTERY = {
    "body_battery_report_charged": Metric("charged", "points", 0, 300),
    "body_battery_report_drained": Metric("drained", "points", 0, 300),
}
PULSE_OX = {
    "spo2_report_average": Metric("averageSpO2", "%", 0, 100),
    "spo2_report_min": Metric("lowestSpO2", "%", 0, 100),
    "spo2_report_latest": Metric("latestSpO2", "%", 0, 100),
    "spo2_7_day_average": Metric("lastSevenDaysAvgSpO2", "%", 0, 100),
}
VO2_TYPES = ("generic", "cycling", "rowing")
WEIGHT = Metric("weight", "kg", 1, 650)
WEIGH_IN_METRICS = {
    "weight_kg": WEIGHT,
    "body_fat_pct": Metric("bodyFat", "%", 0.1, 100),
    "muscle_mass_kg": Metric("muscleMass", "kg", 1, 650),
}
WEIGH_IN_TIMESTAMPS = {
    "weight_kg": "weight_measured_at",
    "body_fat_pct": "body_fat_measured_at",
    "muscle_mass_kg": "muscle_mass_measured_at",
}
WEIGH_IN_VERSION = 2
METRIC_GROUPS = {
    "daily_summary": SUMMARY,
    "hrv": HRV,
    "sleep": SLEEP,
    "heart_rate": HEART_RATE,
    "body_battery": BODY_BATTERY,
    "pulse_ox": PULSE_OX,
    "weight": WEIGH_IN_METRICS,
}
TIMESTAMPS = {
    "daily_summary": {
        "wellness_latest": "wellnessChronology.endTimestampGmt",
        "respiration_latest": "respiration.latestTimestampGmt",
        "spo2_latest": "pulseOx.latestTimestampGmt",
    },
    "hrv": {"hrv_summary_created": "createTimeStamp"},
    "sleep": {"sleep_start": "sleepStartTimestampGMT", "sleep_end": "sleepEndTimestampGMT"},
    "pulse_ox": {"spo2_report_latest": "latestSpO2TimestampGMT"},
}
SERIES = {
    "heart_rate": (
        "heartRateValues",
        "heartRateValueDescriptors",
        "key",
        "index",
        "heartrate",
        "bpm",
        1,
        255,
    ),
    "body_battery": (
        "bodyBatteryValuesArray",
        "bodyBatteryValueDescriptorDTOList",
        "bodyBatteryValueDescriptorKey",
        "bodyBatteryValueDescriptorIndex",
        "bodyBatteryLevel",
        "score_0_100",
        0,
        100,
    ),
}


def metric_definitions(datasets: tuple[str, ...]) -> dict[str, dict[str, str]]:
    definitions = {
        name: {"unit": spec.unit, "dataset": dataset, "source": "garmin_rest"}
        for dataset in datasets
        for name, spec in METRIC_GROUPS.get(dataset, {}).items()
    }
    if "hrv" in datasets:
        definitions["hrv_status"] = {"unit": "category", "dataset": "hrv", "source": "garmin_rest"}
    if "vo2_max" in datasets:
        definitions.update(
            {
                f"vo2_max_{sport}": {
                    "unit": "mL/kg/min",
                    "dataset": "vo2_max",
                    "source": "garmin_rest",
                }
                for sport in VO2_TYPES
            }
        )
    return definitions


def field(row: object, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(row, dict):
            return None
        row = row.get(part)
    return row


def timestamp(value: object) -> datetime | None:
    if isinstance(value, dict):
        value = value.get("date")
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) == 13:
        value = int(value)
    millis = number(value, 946684800000, 4102444800000)
    if millis is not None:
        return datetime.fromtimestamp(millis / 1000, UTC)
    try:
        return parse_time(value)
    except (AppError, OverflowError):
        return None


def rows_for(dataset: str, raw: object) -> list[object]:
    if raw is None or raw == {}:
        return []
    if dataset in {"daily_summary", "hrv"} and isinstance(raw, dict):
        raw = raw.get("data" if dataset == "daily_summary" else "hrvSummaries")
    elif dataset == "sleep" and isinstance(raw, dict):
        raw = raw.get("dailySleepDTO", raw)
    if isinstance(raw, dict) and dataset in {"sleep", "heart_rate", "pulse_ox"}:
        return [raw]
    if isinstance(raw, list) and len(raw) <= 500:
        return raw
    raise AppError("invalid_health_response")


def mass_kg(value: object, minimum: float, maximum: float) -> float | None:
    kg = number(value, minimum, maximum)
    if kg is not None:
        return kg
    # Weigh-in mass fields can also be reported in grams.
    grams = number(value, minimum * 1000, maximum * 1000)
    return grams / 1000 if grams is not None else None


def weight_kg(value: object) -> float | None:
    return mass_kg(value, WEIGHT.low, WEIGHT.high)


def weigh_in_time(report: dict[str, Any], key: str) -> str | None:
    stamps = report["timestamps"]
    if report.get("weigh_in_version") != WEIGH_IN_VERSION:
        return stamps.get("weight_measured_at")
    return stamps.get(WEIGH_IN_TIMESTAMPS[key])


def merge_weigh_in(target: dict[str, Any], other: dict[str, Any]) -> None:
    """Keep the latest valid observation separately for each composition field."""
    for key, stamp in WEIGH_IN_TIMESTAMPS.items():
        if key not in other["values"]:
            continue
        at = weigh_in_time(other, key)
        if key in target["values"]:
            current = weigh_in_time(target, key)
            if at is None or (current is not None and parse_time(at) <= parse_time(current)):
                continue
        target["values"][key] = other["values"][key]
        if at is not None:
            target["timestamps"][stamp] = at


def weigh_in_rows(raw: object) -> tuple[str, list[Any]]:
    if raw is None or raw == {}:
        return "empty", []
    if isinstance(raw, list) and len(raw) <= 500:
        return "list", raw
    if isinstance(raw, dict):
        for key in ("dailyWeightSummaries", "dateWeightList"):
            if key in raw:
                rows = raw[key]
                if rows is None or (isinstance(rows, list) and len(rows) <= 500):
                    return key, rows or []
                break
        else:
            if raw.keys() <= {"totalAverage", "previousDateWeight", "nextDateWeight"}:
                return "range_context_only", []
    raise AppError("unknown_weight_response")


def weigh_in_value(raw: object) -> object:
    if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6})?", raw):
        return float(raw)
    return raw


def weigh_in_values(measurement: dict[str, Any]) -> dict[str, float]:
    weight = weight_kg(weigh_in_value(measurement.get("weight")))
    fat = WEIGH_IN_METRICS["body_fat_pct"]
    muscle = WEIGH_IN_METRICS["muscle_mass_kg"]
    values = {
        "weight_kg": weight,
        "body_fat_pct": number(weigh_in_value(measurement.get(fat.key)), fat.low, fat.high),
        "muscle_mass_kg": mass_kg(
            weigh_in_value(measurement.get(muscle.key)), muscle.low, weight or muscle.high
        ),
    }
    return {key: rounded(value) for key, value in values.items() if value is not None}


def normalize_weights(
    raw: object, start: date, end: date, zone: ZoneInfo, *, check: dict[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    reports: dict[str, dict[str, Any]] = {}
    unusable = False
    shape, rows = weigh_in_rows(raw)
    if check is not None:
        check.update(
            shape=shape,
            rows=len(rows),
            measurements=0,
            usable_rows=0,
            reported_fields=dict.fromkeys(WEIGH_IN_METRICS, 0),
        )
    for row in rows:
        if not isinstance(row, dict):
            raise AppError("unknown_weight_response")
        summary_day = row.get("summaryDate")
        additional = row.get("allWeightMetrics")
        entries: list[object] = [row]
        if "latestWeight" in row or "allWeightMetrics" in row or "summaryDate" in row:
            entries = [row.get("latestWeight")]
            if isinstance(additional, list):
                entries.extend(additional)
            if row.get("numOfWeightEntries", 0) and not any(entries):
                raise AppError("weight_entries_missing")
        for measurement in entries:
            if not isinstance(measurement, dict):
                continue
            supplied = [
                key
                for key, spec in WEIGH_IN_METRICS.items()
                if measurement.get(spec.key) not in (None, 0, "0", "")
            ]
            if check is not None:
                check["measurements"] += 1
                for key in supplied:
                    check["reported_fields"][key] += 1
            values = weigh_in_values(measurement)
            if not values:
                unusable |= bool(supplied)
                continue
            if check is not None:
                check["usable_rows"] += 1
            calendar = measurement.get("calendarDate")
            if summary_day is not None and calendar not in (None, summary_day):
                continue
            at = timestamp(measurement.get("timestampGMT"))
            calendar = calendar or summary_day
            if calendar is None:
                # The DTO's date field encodes the local calendar date as epoch milliseconds.
                local = timestamp(measurement.get("date"))
                if local is not None:
                    calendar = local.date().isoformat()
                elif at is not None:
                    calendar = at.astimezone(zone).date().isoformat()
            if not isinstance(calendar, str) or len(calendar) != 10:
                raise AppError("invalid_health_date")
            try:
                day = date.fromisoformat(calendar)
            except ValueError:
                raise AppError("invalid_health_date") from None
            if not start <= day <= end:
                continue
            timestamps = (
                {WEIGH_IN_TIMESTAMPS[key]: at.isoformat() for key in values}
                if at is not None
                else {}
            )
            reading = {
                "values": values,
                "timestamps": timestamps,
                "series": {},
                "weigh_in_version": WEIGH_IN_VERSION,
            }
            existing = reports.setdefault(day.isoformat(), reading)
            if existing is not reading:
                merge_weigh_in(existing, reading)
    if not reports and unusable:
        raise AppError("unusable_weight_measurement")
    return reports


def sampled_values(dataset: str, row: dict[str, Any], day: date, zone: ZoneInfo) -> dict[str, Any]:
    array_key, descriptor_key, name_key, index_key, value_key, unit, low, high = SERIES[dataset]
    raw = row.get(array_key)
    if not isinstance(raw, list):
        return {}
    descriptors = row.get(descriptor_key)
    if not isinstance(descriptors, list):
        return {}
    indexes = {}
    for item in descriptors:
        if isinstance(item, dict) and item.get(name_key) in ("timestamp", value_key):
            index = item.get(index_key)
            if type(index) is int and 0 <= index <= 16:
                indexes[item[name_key]] = index
    if not {"timestamp", value_key} <= indexes.keys() or indexes["timestamp"] == indexes[value_key]:
        return {}
    bins: dict[int, tuple[datetime, float]] = {}
    for pair in raw:
        if not isinstance(pair, list) or len(pair) <= max(indexes.values()):
            continue
        at = timestamp(pair[indexes["timestamp"]])
        value = number(pair[indexes[value_key]], low, high)
        if at is None or value is None or at.astimezone(zone).date() != day:
            continue
        # Keep the newest observed value per five-minute UTC bin, never interpolate.
        bucket = int(at.timestamp()) // 300
        if bucket not in bins or at > bins[bucket][0]:
            bins[bucket] = (at, value)
    return (
        {"unit": unit, "points": [[at.isoformat(), value] for at, value in sorted(bins.values())]}
        if bins
        else {}
    )


def normalize_health(
    dataset: str, raw: object, start: date, end: date, zone: ZoneInfo
) -> dict[str, dict[str, Any]]:
    if dataset == "weight":
        return normalize_weights(raw, start, end, zone)
    if dataset == "hrv_night":
        day = field(raw, "hrvSummary.calendarDate")
        if day == start.isoformat() and (end_time := timestamp(field(raw, "sleepEndTimestampGMT"))):
            return {
                day: {
                    "values": {},
                    "timestamps": {"hrv_sleep_end": end_time.isoformat()},
                    "series": {},
                }
            }
        return {}
    days: dict[str, dict[str, Any]] = {}

    def add(row: dict[str, Any], calendar: object, sport: str | None = None) -> None:
        if isinstance(calendar, dict):
            calendar = calendar.get("localDate")
        if not isinstance(calendar, str) or len(calendar) != 10:
            raise AppError("invalid_health_date")
        try:
            day = date.fromisoformat(calendar)
        except ValueError:
            raise AppError("invalid_health_date") from None
        if not start <= day <= end:
            return
        output = days.setdefault(day.isoformat(), {"values": {}, "timestamps": {}, "series": {}})
        values = output["values"]
        if sport:
            value = number(row.get("vo2MaxPreciseValue"), 1, 150)
            if value is None:
                value = number(row.get("vo2MaxValue"), 1, 150)
            if value is not None:
                values[f"vo2_max_{sport}"] = rounded(value)
            return
        for name, spec in METRIC_GROUPS[dataset].items():
            value = number(field(row, spec.key), spec.low, spec.high)
            if value is not None:
                values[name] = rounded(value)
        if (
            dataset == "hrv"
            and isinstance(status := row.get("status"), str)
            and status in HRV_STATUSES
        ):
            values["hrv_status"] = status
        for name, path in TIMESTAMPS.get(dataset, {}).items():
            raw_time = field(row, path)
            # HRV creation time has no guaranteed offset in the range endpoint.
            if name == "hrv_summary_created":
                try:
                    if (
                        not isinstance(raw_time, str)
                        or len(raw_time) > 40
                        or datetime.fromisoformat(raw_time).tzinfo is None
                    ):
                        continue
                except ValueError:
                    continue
            if at := timestamp(raw_time):
                output["timestamps"][name] = at.isoformat()
        if dataset == "sleep" and row.get("sleepWindowConfirmed") is True:
            output["sleep_window_confirmed"] = True
        if dataset in SERIES and (series := sampled_values(dataset, row, day, zone)):
            output["series"][dataset] = series

    for row in rows_for(dataset, raw):
        if not isinstance(row, dict):
            raise AppError("invalid_health_response")
        if dataset == "vo2_max":
            for sport in VO2_TYPES:
                if isinstance(item := row.get(sport), dict):
                    add(item, item.get("calendarDate"), sport)
        else:
            if (
                dataset == "daily_summary"
                and str(row.get("source") or "garmin").lower() != "garmin"
            ):
                continue
            add(row, row.get("date" if dataset == "body_battery" else "calendarDate"))
    return {day: value for day, value in days.items() if value["values"] or value["series"]}
