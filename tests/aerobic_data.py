"""Synthetic running recordings for aerobic efficiency tests.

Runs pass through the regular FIT analysis and payload builder, so stored time series, stop
handling and the decoupling eligibility match imported activities.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from garmin_run_analyzer.config import Config
from garmin_run_analyzer.fit import FitRun
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.payload import build, build_activity
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.training import friel_floors, time_in_zones

LTHR = 170
FLOORS = friel_floors(LTHR, {"resting_bpm": 45, "max_bpm": 195})


@dataclass
class Plan:
    """Phases of (seconds, speed in m/s, target heart rate)."""

    phases: list[tuple[int, float, float]]
    kind: str = "running"
    stops: list[tuple[int, int]] = field(default_factory=list)  # (timer second, stop seconds)
    heart_rate_gap: tuple[int, int] | None = None
    power: bool = True
    climb_per_km: float = 8.0
    interval_workout: bool = False
    seed: int = 0
    power_per_speed: float = 70.0
    stroke_rate: float | None = None
    cadence: float | None = None
    coasting: float = 0.0  # Share of samples without pedalling and with zero power.


def recording(plan: Plan, start: datetime) -> FitRun:
    rng = random.Random(plan.seed)
    begin = start.timestamp()
    records, events = [], [(begin, True)]
    elapsed = moving = 0.0
    distance = 0.0
    heart = plan.phases[0][2] - 25
    stops = sorted(plan.stops)
    targets = [(sum(p[0] for p in plan.phases[: i + 1]), p) for i, p in enumerate(plan.phases)]
    total = targets[-1][0]
    while moving < total:
        if stops and moving >= stops[0][0]:
            _, pause = stops.pop(0)
            events.append((begin + elapsed, False))
            elapsed += pause
            heart -= min(25, pause / 3)  # Heart rate falls while standing still.
            events.append((begin + elapsed, True))
        _, (_, speed, target) = next(item for item in targets if moving < item[0])
        heart += (target - heart) * 2 / 30
        value = speed * (1 + rng.uniform(-0.02, 0.02))
        sample = {
            "speed_mps": round(value, 3),
            "heart_rate_bpm": round(heart + rng.uniform(-1.5, 1.5)),
        }
        if plan.heart_rate_gap and plan.heart_rate_gap[0] <= moving < plan.heart_rate_gap[1]:
            del sample["heart_rate_bpm"]
        if plan.power:
            coasting = rng.random() < plan.coasting
            sample["power_w"] = (
                0 if coasting else round(value * plan.power_per_speed + rng.uniform(-4, 4))
            )
        if plan.stroke_rate:
            sample["stroke_rate_spm"] = round(plan.stroke_rate + rng.uniform(-1, 1))
        if plan.cadence:
            sample["cycling_cadence_rpm"] = (
                0 if plan.power and sample["power_w"] == 0 else plan.cadence
            )
        records.append((begin + elapsed, sample))
        distance += value * 2
        elapsed += 2
        moving += 2
    events.append((begin + elapsed, False))
    climb = distance / 1000 * plan.climb_per_km
    hearts = [values["heart_rate_bpm"] for _, values in records if "heart_rate_bpm" in values]
    powers = [values["power_w"] for _, values in records if "power_w" in values]
    summary = {
        "speed_mps": round(distance / moving, 3),
        "heart_rate_bpm": round(sum(hearts) / len(hearts)),
        **({"power_w": round(sum(powers) / len(powers))} if powers else {}),
        "elapsed_s": elapsed,
        "timer_s": moving,
        "distance_m": round(distance, 1),
        "elevation_gain_m": round(climb / 2, 1),
        "elevation_loss_m": round(climb / 2, 1),
    }
    return FitRun(begin, summary, [], records, events, plan.interval_workout)


def store_run(config: Config, identifier: int, start: datetime, plan: Plan) -> None:
    fit = recording(plan, start)
    run = Run(identifier, plan.kind, start, {})
    payload = build(run, {}, fit, config, warnings=[], history=[])
    friel = {
        "lthr_bpm": LTHR,
        "floors": FLOORS,
        "seconds": time_in_zones(fit, FLOORS),
        "confidence": "recorded",
        "source": "garmin_activity",
        "effective": start.date().isoformat(),
    }
    with open_store(config.data, write=True) as store, store.db:
        store.discover(run, start.timestamp())
        store.finish(run.id, start.timestamp(), payload)
        store.save_training_analysis(
            run.id,
            start.timestamp(),
            {
                "friel": friel,
                "interval_workout": plan.interval_workout,
                "workouts": [],
                "race": False,
            },
        )


def store_activity(
    config: Config, identifier: int, start: datetime, plan: Plan, *, ftp: float | None = None
) -> None:
    """Store a cycling or rowing activity through the regular activity payload builder."""
    fit = recording(plan, start)
    summary = {**fit.summary, **({"ftp_w": ftp} if ftp else {})}
    activity = Activity(identifier, plan.kind, start, summary)
    payload = build_activity(activity, {}, fit, config.bin_seconds, [])
    with open_store(config.data, write=True) as store, store.db:
        store.discover_activity(activity, start.timestamp())
        store.finish_activity(activity.id, payload, (None, None))
        store.save_training_analysis(
            activity.id,
            start.timestamp(),
            {"interval_workout": plan.interval_workout, "workouts": [], "race": False},
        )


def ride(minutes: int, watts: float, heart: float, **extra) -> Plan:
    speed = extra.pop("speed", 8.0)
    return Plan(
        [(minutes * 60, speed, heart)],
        kind=extra.pop("kind", "road_biking"),
        power_per_speed=watts / speed,
        cadence=88,
        coasting=extra.pop("coasting", 0.05),
        **extra,
    )


def row(minutes: int, speed: float, heart: float, **extra) -> Plan:
    return Plan(
        [(minutes * 60, speed, heart)],
        kind=extra.pop("kind", "indoor_rowing"),
        power_per_speed=extra.pop("power_per_speed", 45.0),
        stroke_rate=extra.pop("stroke_rate", 22),
        climb_per_km=0,
        **extra,
    )


def easy(minutes: int, speed: float, heart: float, **extra) -> Plan:
    return Plan([(minutes * 60, speed, heart)], **extra)


def intervals(seed: int) -> Plan:
    work = [(180, 4.4, 168), (120, 2.9, 140)] * 6
    return Plan([(900, 2.95, 140), *work, (600, 2.9, 138)], interval_workout=True, seed=seed)


def season(config: Config, first: date, days: int, *, improvement_bpm: float = 6.0) -> int:
    """Store a realistic block of training; easy heart rate falls by the given improvement."""
    rng = random.Random(42)
    identifier = 10_000
    for offset in range(days):
        day = first + timedelta(days=offset)
        weekday = day.weekday()
        if weekday in {0, 4}:
            continue
        progress = offset / max(1, days - 1)
        heart = 146 - improvement_bpm * progress
        start = datetime(day.year, day.month, day.day, 6, 30, tzinfo=UTC)
        seed = identifier
        stops = [(rng.randint(600, 2000), rng.randint(15, 60)) for _ in range(rng.randint(0, 3))]
        if weekday == 6:
            plan = Plan(
                [(5400 + rng.randint(0, 1800), 2.95, heart + 2)],
                stops=stops[:2],
                seed=seed,
            )
        elif weekday == 2:
            plan = intervals(seed)
        elif weekday == 5 and offset % 14 == 5:
            plan = Plan([(900, 2.95, 140), (1500, 3.75, 160), (600, 2.9, 140)], seed=seed)
        else:
            speed = 2.95 + rng.uniform(-0.15, 0.15)
            plan = Plan(
                [
                    (rng.choice((300, 600)), speed - 0.2, heart - 8),
                    (rng.randint(1800, 3300), speed, heart + (speed - 2.95) * 40),
                ],
                stops=stops,
                climb_per_km=rng.choice((6, 8, 12, 30)),
                heart_rate_gap=(1200, 2400) if rng.random() < 0.05 else None,
                power=rng.random() > 0.1,
                seed=seed,
            )
            if offset % 23 == 0:
                plan.kind = "treadmill_running"
                plan.stops = []
            elif offset % 31 == 0:
                plan.kind = "trail_running"
        store_run(config, identifier, start, plan)
        identifier += 1
    return identifier - 10_000
