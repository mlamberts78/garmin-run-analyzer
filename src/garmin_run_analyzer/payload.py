from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from functools import lru_cache
from importlib.resources import files
from typing import Any
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator

from .analysis import analyze, history_for
from .config import AppError, Config
from .fit import FitRun
from .garmin import Activity, Run
from .normalize import LIMITS, Metrics, pace, rounded
from .sports import INDOOR_TYPES, activity_sport
from .training import elevation_bins
from .util import compact

VERSION = 1
ACTIVITY_METRICS_VERSION = 1


@lru_cache(maxsize=1)
def validator() -> Draft202012Validator:
    schema = json.loads(
        files(__package__).joinpath("payload.schema.json").read_text(encoding="utf-8")
    )
    return Draft202012Validator(schema)


def validate(value: dict[str, Any]) -> None:
    if not validator().is_valid(value):
        raise AppError("invalid_payload_schema")


def validate_activity(value: dict[str, Any]) -> None:
    if not validator().evolve(schema={"$ref": "#/$defs/sportActivity"}).is_valid(value):
        raise AppError("invalid_activity_payload_schema")


def fit_laps(fit: FitRun | None) -> list[dict[str, Any]]:
    laps: list[dict[str, Any]] = []
    if fit:
        for start, metrics in sorted(fit.laps, key=lambda row: row[0]):
            if fit.start <= start <= fit.start + fit.summary["elapsed_s"]:
                laps.append(
                    {
                        "index": len(laps) + 1,
                        "offset_s": rounded(start - fit.start),
                        "metrics": metrics,
                        "source": "garmin_fit",
                    }
                )
    return laps


def build_activity(
    activity: Activity, details: Metrics, fit: FitRun | None, bin_seconds: int, warnings: list[str]
) -> dict[str, Any]:
    laps = fit_laps(fit)
    bins = analyze(fit, bin_seconds, None)["series"] if fit else []
    if fit and fit.elevations and activity.kind not in INDOOR_TYPES:
        by_offset = {row["offset_s"]: row for row in bins}
        for offset, height in elevation_bins(fit, bin_seconds).items():
            index = int(offset)
            row = by_offset.setdefault(index, {"offset_s": index, "values": {}, "covered_s": {}})
            row["values"]["elevation_m"] = height
        bins = [by_offset[offset] for offset in sorted(by_offset)]
    warnings = list(warnings)
    if fit is not None and not (
        any(row["values"] for row in bins) or any(lap["metrics"] for lap in laps)
    ):
        warnings.append("no_fit_records")
    metrics = {**(fit.summary if fit else {}), **activity.metrics, **details}
    if fit and "total_work_kj" in fit.summary:
        metrics["total_work_kj"] = fit.summary["total_work_kj"]
    if activity.kind in INDOOR_TYPES:
        for key in ("elevation_gain_m", "elevation_loss_m"):
            if not metrics.get(key):
                metrics.pop(key, None)
    derived = {}
    if activity_sport(activity.kind, parent=activity.sport) == "rowing":
        distance = metrics.get("distance_m", 0)
        speed = metrics.get("speed_mps", 0)
        if speed < 0.1 and distance > 0 and metrics.get("timer_s", 0) > 0:
            speed = distance / metrics["timer_s"]
        if speed >= 0.1:
            derived["rowing_pace_s_per_500_m"] = rounded(500 / speed)
        if (
            "distance_per_stroke_m" not in metrics
            and distance > 0
            and metrics.get("stroke_count", 0) > 0
        ):
            per_stroke = distance / metrics["stroke_count"]
            if per_stroke <= 30:
                derived["distance_per_stroke_m"] = rounded(per_stroke)
    payload = {
        "metrics_version": ACTIVITY_METRICS_VERSION,
        "metrics": metrics,
        "derived_metrics": derived,
        "partial": fit is None or bool(warnings),
        "warnings": warnings,
        "laps": laps,
        "time_series": {"bin_s": bin_seconds, "bins": bins},
    }
    return payload


