from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import median

ACTIVITY_LOAD_DAYS = 90
MIN_ACTIVITY_SCORES = 8
VISIBLE_LOAD_PERIODS = {"day": 14, "week": 6, "month": 6}
RECOVERY_BASELINE_DAYS = 28
MIN_RECOVERY_BASELINE = 7
type ActivityScore = tuple[float, float]


@dataclass(frozen=True)
class LoadTotal:
    points: float | None
    scored: int
    activities: int

    @property
    def complete(self) -> bool:
        return self.scored > 0 and self.scored == self.activities


def load_total(scores: Iterable[float | None]) -> LoadTotal:
    entries = list(scores)
    points = [score for score in entries if score is not None]
    return LoadTotal(sum(points) if points else None, len(points), len(entries))


@dataclass(frozen=True)
class ActivityLoadComparison:
    level: str | None
    typical: float | None
    count: int


def load_change_percent(points: float, reference: float) -> float | None:
    return round(100 * (points - reference) / reference, 1) if reference else None


def load_level(points: float, reference: float) -> str | None:
    change = load_change_percent(points, reference)
    if change is None:
        return "Typical" if points == 0 else None
    if change < -25:
        return "Low"
    if change < 25:
        return "Typical"
    return "High" if change < 60 else "Very high"


@dataclass(frozen=True)
class RecoveryComparison:
    value: float
    typical: float
    samples: int


def compare_recovery(current: float | None, prior: list[float]) -> RecoveryComparison | None:
    if current is None or len(prior) < MIN_RECOVERY_BASELINE:
        return None
    return RecoveryComparison(current, median(prior), len(prior))


def load_advice(level: str | None, flags: int, checked: int) -> str:
    if (level in {"High", "Very high"} and flags >= 2) or (level == "Very high" and flags):
        return "prioritize"
    if level in {"High", "Very high"} or flags:
        return "monitor"
    if level is None or checked < 2:
        return "unknown"
    return "steady" if level == "Typical" else "light"


def compare_activity_load(
    points: float, started: float, history: Iterable[ActivityScore]
) -> ActivityLoadComparison:
    start = started - ACTIVITY_LOAD_DAYS * 86400
    baseline = [score for when, score in history if start <= when < started]
    count = len(baseline)
    if count < MIN_ACTIVITY_SCORES:
        return ActivityLoadComparison(None, None, count)
    typical = median(baseline)
    return ActivityLoadComparison(load_level(points, typical), typical, count)


@dataclass(frozen=True)
class LoadWindow:
    start: datetime
    end: datetime
    matches_elapsed: bool = True


def load_windows(
    period: str, start: date, end: date, now: datetime, first_saved: date | None = None
) -> tuple[LoadWindow, list[LoadWindow]]:
    zone = now.tzinfo
    end_time = datetime.combine(end, time.min, zone)
    running_period = start <= now.date() < end
    selected = LoadWindow(
        datetime.combine(start, time.min, zone), now if running_period else end_time
    )
    previous: list[LoadWindow] = []
    boundary = start
    elapsed_days = (now.date() - start).days
    while first_saved is not None and boundary > first_saved and len(previous) < 52:
        last_day = boundary - timedelta(days=1)
        if period == "month":
            first = last_day.replace(day=1)
        elif period == "week":
            first = last_day - timedelta(days=last_day.weekday())
        elif period == "year":
            first = last_day.replace(month=1, day=1)
        elif period != "day":
            first = date.fromordinal(max(1, boundary.toordinal() - (end - start).days))
        else:
            first = last_day
        stop = datetime.combine(boundary, time.min, zone)
        matched = True
        if running_period:
            matched = elapsed_days < (boundary - first).days
            if matched:
                stop = datetime.combine(first + timedelta(days=elapsed_days), now.timetz())
        previous.append(LoadWindow(datetime.combine(first, time.min, zone), stop, matched))
        boundary = first
    return selected, previous
