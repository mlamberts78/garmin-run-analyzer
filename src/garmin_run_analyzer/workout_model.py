from __future__ import annotations

import re
from datetime import date
from hashlib import sha256
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .config import AppError
from .sports import SPORT_TYPES
from .util import compact

Day = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
GarminId = Annotated[int, Field(gt=0, lt=2**63)]
PreviewId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Classification = Literal[
    "recovery", "easy", "long", "tempo", "threshold", "interval", "race", "other"
]
Sport = Literal[
    "running", "cycling", "rowing", "walking", "hiking", "swimming", "strength_training"
]
WorkoutTarget = Literal[
    "pace", "heart_rate", "power", "cadence", "speed", "rowing_pace", "stroke_rate"
]
SPORT_TARGETS: dict[str, set[str]] = {
    "running": {"pace", "heart_rate", "power", "cadence"},
    "cycling": {"speed", "heart_rate", "power", "cadence"},
    "rowing": {"rowing_pace", "heart_rate", "power", "stroke_rate"},
    "walking": {"pace", "heart_rate"},
    "hiking": {"pace", "heart_rate"},
    "swimming": set(),
    "strength_training": set(),
}
SPORT_SUBTYPES = {
    "running": {"outdoor", "indoor", "treadmill", "virtual", "trail"},
    "cycling": {"indoor", "outdoor", "virtual"}
    | (SPORT_TYPES["cycling"] - {"cycling", "indoor_cycling", "virtual_ride"}),
    "rowing": {"indoor", "outdoor"},
    "walking": {"indoor", "outdoor"},
    "hiking": set(),
    "swimming": {"lap_swimming", "open_water_swimming"},
    "strength_training": set(),
}
GARMIN_WORKOUT_SPORTS = frozenset({"running", "cycling"})
GARMIN_DISTANCE_FIELD = "estimatedDistanceInMeters"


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
    type: WorkoutTarget
    low: Annotated[int, Field(strict=True)] | str
    high: Annotated[int, Field(strict=True)] | str

    @model_validator(mode="after")
    def check_range(self):
        minimum, maximum = {
            "pace": (60, 1800),
            "heart_rate": (25, 255),
            "power": (1, 2000),
            "cadence": (10, 300),
            "speed": (1, 150),
            "rowing_pace": (45, 600),
            "stroke_rate": (5, 80),
        }[self.type]
        normalized = []
        for value in (self.low, self.high):
            if (
                self.type in {"pace", "rowing_pace"}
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
    intensity: Literal["easy", "moderate", "high", "unclassified"] | None = None


class Repeat(Model):
    kind: Literal["repeat"]
    repetitions: Annotated[int, Field(strict=True, ge=2, le=40)]
    steps: Annotated[list[Step], Field(min_length=1, max_length=12)]
    skip_last_recovery: bool = True

    def skips(self) -> bool:
        return self.skip_last_recovery and self.steps[-1].kind in {"recovery", "rest"}


WorkoutStep = Annotated[Step | Repeat, Field(discriminator="kind")]


class StructuredWorkout(Model):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    description: Annotated[str, Field(max_length=700)] = ""
    sport_type: Sport = "running"
    activity_type: Annotated[
        str | None,
        Field(description="Use a subtype from get_supported_workout_sports for the chosen sport."),
    ] = None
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
        if self.sport_type == "cycling":
            if self.activity_type == "indoor_cycling":
                self.activity_type = "indoor"
            elif self.activity_type == "virtual_ride":
                self.activity_type = "virtual"
        if (
            self.activity_type is not None
            and self.activity_type not in SPORT_SUBTYPES[self.sport_type]
        ):
            raise ValueError("Unsupported activity type for this sport")
        if any(
            step.target is not None and step.target.type not in SPORT_TARGETS[self.sport_type]
            for step in expanded(self)
        ):
            raise ValueError("Unsupported target for this sport")
        return self

    def definition(self) -> dict[str, Any]:
        excluded = (
            {"scheduled_date", "activity_type"}
            if self.activity_type is None
            else {"scheduled_date"}
        )
        result = self.model_dump(exclude=excluded, mode="json")
        for item in result["steps"]:
            for step in item["steps"] if item["kind"] == "repeat" else [item]:
                if step["intensity"] is None:
                    del step["intensity"]
        return result


class RunningWorkout(StructuredWorkout):
    sport_type: Literal["running"] = "running"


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
    rest_days: Annotated[list[Day], Field(max_length=90)] = Field(default_factory=list)
    other_sessions: Annotated[list[LocalTrainingSession], Field(max_length=90)] = Field(
        default_factory=list
    )
    workouts: Annotated[list[RunningWorkout], Field(min_length=1, max_length=30)]

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_batch_metadata(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: item for key, item in value.items() if key not in {"race_objective", "phase"}
            }
        return value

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


SessionRole = Literal["required", "optional", "alternative"]


class PlannedWorkout(Model):
    workout: StructuredWorkout
    role: SessionRole = "required"
    alternative_group: Annotated[str, Field(min_length=1, max_length=50)] | None = None
    selected: bool | None = None

    @model_validator(mode="after")
    def valid_selection(self):
        if self.workout.scheduled_date is None:
            raise ValueError("Every workout in a plan needs a date")
        if (self.role == "alternative") != (self.alternative_group is not None):
            raise ValueError("Alternative workouts need an alternative group")
        if self.role == "required" and self.selected is False:
            raise ValueError("Required workouts must be selected")
        return self

    def is_selected(self) -> bool:
        return self.role == "required" if self.selected is None else self.selected


class MultisportPlan(Model):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    start_date: Day
    end_date: Day
    rest_days: Annotated[list[Day], Field(max_length=90)] = Field(default_factory=list)
    sessions: Annotated[list[PlannedWorkout], Field(min_length=1, max_length=30)]

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_batch_metadata(cls, value: Any) -> Any:
        if isinstance(value, dict) and "strategy_id" in value:
            return {key: item for key, item in value.items() if key != "strategy_id"}
        return value

    @model_validator(mode="after")
    def valid_calendar(self):
        start, end = local_day(self.start_date), local_day(self.end_date)
        if not 0 <= (end - start).days < 90:
            raise ValueError("A plan spans between one and ninety days")
        if any(not start <= local_day(day) <= end for day in self.rest_days):
            raise ValueError("Rest days must fall within the plan")
        selections: set[tuple[str, str]] = set()
        for session in self.sessions:
            day = session.workout.scheduled_date
            assert day is not None
            if not start <= local_day(day) <= end or day in self.rest_days:
                raise ValueError(
                    "Training days must fall within the plan and be separate from rest days"
                )
            if session.is_selected() and session.alternative_group:
                key = (day, session.alternative_group)
                if key in selections:
                    raise ValueError("Choose one workout for each group of alternatives")
                selections.add(key)
        return self


def sport_capabilities() -> dict[str, Any]:
    return {
        sport: {
            "target_types": sorted(targets),
            "activity_types": sorted(SPORT_SUBTYPES[sport]),
            "structured_garmin_publication": sport in GARMIN_WORKOUT_SPORTS,
            "garmin_calendar_scheduling": sport in GARMIN_WORKOUT_SPORTS,
            "local_planning": True,
            "garmin_preserves_activity_subtype": False,
            "device_sync_verification": "unavailable",
        }
        for sport, targets in SPORT_TARGETS.items()
    }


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


def expanded(workout: StructuredWorkout) -> list[Step]:
    result = []
    for step in workout.steps:
        if isinstance(step, Repeat):
            result.extend(step.steps * step.repetitions)
            if step.skips():
                result.pop()
        else:
            result.append(step)
    return result


def workout_summary(
    workout: StructuredWorkout, references: dict[str, Any] | None = None
) -> dict[str, Any]:
    steps = expanded(workout)
    time_s = sum((step.duration.value or 0) for step in steps if step.duration.type == "time")
    distance_m = sum(
        (step.duration.value or 0) for step in steps if step.duration.type == "distance"
    )
    estimated_time: list[float] | None = [float(time_s), float(time_s)]
    estimated_distance: list[float] | None = [float(distance_m), float(distance_m)]
    time_only = all(step.duration.type == "time" for step in steps)
    distance_only = all(step.duration.type == "distance" for step in steps)
    duration_coverage = distance_coverage = 0
    partial_times = 0.0
    partial_distances = 0.0
    intensity = {category: 0.0 for category in ("easy", "moderate", "high", "unclassified")}
    unresolved_intensity = 0
    for step in steps:
        duration, target = step.duration, step.target
        speeds = target_speeds(target)
        duration_value = float(duration.value or 0) if duration.type == "time" else None
        distance_value = float(duration.value or 0) if duration.type == "distance" else None
        if speeds and duration_value is not None:
            distance_value = sum(duration_value * speed for speed in speeds) / 2
        if speeds and duration.type == "distance" and distance_value is not None:
            duration_value = sum(distance_value / speed for speed in speeds) / 2
        if duration_value is None:
            unresolved_intensity += 1
        else:
            duration_coverage += 1
            partial_times += duration_value
            intensity[planned_step_intensity(step, workout.classification, references or {})] += (
                duration_value
            )
        if distance_value is not None:
            distance_coverage += 1
            partial_distances += distance_value
        if duration.type == "lap_button":
            estimated_time = estimated_distance = None
            continue
        if not speeds:
            if duration.type == "time":
                estimated_distance = None
            else:
                estimated_time = None
            continue
        assert duration.value is not None
        slow, fast = speeds
        if duration.type == "time" and estimated_distance is not None:
            estimated_distance[0] += duration.value * slow
            estimated_distance[1] += duration.value * fast
        if duration.type == "distance" and estimated_time is not None:
            estimated_time[0] += duration.value / fast
            estimated_time[1] += duration.value / slow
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
        "calculable_duration_s": round(partial_times) if duration_coverage else None,
        "calculable_distance_m": round(partial_distances) if distance_coverage else None,
        "duration_steps_covered": duration_coverage,
        "distance_steps_covered": distance_coverage,
        "estimate_source": "step_target_range" if speeds_used(steps) else None,
        "planned_intensity_s": {key: round(value) for key, value in intensity.items()},
        "intensity_duration_unresolved_steps": unresolved_intensity,
        "warnings": ["manual_step_duration_unknown"]
        if any(step.duration.type == "lap_button" for step in steps)
        else [],
    }


