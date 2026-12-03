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
ACTIVITY_LIMITS: dict[str, tuple[float, float]] = {
    **LIMITS,
    "speed_mps": (0, 55),
    "max_speed_mps": (0, 55),
    "calories_kcal": (0, 100000),
    "steps": (0, 1000000),
    "cycling_cadence_rpm": (0, 255),
    "max_cycling_cadence_rpm": (0, 255),
    "stroke_rate_spm": (0, 350),
    "max_stroke_rate_spm": (0, 350),
    "stroke_count": (0, 1000000),
    "distance_per_stroke_m": (0, 30),
    "normalized_power_w": (0, 5000),
    "ftp_w": (1, 1500),
    "intensity_factor": (0, 5),
    "training_stress_score": (0, 100000),
    "total_work_kj": (0, 100000),
    "left_power_balance_pct": (0, 100),
}
CYCLING_METRICS = (
    "cycling_cadence_rpm",
    "max_cycling_cadence_rpm",
    "normalized_power_w",
    "ftp_w",
    "intensity_factor",
    "training_stress_score",
    "total_work_kj",
    "left_power_balance_pct",
)
ROWING_METRICS = ("stroke_rate_spm", "max_stroke_rate_spm", "stroke_count", "distance_per_stroke_m")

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
ACTIVITY_SAMPLE_METRICS = (
    "speed_mps",
    "heart_rate_bpm",
    "power_w",
    "cycling_cadence_rpm",
    "stroke_rate_spm",
)


def number(value: object, minimum: float, maximum: float) -> float | None:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and minimum <= value <= maximum
    ):
        return float(value)
    return None


def normalized(
    values: dict[str, Any],
    mapping: dict[str, str],
    factors: dict[str, float],
    *,
    limits: dict[str, tuple[float, float]] = LIMITS,
) -> Metrics:
    result: Metrics = {}
    for metric, key in mapping.items():
        low, high = limits[metric]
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


def activity_metrics(values: dict[str, Any], *, sport: str, details: bool = False) -> Metrics:
    rest = REST_DETAIL if details else REST_LIST
    mapping = {key: rest[key] for key in (*COMMON_REST, "power_w", "aerobic_training_effect")}
    mapping.update(max_speed_mps="maxSpeed", calories_kcal="calories")
    factors = {}
    if sport == "cycling":
        mapping.update(
            cycling_cadence_rpm="averageBikeCadence"
            if details
            else "averageBikingCadenceInRevPerMinute",
            max_cycling_cadence_rpm="maxBikeCadence"
            if details
            else "maxBikingCadenceInRevPerMinute",
            normalized_power_w="normalizedPower" if details else "normPower",
            ftp_w="functionalThresholdPower" if details else "maxFtp",
            training_stress_score="trainingStressScore",
        )
        if details:
            mapping["total_work_kj"] = "totalWork"
            factors["total_work_kj"] = 4.184
        else:
            mapping["intensity_factor"] = "intensityFactor"
    elif sport == "rowing":
        mapping.update(
            stroke_rate_spm="averageStrokeCadence" if details else "avgStrokeCadence",
            max_stroke_rate_spm="maxStrokeCadence",
            stroke_count="totalNumberOfStrokes" if details else "strokes",
            distance_per_stroke_m="averageStrokeDistance" if details else "avgStrokeDistance",
        )
        factors["distance_per_stroke_m"] = 1 if details else 0.01
    elif sport in {"walking", "hiking"}:
        mapping.update(steps="steps", cadence_spm=rest["cadence_spm"])
    return normalized(values, mapping, factors, limits=ACTIVITY_LIMITS)


def fit_metrics(
    values: dict[str, Any], *, summary: bool, running: bool = True, sport: str = "other"
) -> Metrics:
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
        if summary:
            mapping.update(max_speed_mps="enhanced_max_speed", calories_kcal="total_calories")
            if sport == "cycling":
                mapping.update(
                    normalized_power_w="normalized_power",
                    ftp_w="threshold_power",
                    intensity_factor="intensity_factor",
                    training_stress_score="training_stress_score",
                    total_work_kj="total_work",
                )
            elif sport == "rowing":
                mapping.update(
                    stroke_count="total_strokes", distance_per_stroke_m="avg_stroke_distance"
                )
    limits = LIMITS if running else ACTIVITY_LIMITS
    result = normalized(
        values, mapping, {"step_length_m": 0.001, "total_work_kj": 0.001}, limits=limits
    )
    if "speed_mps" not in result:
        result.update(
            normalized(
                values, {"speed_mps": "avg_speed" if summary else "speed"}, {}, limits=limits
            )
        )
    if not running and summary and "max_speed_mps" not in result:
        result.update(normalized(values, {"max_speed_mps": "max_speed"}, {}, limits=limits))
    if not running and summary and sport == "rowing" and "stroke_count" not in result:
        result.update(normalized(values, {"stroke_count": "total_cycles"}, {}, limits=limits))
    if not running and summary and sport == "cycling":
        balance = values.get("left_right_balance")
        if type(balance) is int and 0 <= balance < 65535:
            percent = (balance & 0x3FFF) / 100
            if percent <= 100:
                result["left_power_balance_pct"] = round(
                    100 - percent if balance & 0x8000 else percent, 2
                )

    rate = (
        "cadence_spm"
        if running
        else {"cycling": "cycling_cadence_rpm", "rowing": "stroke_rate_spm"}.get(sport)
    )
    if rate is None:
        return result
    # These are native FIT running RPM fields. REST running cadence is already in steps/min.
    for prefix, metric in (("avg_", rate), ("max_", f"max_{rate}")) if summary else (("", rate),):
        base = values.get(f"{prefix}cadence")
        if sport == "rowing" and summary:
            base = values.get(f"{prefix}paddlesport_cadence", base)
        cadence = number(base, 0, 175 if running else 254)
        fraction = number(values.get(f"{prefix}fractional_cadence"), 0, 0.9999)
        if cadence is not None:
            value = (cadence + (fraction or 0)) * (2 if running else 1)
            if value <= limits[metric][1]:
                result[metric] = round(value, 4)
    return result


def pace(speed: float | None) -> float | None:
    if speed is None or speed < 0.1:
        return None
    return round(1000 / speed, 2)


def rounded(value: float) -> float:
    assert math.isfinite(value)
    return round(value, 3)