def bounded_activity_report(payload: dict[str, Any], limit: int) -> dict[str, Any]:
    validate_activity(payload)
    result = payload | {"truncation": {"time_series_bins_omitted": 0, "laps_omitted": 0}}
    bins = payload["time_series"]["bins"]
    laps = payload["laps"]
    stride = 1
    while len(compact(result).encode("utf-8")) > limit and result["time_series"]["bins"]:
        stride *= 2
        kept = bins[::stride] if stride <= len(bins) else []
        result["time_series"] = payload["time_series"] | {"bins": kept}
        result["truncation"]["time_series_bins_omitted"] = len(bins) - len(kept)
    while len(compact(result).encode("utf-8")) > limit and result["laps"]:
        result["laps"] = result["laps"][: len(result["laps"]) // 2]
        result["truncation"]["laps_omitted"] = len(laps) - len(result["laps"])
    return result


def build(
    run: Run,
    details: Metrics,
    fit: FitRun | None,
    config: Config,
    *,
    warnings: list[str],
    history: list[tuple[datetime, str, Metrics]],
) -> dict[str, Any]:
    values: Metrics = {}
    sources: dict[str, str] = {}
    for origin, fields in (
        ("garmin_rest", run.metrics),
        ("garmin_rest", details),
        ("garmin_fit", fit.summary if fit else {}),
    ):
        # REST activity measurements retain Garmin Connect's post-processing when available.
        for key, value in fields.items():
            if key not in values or origin == "garmin_rest":
                values[key], sources[key] = value, origin
    speed = values.get("speed_mps")
    if speed is None and values.get("timer_s") and "distance_m" in values:
        derived_speed = values["distance_m"] / values["timer_s"]
        if 0 <= derived_speed <= LIMITS["speed_mps"][1]:
            speed = values["speed_mps"] = rounded(derived_speed)
            sources["speed_mps"] = "local"
    avg_pace = pace(speed)
    warnings = list(warnings)
    track = analyze(fit, config.bin_seconds, run.kind) if fit else None
    if track:
        warnings.extend(track["warnings"])
    if any(key not in values for key in ("distance_m", "timer_s", "elapsed_s")):
        warnings.append("core_measurements_missing")
    if (
        "timer_s" in values
        and "elapsed_s" in values
        and values["timer_s"] > values["elapsed_s"] + 1
    ):
        warnings.append("duration_inconsistent")
    payload = {
        "schema_version": VERSION,
        "attribution": "Data provided by Garmin. Derived values calculated locally.",
        "activity_id": run.id,
        "activity_type": run.kind,
        "start_time": run.start.astimezone(ZoneInfo(config.timezone)).isoformat(timespec="seconds"),
        "start_source": "garmin_rest",
        "partial": any(
            w in warnings
            for w in (
                "bootstrap_summary",
                "details_unavailable",
                "fit_unavailable",
                "core_measurements_missing",
                "no_fit_records",
            )
        ),
        "metrics": {
            name: {"value": values.get(name), "source": sources.get(name)}
            for name in LIMITS
            if name != "activity_training_load" or name in values
        },
        "average_pace_s_per_km": {
            "value": avg_pace,
            "source": "local" if avg_pace is not None else None,
        },
        "weather": None,
        "device_model": None,
        "laps": fit_laps(fit),
        "time_series": {
            "bin_s": config.bin_seconds,
            "source": "local",
            "input": "garmin_fit",
            "coverage": track["coverage"] if track else None,
            "bins": track["series"] if track else [],
        },
        "trend": {"source": "local", **track["trend"]} if track else None,
        "history": {"source": "local", **history_for(run.start, run.kind, values, history)},
        "warnings": sorted(set(warnings)),
        "truncation": {
            "time_series_bins_omitted": 0,
            "laps_omitted": 0,
            "comparison_omitted": False,
        },
    }
    validate(payload)
    return payload


def refresh_activity_type(
    payload: dict[str, Any], run: Run, history: list[tuple[datetime, str, Metrics]]
) -> None:
    if run.kind == "running" or payload["activity_type"] == run.kind:
        return
    metrics = {
        key: measurement["value"]
        for key, measurement in payload["metrics"].items()
        if measurement["value"] is not None
    }
    payload["activity_type"] = run.kind
    payload["history"] = {"source": "local", **history_for(run.start, run.kind, metrics, history)}


def bounded_report(payload: dict[str, Any], limit: int) -> dict[str, Any]:
    validate(payload)
    if len(compact(payload).encode("utf-8")) <= limit:
        return payload
    reduced = deepcopy(payload)
    bins = payload["time_series"]["bins"]
    stride = 1
    while reduced["time_series"]["bins"]:
        stride *= 2
        kept = bins[::stride] if stride <= len(bins) else []
        reduced["time_series"]["bins"] = kept
        reduced["truncation"]["time_series_bins_omitted"] = len(bins) - len(kept)
        if len(compact(reduced).encode("utf-8")) <= limit:
            break
    if (
        len(compact(reduced).encode("utf-8")) > limit
        and reduced["history"]["comparison"] is not None
    ):
        reduced["history"]["comparison"] = None
        reduced["truncation"]["comparison_omitted"] = True
    laps = payload["laps"]
    while len(compact(reduced).encode("utf-8")) > limit and reduced["laps"]:
        kept = reduced["laps"][: len(reduced["laps"]) // 2]
        reduced["laps"] = kept
        reduced["truncation"]["laps_omitted"] = len(laps) - len(kept)
    validate(reduced)
    if len(compact(reduced).encode("utf-8")) > limit:
        raise AppError("report_exceeds_limit")
    return reduced
