from __future__ import annotations

import math
from typing import Any

type Metrics = dict[str, float]
TRAINING_EFFECTS = ("aerobic_training_effect", "anaerobic_training_effect")
TRAINING_METRICS = ("activity_training_load", *TRAINING_EFFECTS)

# Canonical units encoded in the public field names and enforced by the payload schema.
LIMITS: dict[str, tuple[float, float]] = {
    "distance_m": (0, 2_000_000),
    "moving_s": (0, 604800),
    "timer_s": (0, 604800),
    "elapsed_s": (0, 604800),
    "speed_mps": (0, 20),
    "elevation_gain_m": (0, 30000),
    "elevation_loss_m": (0, 30000),
    "heart_rate_bpm": (1, 255),
    "max_heart_rate_bpm": (1, 255),
    "power_w": (0, 5000),
    "max_power_w": (0, 5000),
    "cadence_spm": (0, 350),
    "max_cadence_spm": (0, 350),
    "step_length_m": (0, 10),
    "ground_contact_ms": (0, 2000),
    "vertical_oscillation_mm": (0, 1000),
    "vertical_ratio_pct": (0, 100),
    "aerobic_training_effect": (0, 5),
    "anaerobic_training_effect": (0, 5),
    "activity_training_load": (0, 100000),
}

COMMON_REST = {
    "activity_training_load": "activityTrainingLoad",
    "distance_m": "distance",
    "timer_s": "duration",
    "moving_s": "movingDuration",
    "elapsed_s": "elapsedDuration",
    "speed_mps": "averageSpeed",
    "elevation_gain_m": "elevationGain",
    "elevation_loss_m": "elevationLoss",
    "heart_rate_bpm": "averageHR",
    "max_heart_rate_bpm": "maxHR",
    "max_power_w": "maxPower",
    "anaerobic_training_effect": "anaerobicTrainingEffect",
}
REST_LIST = {
    **COMMON_REST,
    "power_w": "avgPower",
    "cadence_spm": "averageRunningCadenceInStepsPerMinute",
    "max_cadence_spm": "maxRunningCadenceInStepsPerMinute",
    "step_length_m": "avgStrideLength",
    "ground_contact_ms": "avgGroundContactTime",
    "vertical_oscillation_mm": "avgVerticalOscillation",
    "vertical_ratio_pct": "avgVerticalRatio",
    "aerobic_training_effect": "aerobicTrainingEffect",
}
REST_DETAIL = {
    **COMMON_REST,
    "power_w": "averagePower",
    "cadence_spm": "averageRunCadence",
    "max_cadence_spm": "maxRunCadence",
    "step_length_m": "strideLength",
    "ground_contact_ms": "groundContactTime",
    "vertical_oscillation_mm": "verticalOscillation",
    "vertical_ratio_pct": "verticalRatio",
    "aerobic_training_effect": "trainingEffect",
}
FIT_SUMMARY = {
    "distance_m": "total_distance",
    "timer_s": "total_timer_time",
    "moving_s": "total_moving_time",
    "elapsed_s": "total_elapsed_time",
    "speed_mps": "enhanced_avg_speed",
    "elevation_gain_m": "total_ascent",
    "elevation_loss_m": "total_descent",
    "heart_rate_bpm": "avg_heart_rate",
    "max_heart_rate_bpm": "max_heart_rate",
    "power_w": "avg_power",
    "max_power_w": "max_power",
    "step_length_m": "avg_step_length",
    "ground_contact_ms": "avg_stance_time",
    "vertical_oscillation_mm": "avg_vertical_oscillation",
    "vertical_ratio_pct": "avg_vertical_ratio",
    "aerobic_training_effect": "total_training_effect",
    "anaerobic_training_effect": "total_anaerobic_training_effect",
}
FIT_RECORD = {
    "speed_mps": "enhanced_speed",
    "heart_rate_bpm": "heart_rate",
    "power_w": "power",
    "step_length_m": "step_length",
    "ground_contact_ms": "stance_time",
    "vertical_oscillation_mm": "vertical_oscillation",
    "vertical_ratio_pct": "vertical_ratio",
}
SAMPLE_METRICS = (*FIT_RECORD, "cadence_spm")


def number(value: object, minimum: float, maximum: float) -> float | None:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and minimum <= value <= maximum
    ):
        return float(value)
    return None


def normalized(
    values: dict[str, Any], mapping: dict[str, str], factors: dict[str, float]
) -> Metrics:
    result: Metrics = {}
    for metric, key in mapping.items():
        low, high = LIMITS[metric]
        factor = factors.get(metric, 1.0)
        value = number(values.get(key), low / factor, high / factor)
        if value is not None:
            result[metric] = round(value * factor, 4)
    return result


def rest_metrics(values: dict[str, Any], *, details: bool = False) -> Metrics:
    return normalized(
        values,
        REST_DETAIL if details else REST_LIST,
        {"step_length_m": 0.01, "vertical_oscillation_mm": 10},
    )


def activity_metrics(values: dict[str, Any], *, rowing: bool, details: bool = False) -> Metrics:
    mapping = REST_DETAIL if details else REST_LIST
    keys: tuple[str, ...] = (
        "distance_m",
        "timer_s",
        "heart_rate_bpm",
        "power_w",
        *TRAINING_METRICS,
    )
    if details:
        keys += (
            "elapsed_s",
            "moving_s",
            "max_heart_rate_bpm",
            "max_power_w",
            "elevation_gain_m",
            "elevation_loss_m",
        )
    metrics = normalized(
        values,
        {key: mapping[key] for key in keys},
        {},
    )
    stroke_key = "averageStrokeCadence" if details else "avgStrokeCadence"
    rate = number(values.get(stroke_key), 0, 350) if rowing else None
    if rate is not None:
        metrics["stroke_rate_spm"] = round(rate, 4)
    return metrics


def fit_metrics(values: dict[str, Any], *, summary: bool, running: bool = True) -> Metrics:
    mapping = FIT_SUMMARY if summary else FIT_RECORD
    if not running:
        keys = (
            (
                "distance_m",
                "timer_s",
                "elapsed_s",
                "moving_s",
                "speed_mps",
                "elevation_gain_m",
                "elevation_loss_m",
                "heart_rate_bpm",
                "max_heart_rate_bpm",
                "power_w",
                "max_power_w",
                *TRAINING_EFFECTS,
            )
            if summary
            else ("speed_mps", "heart_rate_bpm", "power_w")
        )
        mapping = {key: mapping[key] for key in keys}
    result = normalized(values, mapping, {"step_length_m": 0.001})
    if "speed_mps" not in result:
        result.update(normalized(values, {"speed_mps": "avg_speed" if summary else "speed"}, {}))
    if not running:
        return result
    # These are native FIT running RPM fields. REST running cadence is already in steps/min.
    for prefix, metric in (
        (("avg_", "cadence_spm"), ("max_", "max_cadence_spm"))
        if summary
        else (("", "cadence_spm"),)
    ):
        cadence = number(values.get(f"{prefix}cadence"), 0, 175)
        fraction = number(values.get(f"{prefix}fractional_cadence"), 0, 0.9999)
        if cadence is not None and (steps := (cadence + (fraction or 0)) * 2) <= 350:
            result[metric] = round(steps, 4)
    return result


def pace(speed: float | None) -> float | None:
    if speed is None or speed < 0.1:
        return None
    return round(1000 / speed, 2)


def rounded(value: float) -> float:
    assert math.isfinite(value)
    return round(value, 3)
