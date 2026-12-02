from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import median

RUN_LOAD_DAYS = 90
MIN_RUN_SCORES = 8
LOAD_HISTORY_PERIODS = {"day": 14, "week": 6, "month": 6}
type RunScore = tuple[float, float]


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
class RunLoadComparison:
    level: str | None
    typical: float | None
    count: int


def compare_run_load(
    points: float, started: float, history: Iterable[RunScore]
) -> RunLoadComparison:
    start = started - RUN_LOAD_DAYS * 86400
    baseline = [score for when, score in history if start <= when < started]
    count = len(baseline)
    if count < MIN_RUN_SCORES:
        return RunLoadComparison(None, None, count)
    rank = (
        sum(score < points for score in baseline) + 0.5 * sum(score == points for score in baseline)
    ) / count
    level = (
        "Low"
        if rank < 0.25
        else "Typical"
        if rank < 0.75
        else "High"
        if rank < 0.9
        else "Very high"
    )
    return RunLoadComparison(level, median(baseline), count)


@dataclass(frozen=True)
class LoadWindow:
    start: datetime
    end: datetime
    matches_elapsed: bool = True


def load_windows(
    period: str, start: date, end: date, now: datetime
) -> tuple[LoadWindow, list[LoadWindow]]:
    zone = now.tzinfo
    end_time = datetime.combine(end, time.min, zone)
    running_period = start <= now.date() < end
    selected = LoadWindow(
        datetime.combine(start, time.min, zone), now if running_period else end_time
    )
    previous = []
    boundary = start
    elapsed_days = (now.date() - start).days
    for _ in range(LOAD_HISTORY_PERIODS[period]):
        if boundary == date.min:
            break
        last_day = boundary - timedelta(days=1)
        if period == "month":
            first = last_day.replace(day=1)
        elif period == "week":
            first = last_day - timedelta(days=last_day.weekday())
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