def target_speeds(target: Target | None) -> tuple[float, float] | None:
    if target is None:
        return None
    lower, upper = int(target.low), int(target.high)
    if target.type == "pace":
        return 1000 / upper, 1000 / lower
    if target.type == "rowing_pace":
        return 500 / upper, 500 / lower
    if target.type == "speed":
        return lower / 3.6, upper / 3.6
    return None


def speeds_used(steps: list[Step]) -> bool:
    return any(step.duration.value and target_speeds(step.target) for step in steps)


def planned_step_intensity(step: Step, classification: str, references: dict[str, Any]) -> str:
    if step.intensity is not None:
        return step.intensity
    if step.target is not None:
        threshold = {"heart_rate": "threshold_hr_bpm", "power": "threshold_power_w"}.get(
            step.target.type
        )
        if (
            threshold
            and (bound := references.get(threshold)) is not None
            and float(step.target.low) >= bound
        ):
            return "high"
        speeds = target_speeds(step.target)
        if (
            speeds
            and (easy_speed := references.get("easy_speed_mps")) is not None
            and speeds[1] <= easy_speed
        ):
            return "easy"
    if step.kind != "run":
        return "easy" if step.target is None else "unclassified"
    return {
        "recovery": "easy",
        "easy": "easy",
        "long": "easy",
        "tempo": "moderate",
        "threshold": "high",
        "interval": "high",
    }.get(classification, "unclassified")


