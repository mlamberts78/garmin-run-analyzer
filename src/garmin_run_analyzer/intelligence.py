from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median, quantiles
from typing import Any

from .config import AthleteProfile
from .normalize import Metrics, pace


@dataclass(frozen=True)
class WeeklyVolume:
    low_m: float | None
    high_m: float | None
    used_weeks: int


def weekly_volume(
    anchor: date, runs: Iterable[tuple[date, float | None]], profile: AthleteProfile
) -> WeeklyVolume:
    buckets: dict[int, list[float | None]] = {}
    for day, distance_m in runs:
        age = (anchor - day).days
        if 1 <= age <= profile.volume_weeks * 7:
            buckets.setdefault((age - 1) // 7, []).append(distance_m)
    totals = [
        sum(value for value in distances if value is not None)
        for distances in buckets.values()
        if all(value is not None for value in distances)
    ]
    if len(totals) < profile.volume_min_weeks:
        return WeeklyVolume(None, None, len(totals))
    low, _, high = quantiles(totals, n=4, method="inclusive")
    return WeeklyVolume(low, high, len(totals))


@dataclass(frozen=True)
class Distribution:
    seconds: tuple[float, ...]
    included: int
    activities: int
    eligible_s: float | None
    analyzed_s: float
    valid_s: float
    coverage: float | None
    estimated: int

    @property
    def easy_pct(self) -> float | None:
        return 100 * sum(self.seconds[:2]) / self.valid_s if self.valid_s else None

    @property
    def quality(self) -> str:
        coverage = self.coverage or 0
        return next(
            name
            for minimum, name in ((95, "high"), (85, "good"), (70, "limited"), (0, "missing"))
            if coverage >= minimum
        )


def distribution(runs: Iterable[tuple[dict[str, Any] | None, float | None]]) -> Distribution:
    seconds = [0.0] * 5
    included = activities = known = estimated = 0
    eligible_s = analyzed_s = covered = 0.0
    for report, timer in runs:
        activities += 1
        timer = timer or (report or {}).get("timer_s")
        if timer is not None and timer > 0:
            eligible_s += timer
            known += 1
        if report is None:
            continue
        bins = report.get("seconds")
        if bins is None or len(bins) != 7:
            continue
        measured = sum(bins)
        if measured <= 0:
            continue
        included += 1
        estimated += int(
            report.get(
                "confidence",
                "estimated" if report.get("source") == "garmin_profile" else "recorded",
            )
            == "estimated"
        )
        for index, value in enumerate(bins):
            seconds[min(index, 4)] += value
        analyzed_s += timer or 0
        covered += min(timer, measured) if timer else 0
    total = sum(seconds)
    complete_timer = known == activities and eligible_s > 0
    return Distribution(
        tuple(seconds),
        included,
        activities,
        eligible_s if complete_timer else None,
        analyzed_s,
        total,
        100 * covered / eligible_s if complete_timer else None,
        estimated,
    )


def assess_distribution(
    result: Distribution, profile: AthleteProfile, *, partial: bool, race: bool
) -> str:
    easy = result.easy_pct
    if (
        easy is None
        or (result.coverage or 0) < profile.min_coverage
        or result.included < profile.min_zone_runs
    ):
        return "insufficient"
    if race or profile.phase in {"race", "taper", "recovery"}:
        return "phase"
    if result.estimated == result.included:
        return "estimated"
    if partial:
        return "provisional"
    if easy > profile.easy_max:
        return "mostly_easy"
    if easy >= profile.easy_min:
        return "balanced"
    if result.seconds[2] >= sum(result.seconds[3:]):
        return "more_easy"
    return "higher"


@dataclass(frozen=True)
class Classification:
    kind: str = "unknown"
    confidence: str = "unknown"


def classify(kind: str, metrics: Metrics, report: dict[str, Any] | None) -> Classification:
    report = report or {}
    if report.get("race") or kind in {"race", "running_race"}:
        return Classification("race", "recorded")
    workouts = report.get("workouts", [])
    if len(workouts) == 1:
        steps = workouts[0]["steps"]
        effort = {step["intensity"] for step in steps}
        if "INTERVAL" in effort or (
            {"REST", "RECOVERY"} & effort
            and any(step["duration_type"] == "REPEAT_UNTIL_STEPS_CMPLT" for step in steps)
        ):
            return Classification("interval", "recorded")
    if report.get("interval_workout") and not workouts:
        return Classification()
    intensity = distribution([(report.get("friel"), metrics.get("timer_s"))])
    if intensity.easy_pct is None or (intensity.coverage or 0) < 70:
        return Classification()
    if intensity.easy_pct >= 85:
        if metrics.get("timer_s", 0) >= 5400:
            return Classification("long", "inferred")
        if intensity.seconds[0] / intensity.valid_s >= 0.75 and metrics.get("timer_s", 0) <= 3600:
            return Classification("recovery", "inferred")
        return Classification("easy", "inferred")
    tempo, threshold = (value / intensity.valid_s for value in intensity.seconds[2:4])
    if threshold >= 0.30 and tempo <= threshold:
        return Classification("threshold", "inferred")
    if tempo >= 0.35:
        return Classification("tempo", "inferred")
    return Classification()


def running_surface(kind: str) -> str:
    if kind in {"treadmill_running", "indoor_running", "virtual_running"}:
        return "indoor"
    return "trail" if kind == "trail_running" else "outdoor"


def comparable_conditions(target: Metrics, other: Metrics, kind: str, other_kind: str) -> bool:
    if running_surface(kind) != running_surface(other_kind):
        return False
    for key, tolerance in (("timer_s", 0.25), ("distance_m", 0.2)):
        base = target.get(key)
        if not base or key not in other or abs(other[key] / base - 1) > tolerance:
            return False
    if "elevation_gain_m" in target and "elevation_gain_m" in other:
        a = target["elevation_gain_m"] / target["distance_m"]
        b = other["elevation_gain_m"] / other["distance_m"]
        if abs(a - b) > 0.007:
            return False
    return True


def comparable(target: Metrics, other: Metrics, kind: str, other_kind: str) -> bool:
    return (
        comparable_conditions(target, other, kind, other_kind)
        and "heart_rate_bpm" in target
        and "heart_rate_bpm" in other
        and abs(target["heart_rate_bpm"] - other["heart_rate_bpm"]) <= 7
        and pace(other.get("speed_mps")) is not None
    )


def aerobic_sample(
    trend: dict[str, Any], category: Classification
) -> tuple[float, float, float] | None:
    drift = trend.get("speed_hr_decoupling_pct")
    first, second = trend.get("first_half", {}), trend.get("second_half", {})
    if drift is None or category.kind in {"race", "interval", "threshold", "tempo"}:
        return None
    if not all(
        half.get("pace_s_per_km") and half.get("heart_rate_bpm") for half in (first, second)
    ):
        return None
    # Both halves describe equal elapsed time in the existing steady-run method.
    speed = sum(1000 / half["pace_s_per_km"] for half in (first, second)) / 2
    heart = sum(half["heart_rate_bpm"] for half in (first, second)) / 2
    return 1000 / speed, heart, drift


@dataclass(frozen=True)
class PersonalTrend:
    day: date
    latest: float
    recent: float | None
    baseline: float | None
    low: float | None
    high: float | None
    count: int


def personal_trend(observations: dict[date, float], as_of: date) -> PersonalTrend | None:
    available = {day: value for day, value in observations.items() if day <= as_of}
    if not available:
        return None
    latest = max(available)
    recent = [
        value for day, value in available.items() if latest - timedelta(days=6) <= day <= latest
    ]
    prior = [
        value for day, value in available.items() if latest - timedelta(days=28) <= day < latest
    ]
    if len(prior) < 7:
        return PersonalTrend(
            latest, available[latest], median(recent), None, None, None, len(prior)
        )
    low, _, high = quantiles(prior, n=4, method="inclusive")
    return PersonalTrend(
        latest, available[latest], median(recent), median(prior), low, high, len(prior)
    )
