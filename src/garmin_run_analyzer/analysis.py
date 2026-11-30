from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from math import floor
from statistics import median, pstdev
from typing import Any

from .fit import FitRun
from .normalize import SAMPLE_METRICS, Metrics, pace, rounded


@dataclass
class Weighted:
    seconds: float = 0
    total: float = 0

    def add(self, value: float, seconds: float) -> None:
        self.seconds += seconds
        self.total += value * seconds

    def mean(self) -> float | None:
        return self.total / self.seconds if self.seconds else None


@dataclass
class Pair:
    load: Weighted = field(default_factory=Weighted)
    heart: Weighted = field(default_factory=Weighted)

    def efficiency(self) -> float:
        return self.load.total / self.heart.total if self.heart.total else 0


def analyze(fit: FitRun, bin_seconds: int, run_type: str | None) -> dict[str, Any]:
    elapsed = fit.summary["elapsed_s"]
    timer = fit.summary["timer_s"]
    finish = fit.start + elapsed
    middle = fit.start + elapsed / 2
    records = sorted({t: values for t, values in fit.records if fit.start <= t <= finish}.items())
    events = sorted(
        ((t, running) for t, running in fit.events if fit.start <= t <= finish),
        key=lambda event: event[0],
    )
    overall = {k: Weighted() for k in SAMPLE_METRICS}
    bins: dict[int, dict[str, Weighted]] = defaultdict(lambda: defaultdict(Weighted))
    stability: dict[int, Weighted] = defaultdict(Weighted)
    halves = [{key: Weighted() for key in ("speed_mps", "heart_rate_bpm")} for _ in range(2)]
    paired = [{key: Pair() for key in ("speed_mps", "power_w")} for _ in range(2)]
    for left, right, values, following in recorded_intervals(records, events):
        for key, value in values.items():
            if key not in following:
                continue
            offset = left - fit.start
            index = floor(offset / bin_seconds)
            boundary = fit.start + (index + 1) * bin_seconds
            bins[index][key].add(value, min(right, boundary) - left)
            if right > boundary:
                bins[index + 1][key].add(value, right - boundary)
            if run_type is None:
                continue
            overall[key].add(value, right - left)
            if key == "speed_mps":
                minute = floor(offset / 60)
                boundary = fit.start + (minute + 1) * 60
                stability[minute].add(value, min(right, boundary) - left)
                if right > boundary:
                    stability[minute + 1].add(value, right - boundary)
            for half, seconds in enumerate(
                (max(0, min(right, middle) - left), max(0, right - max(left, middle)))
            ):
                if key in halves[half]:
                    halves[half][key].add(value, seconds)
                heart = values.get("heart_rate_bpm")
                if (
                    key in paired[half]
                    and heart is not None
                    and "heart_rate_bpm" in following
                    and value > 0
                ):
                    paired[half][key].load.add(value, seconds)
                    paired[half][key].heart.add(heart, seconds)

    series = [
        {
            "offset_s": index * bin_seconds,
            "values": {
                key: rounded(mean)
                for key, stats in fields.items()
                if (mean := stats.mean()) is not None
            },
            "covered_s": {
                key: rounded(stats.seconds) for key, stats in fields.items() if stats.seconds
            },
        }
        for index, fields in sorted(bins.items())
    ]
    if run_type is None:
        return {"series": series}
    coverage = {}
    for key, stats in overall.items():
        coverage[key] = {
            "samples": sum(key in values for _, values in records),
            "covered_s": rounded(stats.seconds),
            "timer_fraction": rounded(min(1, stats.seconds / timer)) if timer else None,
        }
    trend: dict[str, Any] = {}
    for half, label in enumerate(("first_half", "second_half")):
        means = {
            key: stats.mean() if stats.seconds >= max(60, elapsed / 2 * 0.7) else None
            for key, stats in halves[half].items()
        }
        hr = means["heart_rate_bpm"]
        trend[label] = {
            "pace_s_per_km": pace(means["speed_mps"]),
            "heart_rate_bpm": rounded(hr) if hr is not None else None,
        }

    distance = fit.summary.get("distance_m", 0)
    gain, loss = fit.summary.get("elevation_gain_m"), fit.summary.get("elevation_loss_m")
    hill_ok = run_type == "treadmill_running" or (
        distance > 0 and gain is not None and loss is not None and (gain + loss) / distance <= 0.02
    )
    speed_bins = [m for w in stability.values() if w.seconds >= 45 and (m := w.mean()) is not None]
    typical_speed = median(speed_bins) if speed_bins else 0
    steady = (
        len(speed_bins) >= 10
        and typical_speed > 0
        and pstdev(speed_bins) / typical_speed <= 0.10
        and all(abs(s - typical_speed) / typical_speed <= 0.20 for s in speed_bins)
    )
    stop_count = sum(not running and t < finish - 2 for t, running in events)
    eligible = (
        elapsed >= 1200
        and 0 <= elapsed - timer <= 5
        and stop_count == 0
        and hill_ok
        and steady
        and not fit.interval_workout
        and run_type != "trail_running"
    )
    for key, name in (
        ("speed_mps", "speed_hr_decoupling_pct"),
        ("power_w", "power_hr_decoupling_pct"),
    ):
        first, second = (half[key] for half in paired)
        trend[name] = None
        if (
            eligible
            and min(first.load.seconds, second.load.seconds) >= elapsed / 2 * 0.8
            and first.efficiency() > 0
        ):
            trend[name] = rounded(100 * (1 - second.efficiency() / first.efficiency()))
    warnings = []
    if not records:
        warnings.append("no_fit_records")
    if records and not events:
        warnings.append("timer_events_missing")
    if records and any(
        stats.seconds < timer * 0.8 for stats in (overall["speed_mps"], overall["heart_rate_bpm"])
    ):
        warnings.append("limited_record_coverage")
    if not eligible or trend["speed_hr_decoupling_pct"] is None:
        warnings.append("decoupling_ineligible")
    return {"coverage": coverage, "series": series, "trend": trend, "warnings": warnings}