def fingerprint(value: object) -> str:
    return sha256(compact(value).encode("utf-8")).hexdigest()


def workout_reuse_key(workout: StructuredWorkout) -> str:
    def executable(step: Step) -> dict[str, Any]:
        return step.model_dump(mode="json", exclude={"intensity"})

    program = [
        ["repeat", step.repetitions, step.skips(), [executable(child) for child in step.steps]]
        if isinstance(step, Repeat)
        else executable(step)
        for step in workout.steps
    ]
    name = " ".join(workout.name.split()).casefold()
    return fingerprint([name, workout.sport_type, workout.activity_type, program])


def garmin_payload(workout: StructuredWorkout, marker: str) -> dict[str, Any]:
    from garminconnect.workout import (
        CadenceTarget,
        CustomHeartRateTarget,
        CustomPowerTarget,
        IntensityTarget,
        PaceTarget,
        SpeedTarget,
        WorkoutSegment,
        create_repeat_group,
        create_targeted_interval_step,
    )
    from garminconnect.workout import (
        CyclingWorkout as GarminCyclingWorkout,
    )
    from garminconnect.workout import (
        RunningWorkout as GarminWorkout,
    )

    if workout.sport_type not in GARMIN_WORKOUT_SPORTS:
        raise AppError("workout_garmin_sport_unsupported")
    workout_factory = GarminWorkout if workout.sport_type == "running" else GarminCyclingWorkout
    sport_id = 1 if workout.sport_type == "running" else 2
    order = 0

    def executable(step: Step):
        nonlocal order
        order += 1
        target: IntensityTarget | None = None
        if span := step.target:
            low, high = int(span.low), int(span.high)
            if span.type == "pace":
                target = PaceTarget(lower_limit=1000 / high, upper_limit=1000 / low)
            elif span.type == "speed":
                target = SpeedTarget(lower_limit=low / 3.6, upper_limit=high / 3.6)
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
    distance_range = summary["estimated_distance_m"]
    metres = summary["exact_distance_m"] or (sum(distance_range) / 2 if distance_range else None)
    payload = workout_factory(
        workoutName=workout.name,
        estimatedDurationInSecs=seconds,
        description=f"{workout.description}\n\n{marker}".strip(),
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={
                    "sportTypeId": sport_id,
                    "sportTypeKey": workout.sport_type,
                    "displayOrder": sport_id,
                },
                workoutSteps=steps,
            )
        ],
    ).to_dict()
    if metres:
        payload[GARMIN_DISTANCE_FIELD] = metres
    return payload
