from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from .config import AppError, AthleteProfile, Config
from .store import Store, open_store
from .util import compact
from .workout_model import (
    SPORT_TARGETS,
    Classification,
    Day,
    Model,
    Sport,
    WorkoutTarget,
    local_day,
    parse_model,
)

Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WEEKDAYS: tuple[Weekday, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
PREFERENCES_KEY = "workouts_planning_preferences"
DEFAULT_TRAINING_AMBITION = 3
ShortNote = Annotated[str, Field(max_length=400)]
SessionCount = Annotated[int, Field(ge=0, le=21, strict=True)]
SessionMinutes = Annotated[int, Field(ge=1, le=1440, strict=True)]


class DayRoutine(Model):
    availability: Literal["available", "unavailable"] = "available"
    strength: Literal["flexible", "preferred", "required", "rest"] = "flexible"
    sport: Sport | None = None
    alternatives: Annotated[list[Sport], Field(max_length=2)] = Field(default_factory=list)
    optional_sports: Annotated[list[Sport], Field(max_length=3)] = Field(default_factory=list)
    classification: Classification | None = None
    max_sessions: Annotated[int, Field(ge=0, le=5, strict=True)] | None = None
    duration_minutes: SessionMinutes | None = None
    intensity: Literal["easy", "moderate", "high"] | None = None
    notes: ShortNote = ""

    @model_validator(mode="after")
    def compatible_options(self):
        if self.sport in self.alternatives or len(set(self.alternatives)) != len(self.alternatives):
            raise ValueError("Training alternatives must be distinct from the main sport")
        return self


class SportReferences(Model):
    preferred_target: WorkoutTarget | None = None
    easy_speed_mps: Annotated[float, Field(gt=0, le=50)] | None = None
    threshold_hr_bpm: Annotated[int, Field(ge=60, le=255)] | None = None
    threshold_power_w: Annotated[int, Field(gt=0, le=2000)] | None = None


class PlanningPreferences(Model):
    training_ambition: (
        Annotated[
            int,
            Field(
                ge=1,
                le=5,
                strict=True,
                description=(
                    "Coaching preference: 1 Relaxed, 2 Conservative, 3 Balanced (default), "
                    "4 Ambitious, 5 Performance-oriented. Null restores the default."
                ),
            ),
        ]
        | None
    ) = DEFAULT_TRAINING_AMBITION
    primary_sport: Sport | None = None
    secondary_sports: Annotated[list[Sport], Field(max_length=2)] | None = None
    running_distance_km: (
        tuple[Annotated[float, Field(ge=0, le=500)], Annotated[float, Field(ge=0, le=500)]] | None
    ) = None
    running_sessions: SessionCount | None = None
    total_sessions: SessionCount | None = None
    max_sessions_per_day: Annotated[int, Field(ge=1, le=5, strict=True)] | None = None
    long_run_day: Weekday | None = None
    quality_days: Annotated[list[Weekday], Field(max_length=7)] | None = None
    preferred_days: Annotated[list[Weekday], Field(max_length=7)] | None = None
    mandatory_rest_days: Annotated[list[Weekday], Field(max_length=7)] | None = None
    easy_time_percent: (
        tuple[Annotated[int, Field(ge=0, le=100)], Annotated[int, Field(ge=0, le=100)]] | None
    ) = None
    sport_references: dict[Sport, SportReferences | None] | None = None
    cross_training: ShortNote | None = None
    availability_notes: ShortNote | None = None
    weekly_days: dict[Weekday, DayRoutine | None] | None = None
    notes: ShortNote | None = None

    @field_validator("running_distance_km", "easy_time_percent")
    @classmethod
    def ordered_range(cls, value):
        if value is not None and value[0] > value[1]:
            raise ValueError("The lower bound must not exceed the upper bound")
        return value

    @model_validator(mode="after")
    def supported_target(self):
        for sport, reference in (self.sport_references or {}).items():
            if (
                reference
                and reference.preferred_target
                and reference.preferred_target not in SPORT_TARGETS[sport]
            ):
                raise ValueError("The preferred target is unavailable for this sport")
        return self


class AvailabilityException(Model):
    start_date: Day
    end_date: Day
    availability: Literal["available", "unavailable", "rest", "modified"]
    preference: DayRoutine | None = None
    reason: ShortNote = ""
    expires_on: Day | None = None

    @model_validator(mode="after")
    def valid_dates(self):
        start, end = local_day(self.start_date), local_day(self.end_date)
        if not 0 <= (end - start).days < 366:
            raise ValueError("An availability exception can span up to 366 days")
        if self.expires_on and local_day(self.expires_on) < start:
            raise ValueError("The expiration date cannot precede the start date")
        return self


def configured_defaults(config: Config) -> dict[str, Any]:
    profile = config.athlete
    return {
        "training_ambition": DEFAULT_TRAINING_AMBITION,
        "primary_sport": "running",
        "running_sessions": profile.weekly_runs,
        "running_distance_km": [profile.weekly_km] * 2 if profile.weekly_km else None,
        "easy_time_percent": [profile.easy_min, profile.easy_max],
        "units": "metric",
        "timezone": config.workouts.timezone or config.timezone,
    }


def training_profile(config: Config, store: Store | None = None) -> AthleteProfile:
    """Apply saved training preferences to the configured athlete defaults.

    Saved preferences are authoritative; environment settings only fill missing values.
    An explicit zero stays a valid preference.
    """
    if store is None:
        if not (config.data / "analyzer.sqlite3").is_file():
            return config.athlete
        with open_store(config.data) as opened:
            return training_profile(config, opened)
    try:
        saved = json.loads(store.meta(PREFERENCES_KEY) or "{}")
    except ValueError:
        saved = {}
    if not isinstance(saved, dict):
        return config.athlete
    changes: dict[str, Any] = {}
    sessions = saved.get("running_sessions")
    if isinstance(sessions, int) and not isinstance(sessions, bool):
        changes["weekly_runs"] = sessions
    distance = saved.get("running_distance_km")
    if isinstance(distance, list) and len(distance) == 2:
        changes["weekly_km_range"] = (float(distance[0]), float(distance[1]))
    easy = saved.get("easy_time_percent")
    if isinstance(easy, list) and len(easy) == 2:
        changes.update(easy_min=int(easy[0]), easy_max=int(easy[1]))
    return replace(config.athlete, **changes) if changes else config.athlete


def update_preferences(config: Config, patch: PlanningPreferences) -> None:
    changes = patch.model_dump(mode="json", exclude_unset=True)
    if not changes:
        raise AppError("training_preferences_empty_update")
    with open_store(config.data, write=True) as store, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        merged = store.db.execute(
            "SELECT json_patch(?, ?)", (store.meta(PREFERENCES_KEY) or "{}", compact(changes))
        ).fetchone()[0]
        parse_model(PlanningPreferences, json.loads(merged))
        store.set_meta(PREFERENCES_KEY, merged)


def get_preferences(
    config: Config, store: Store | None, start: date, end: date, today: date
) -> dict[str, Any]:
    if not 0 <= (end - start).days < 90:
        raise AppError("invalid_training_preference_range")
    saved = json.loads(store.meta(PREFERENCES_KEY) or "{}") if store else {}
    legacy = json.loads(store.meta("workouts_weekly_routine") or "{}") if store else {}
    merged = configured_defaults(config) | saved
    exceptions = []
    if store:
        for row in store.db.execute(
            "SELECT id,definition FROM training_exceptions WHERE start_day<=? AND end_day>=? ORDER BY start_day,id",
            (end.isoformat(), start.isoformat()),
        ):
            value = json.loads(row["definition"])
            if not value.get("expires_on") or value["expires_on"] >= start.isoformat():
                exceptions.append({"id": row["id"], **value})
    conflicts = []
    for day in WEEKDAYS:
        rule = merged.get("weekly_days", {}).get(day, {})
        rest = day in merged.get("mandatory_rest_days", ()) or rule.get("strength") == "rest"
        if rule.get("strength") == "required" and day in merged.get("mandatory_rest_days", ()):
            conflicts.append({"weekday": day, "code": "training_required_on_rest_day"})
        if rule.get("strength") == "required" and (
            rule.get("availability") == "unavailable" or rule.get("max_sessions") == 0
        ):
            conflicts.append({"weekday": day, "code": "training_required_when_unavailable"})
        if day == merged.get("long_run_day") and (
            rest or rule.get("availability") == "unavailable"
        ):
            conflicts.append({"weekday": day, "code": "long_run_on_unavailable_day"})
    if (
        merged.get("total_sessions") is not None
        and merged["running_sessions"] > merged["total_sessions"]
    ):
        conflicts.append({"code": "running_frequency_exceeds_total_frequency"})
    return {
        "preferences": merged,
        "configured": saved,
        "legacy_routine": legacy,
        "exceptions": exceptions,
        "conflicts": conflicts,
        "today": today.isoformat(),
    }


def rule_for_day(preferences: dict[str, Any], day: date) -> dict[str, Any]:
    day_key, iso = WEEKDAYS[day.weekday()], day.isoformat()
    profile = preferences["preferences"]
    rule = dict(profile.get("weekly_days", {}).get(day_key, {}))
    applicable = [
        item
        for item in preferences["exceptions"]
        if item["start_date"] <= iso <= item["end_date"]
        and (not item.get("expires_on") or iso <= item["expires_on"])
    ]
    if len(applicable) > 1:
        return {
            "blocked": True,
            "source": "conflicting_date_exceptions",
            "reason": "conflicting_exceptions",
            "exceptions": applicable,
        }
    if applicable:
        item = applicable[0]
        rule.update(item.get("preference") or {})
        reason = (
            item["availability"]
            if item["availability"] in {"unavailable", "rest"}
            else "session_limit"
            if rule.get("max_sessions") == 0
            else None
        )
        return {
            **rule,
            "blocked": reason is not None,
            "reason": reason,
            "source": "date_exception",
            "exception": item,
        }
    reason = None
    if day_key in profile.get("mandatory_rest_days", ()) or rule.get("strength") == "rest":
        reason = "rest"
    elif rule.get("availability") == "unavailable":
        reason = "unavailable"
    elif rule.get("max_sessions") == 0:
        reason = "session_limit"
    return {**rule, "blocked": reason is not None, "reason": reason, "source": "weekly_routine"}


def save_exception(store: Store, identifier: str, exception: AvailabilityException) -> None:
    store.db.execute(
        """INSERT INTO training_exceptions VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET
           start_day=excluded.start_day,end_day=excluded.end_day,definition=excluded.definition""",
        (identifier, exception.start_date, exception.end_date, exception.model_dump_json()),
    )
