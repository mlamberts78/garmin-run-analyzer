from __future__ import annotations

import re
from datetime import date
from hashlib import sha256
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .config import AppError
from .util import compact

Day = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
GarminId = Annotated[int, Field(gt=0, lt=2**63)]
PreviewId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Classification = Literal[
    "recovery", "easy", "long", "tempo", "threshold", "interval", "race", "other"
]


def local_day(value: str) -> date:
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise AppError("invalid_workout_date") from None
    if value != day.isoformat() or not 2000 <= day.year <= 2099:
        raise AppError("invalid_workout_date")
    return day


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class Duration(Model):
    type: Literal["time", "distance", "lap_button"]
    value: Annotated[int, Field(strict=True, gt=0, le=100_000)] | None = None

    @model_validator(mode="after")
    def check_duration(self):
        if (self.value is None) != (self.type == "lap_button"):
            raise ValueError("A time or distance value is required unless using the lap button")
        return self


class Target(Model):
    type: Literal["pace", "heart_rate", "power", "cadence"]
    low: Annotated[int, Field(strict=True)] | str
    high: Annotated[int, Field(strict=True)] | str

    @model_validator(mode="after")
    def check_range(self):
        minimum, maximum = {
            "pace": (60, 1800),
            "heart_rate": (25, 255),
            "power": (1, 2000),
            "cadence": (10, 300),
        }[self.type]
        normalized = []
        for value in (self.low, self.high):
            if (
                self.type == "pace"
                and isinstance(value, str)
                and re.fullmatch(r"[0-9]{1,2}:[0-5][0-9]", value)
            ):
                minutes, seconds = value.split(":")
                value = int(minutes) * 60 + int(seconds)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError("Use the documented units and a valid target range")
            normalized.append(value)
        self.low, self.high = normalized
        if self.low > self.high:
            raise ValueError("The first target bound must be less than or equal to the second")
        return self


class Step(Model):
    kind: Literal["warmup", "run", "recovery", "rest", "cooldown"]
    duration: Duration
    target: Target | None = None


class Repeat(Model):
    kind: Literal["repeat"]
    repetitions: Annotated[int, Field(strict=True, ge=2, le=40)]
    steps: Annotated[list[Step], Field(min_length=1, max_length=12)]
    skip_last_recovery: bool = True

    def skips(self) -> bool:
        return self.skip_last_recovery and self.steps[-1].kind in {"recovery", "rest"}


WorkoutStep = Annotated[Step | Repeat, Field(discriminator="kind")]


class RunningWorkout(Model):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    description: Annotated[str, Field(max_length=700)] = ""
    sport_type: Literal["running"] = "running"
    classification: Classification = "other"
    purpose: Annotated[str, Field(max_length=200)] = ""
    notes: Annotated[str, Field(max_length=500)] = ""
    scheduled_date: Day | None = None
    steps: Annotated[list[WorkoutStep], Field(min_length=1, max_length=40)]

    @field_validator("name", "description", "purpose", "notes")
    @classmethod
    def safe_text(cls, value: str) -> str:
        if any(not char.isprintable() and char != "\n" for char in value) or "[GRA:" in value:
            raise ValueError("The text contains unsupported characters or a reserved marker")
        return value

    @model_validator(mode="after")
    def check_workout(self):
        total = sum(len(item.steps) + 1 if isinstance(item, Repeat) else 1 for item in self.steps)
        if total > 48 or len(expanded(self)) > 240:
            raise ValueError("Too many workout steps")
        if self.scheduled_date is not None:
            local_day(self.scheduled_date)
        return self

    def definition(self) -> dict[str, Any]:
        return self.model_dump(exclude={"scheduled_date"}, mode="json")


DayPreference = Annotated[str, Field(min_length=1, max_length=300)] | None


class WeeklyTrainingRoutine(Model):
    monday: DayPreference = None
    tuesday: DayPreference = None
    wednesday: DayPreference = None
    thursday: DayPreference = None
    friday: DayPreference = None
    saturday: DayPreference = None
    sunday: DayPreference = None
    notes: Annotated[str, Field(min_length=1, max_length=500)] | None = None

    @field_validator("*")
    @classmethod
    def safe_preference(cls, value: str | None) -> str | None:
        if value is not None and any(not char.isprintable() for char in value):
            raise ValueError("Use plain text")
        return value


class LocalTrainingSession(Model):
    date: Day
    activity: Annotated[str, Field(min_length=1, max_length=80)]
    notes: Annotated[str, Field(max_length=250)] = ""


class TrainingPlan(Model):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    start_date: Day
    end_date: Day
    race_objective: Annotated[str, Field(max_length=200)] = ""
    phase: Literal["base", "build", "race", "taper", "recovery"] | None = None
    rest_days: Annotated[list[Day], Field(max_length=90)] = Field(default_factory=list)
    other_sessions: Annotated[list[LocalTrainingSession], Field(max_length=90)] = Field(
        default_factory=list
    )
    workouts: Annotated[list[RunningWorkout], Field(min_length=1, max_length=30)]

    @model_validator(mode="after")
    def check_plan(self):
        start, end = local_day(self.start_date), local_day(self.end_date)
        if not 0 <= (end - start).days < 90:
            raise ValueError("A plan spans between one and ninety days")
        dated = [item.scheduled_date for item in self.workouts]
        if any(day is None for day in dated):
            raise ValueError("Every workout in a plan needs a date")
        all_days = (
            [day for day in dated if day is not None]
            + self.rest_days
            + [session.date for session in self.other_sessions]
        )
        if len(set(all_days)) != len(all_days) or any(
            not start <= local_day(day) <= end for day in all_days
        ):
            raise ValueError("Each plan date must be unique and fall within the plan")
        return self