def recorded_intervals(
    records: list[tuple[float, Metrics]], events: list[tuple[float, bool]]
) -> Iterator[tuple[float, float, Metrics, Metrics]]:
    event_index = 0
    timer_on = not events
    for (left, values), (right, following) in pairwise(records):
        while event_index < len(events) and events[event_index][0] <= left:
            timer_on = events[event_index][1]
            event_index += 1
        if not timer_on or right - left > 10:
            continue
        if event_index < len(events):
            right = min(right, events[event_index][0])
        if right > left:
            yield left, right, values, following


def comparable_pace(metrics: Metrics, other: Metrics) -> float | None:
    distance, heart = metrics.get("distance_m"), metrics.get("heart_rate_bpm")
    if (
        distance
        and heart is not None
        and "distance_m" in other
        and "heart_rate_bpm" in other
        and abs(other["distance_m"] - distance) <= 0.2 * distance
        and abs(other["heart_rate_bpm"] - heart) <= 10
    ):
        return pace(other.get("speed_mps"))
    return None


def history_for(
    start: datetime, kind: str, metrics: Metrics, history: list[tuple[datetime, str, Metrics]]
) -> dict[str, Any]:
    windows = []
    for days in (7, 28, 42):
        rows = [
            values for when, _, values in history if start - timedelta(days=days) <= when < start
        ]
        volume = [values["distance_m"] for values in rows if "distance_m" in values]
        duration = [values["timer_s"] for values in rows if "timer_s" in values]
        windows.append(
            {
                "days": days,
                "run_count": len(rows),
                "distance_run_count": len(volume),
                "timer_run_count": len(duration),
                "distance_m": rounded(sum(volume)) if volume else None,
                "timer_s": rounded(sum(duration)) if duration else None,
            }
        )
    similar = []
    for when, activity_type, values in history:
        if (
            start - timedelta(days=42) <= when < start
            and activity_type == kind
            and (pace_value := comparable_pace(metrics, values)) is not None
        ):
            similar.append((pace_value, values["heart_rate_bpm"]))
    comparison = {
        "sample_count": len(similar),
        "median_pace_s_per_km": rounded(median(p for p, _ in similar)) if similar else None,
        "median_hr_bpm": rounded(median(h for _, h in similar)) if similar else None,
    }
    return {"windows": windows, "comparison": comparison}