def parse_model[T: Model](model: type[T], raw: object) -> T:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        locations = [
            ".".join(
                str(part)
                if isinstance(part, int)
                or part
                in {
                    "name",
                    "description",
                    "sport_type",
                    "classification",
                    "purpose",
                    "notes",
                    "scheduled_date",
                    "steps",
                    "kind",
                    "duration",
                    "value",
                    "type",
                    "target",
                    "low",
                    "high",
                    "repetitions",
                    "skip_last_recovery",
                    "start_date",
                    "end_date",
                    "race_objective",
                    "phase",
                    "rest_days",
                    "workouts",
                    "run",
                    "repeat",
                    "rest",
                    "warmup",
                    "recovery",
                    "cooldown",
                }
                else "field"
                for part in item["loc"]
            )
            for item in exc.errors(include_input=False)
        ]
        raise AppError("invalid_workout_definition:" + ",".join(locations[:5])) from None


def expanded(workout: RunningWorkout) -> list[Step]:
    result = []
    for step in workout.steps:
        if isinstance(step, Repeat):
            result.extend(step.steps * step.repetitions)
            if step.skips():
                result.pop()
        else:
            result.append(step)
    return result


def workout_summary(workout: RunningWorkout) -> dict[str, Any]:
    steps = expanded(workout)
    time_s = sum((step.duration.value or 0) for step in steps if step.duration.type == "time")
    distance_m = sum(
        (step.duration.value or 0) for step in steps if step.duration.type == "distance"
    )
    estimated_time: list[float] | None = [float(time_s), float(time_s)]
    estimated_distance: list[float] | None = [float(distance_m), float(distance_m)]
    time_only = all(step.duration.type == "time" for step in steps)
    distance_only = all(step.duration.type == "distance" for step in steps)
    for step in steps:
        duration, target = step.duration, step.target
        if duration.type == "lap_button":
            estimated_time = estimated_distance = None
            continue
        if target is None or target.type != "pace":
            if duration.type == "time":
                estimated_distance = None
            else:
                estimated_time = None
            continue
        assert duration.value is not None
        fast, slow = int(target.low), int(target.high)
        if duration.type == "time" and estimated_distance is not None:
            estimated_distance[0] += 1000 * duration.value / slow
            estimated_distance[1] += 1000 * duration.value / fast
        if duration.type == "distance" and estimated_time is not None:
            estimated_time[0] += duration.value * fast / 1000
            estimated_time[1] += duration.value * slow / 1000
    return {
        "known_duration_s": time_s,
        "known_distance_m": distance_m,
        "exact_duration_s": time_s if time_only else None,
        "exact_distance_m": distance_m if distance_only else None,
        "estimated_duration_s": [round(value) for value in estimated_time]
        if estimated_time and not time_only
        else None,
        "estimated_distance_m": [round(value) for value in estimated_distance]
        if estimated_distance and not distance_only
        else None,
        "executable_steps": len(steps),
        "warnings": ["manual_step_duration_unknown"]
        if any(step.duration.type == "lap_button" for step in steps)
        else [],
    }


def fingerprint(value: object) -> str:
    return sha256(compact(value).encode("utf-8")).hexdigest()


def garmin_payload(workout: RunningWorkout, marker: str) -> dict[str, Any]:
    from garminconnect.workout import (
        CadenceTarget,
        CustomHeartRateTarget,
        CustomPowerTarget,
        IntensityTarget,
        PaceTarget,
        WorkoutSegment,
        create_repeat_group,
        create_targeted_interval_step,
    )
    from garminconnect.workout import (
        RunningWorkout as GarminWorkout,
    )

    order = 0

    def executable(step: Step):
        nonlocal order
        order += 1
        target: IntensityTarget | None = None
        if span := step.target:
            low, high = int(span.low), int(span.high)
            if span.type == "pace":
                target = PaceTarget(lower_limit=1000 / high, upper_limit=1000 / low)
            else:
                factory = {
                    "heart_rate": CustomHeartRateTarget,
                    "power": CustomPowerTarget,
                    "cadence": CadenceTarget,
                }[span.type]
                target = factory(lower_limit=low, upper_limit=high)
        result = create_targeted_interval_step(step.duration.value or 0, order, target=target)
        identifier, key = {
            "warmup": (1, "warmup"),
            "cooldown": (2, "cooldown"),
            "run": (3, "interval"),
            "recovery": (4, "recovery"),
            "rest": (5, "rest"),
        }[step.kind]
        result.stepType = {"stepTypeId": identifier, "stepTypeKey": key, "displayOrder": identifier}
        identifier, key = {
            "lap_button": (1, "lap.button"),
            "time": (2, "time"),
            "distance": (3, "distance"),
        }[step.duration.type]
        result.endCondition = {
            "conditionTypeId": identifier,
            "conditionTypeKey": key,
            "displayOrder": identifier,
            "displayable": True,
        }
        result.endConditionValue = step.duration.value
        return result

    steps: list[Any] = []
    for step in workout.steps:
        if isinstance(step, Repeat):
            order += 1
            start = order
            steps.append(
                create_repeat_group(
                    step.repetitions,
                    [executable(child) for child in step.steps],
                    start,
                    skip_last_rest_step=step.skips(),
                )
            )
        else:
            steps.append(executable(step))
    summary = workout_summary(workout)
    estimate = summary["estimated_duration_s"]
    seconds = summary["exact_duration_s"] or (round(sum(estimate) / 2) if estimate else 0)
    return GarminWorkout(
        workoutName=workout.name,
        estimatedDurationInSecs=seconds,
        description=f"{workout.description}\n\n{marker}".strip(),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1},
                workoutSteps=steps,
            )
        ],
    ).to_dict()
