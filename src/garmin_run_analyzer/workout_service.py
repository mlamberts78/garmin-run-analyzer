from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from secrets import token_hex
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppError, Config
from .planner_preferences import (
    AvailabilityException,
    PlanningPreferences,
    get_preferences,
    rule_for_day,
    save_exception,
    training_profile,
    update_preferences,
)
from .planner_reconciliation import reconciliation_status
from .sports import SPORT_BY_TYPE
from .store import open_store
from .util import compact, process_lock, utcnow
from .workout_completion import compare_period, interval_execution, save_association
from .workout_model import (
    GARMIN_DISTANCE_FIELD,
    GARMIN_WORKOUT_SPORTS,
    MultisportPlan,
    StructuredWorkout,
    TrainingPlan,
    WeeklyTrainingRoutine,
    fingerprint,
    garmin_payload,
    local_day,
    parse_model,
    workout_reuse_key,
    workout_summary,
)
from .workout_session import WorkoutSession, library_version, sdk_client, translate_error

APPROVAL_SECONDS = 1800
PLAN_STEP_BATCH = 3
AMBIGUOUS = "publication_uncertain"
WRITE_OPERATIONS = {
    "create",
    "create_schedule",
    "schedule",
    "reschedule",
    "unschedule",
    "update",
    "delete",
    "plan",
    "replace",
}
MCP_DIRECT_OPERATIONS = {
    "create",
    "create_schedule",
    "plan",
    "schedule",
    "reschedule",
    "update",
    "replace",
}
MARKER = re.compile(r"\s*\[GRA:[0-9a-f]{24}\]\s*$")


def positive_id(value: object) -> int | None:
    if type(value) is int and 0 < value < 2**63:
        return value
    return None


def distance_readback(item: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    if GARMIN_DISTANCE_FIELD not in payload:
        return {}
    value = item.get(GARMIN_DISTANCE_FIELD)
    return {
        "estimated_distance_m": payload[GARMIN_DISTANCE_FIELD],
        "garmin_estimated_distance_m": value
        if isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 < value < float("inf")
        else None,
    }


def safe_string(value: object, size: int = 160) -> str:
    return (
        "".join(char for char in value[:size] if char.isprintable() or char == "\n")
        if isinstance(value, str)
        else ""
    )


def remote_workout(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or (ident := positive_id(raw.get("workoutId"))) is None:
        raise AppError("workout_invalid_garmin_response")
    sport = raw.get("sportType")
    return {
        "workout_id": ident,
        "name": safe_string(raw.get("workoutName"), 80),
        "description": MARKER.sub("", safe_string(raw.get("description"), 800)),
        "sport": safe_string(sport.get("sportTypeKey"), 32) if isinstance(sport, dict) else "",
    }


def calendar_entry(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise AppError("workout_invalid_calendar_response")
    workout = raw.get("workout")
    workout = workout if isinstance(workout, dict) else {}
    day = raw.get("calendarDate") or raw.get("date")
    if not isinstance(day, str):
        raise AppError("workout_invalid_calendar_response")
    activity_type = raw.get("activityType") or workout.get("activityType")
    if isinstance(activity_type, dict):
        activity_type = activity_type.get("typeKey")
    kind = safe_string(activity_type, 60)
    sport_type = raw.get("sportType") or workout.get("sportType")
    if isinstance(sport_type, dict):
        sport_type = sport_type.get("sportTypeKey")
    sport = SPORT_BY_TYPE.get(kind) or SPORT_BY_TYPE.get(safe_string(sport_type, 60))
    return {
        "date": local_day(day[:10]).isoformat(),
        "workout_id": positive_id(raw.get("workoutId") or workout.get("workoutId")),
        "occurrence_id": positive_id(
            raw.get("workoutScheduleId")
            or raw.get("scheduleId")
            or raw.get("scheduledWorkoutId")
            or raw.get("id")
        ),
        "name": safe_string(
            workout.get("workoutName") or raw.get("workoutName") or raw.get("title"), 80
        ),
        **({"sport": sport} if sport else {}),
        **({"activity_type": kind} if kind in SPORT_BY_TYPE else {}),
    }


def workout_structure(raw: dict[str, Any]) -> list[dict[str, Any]]:
    def numeric(value: object) -> float | None:
        return (
            round(float(value), 5)
            if isinstance(value, int | float) and not isinstance(value, bool)
            else None
        )

    def value(step: dict[str, Any], field: str, key: str) -> int | None:
        field_value = step.get(field)
        return positive_id(field_value.get(key)) if isinstance(field_value, dict) else None

    def parts(steps: object) -> list[dict[str, Any]]:
        if not isinstance(steps, list) or len(steps) > 48:
            raise AppError("workout_invalid_garmin_response")
        result = []
        for step in steps:
            if not isinstance(step, dict):
                raise AppError("workout_invalid_garmin_response")

            kind = value(step, "stepType", "stepTypeId")
            item: dict[str, Any] = {
                "step_type": kind,
                "end_type": value(step, "endCondition", "conditionTypeId"),
                "duration": numeric(step.get("endConditionValue")),
                "target_type": value(step, "targetType", "workoutTargetTypeId"),
                "target_low": numeric(step.get("targetValueOne")),
                "target_high": numeric(step.get("targetValueTwo")),
            }
            if kind == 6:
                children = step.get("workoutSteps")
                if not isinstance(children, list) or any(
                    not isinstance(child, dict)
                    or child.get("type") == "RepeatGroupDTO"
                    or "workoutSteps" in child
                    for child in children
                ):
                    raise AppError("workout_unsupported_remote_structure")
                item.update(
                    repetitions=positive_id(step.get("numberOfIterations")),
                    skip_last_recovery=step.get("skipLastRestStep") is True,
                    steps=parts(children),
                )
            result.append(item)
        return result

    segments = raw.get("workoutSegments")
    if not isinstance(segments, list) or not 1 <= len(segments) <= 8:
        raise AppError("workout_invalid_garmin_response")
    return [
        {"steps": parts(segment["workoutSteps"])}
        for segment in segments
        if isinstance(segment, dict) and "workoutSteps" in segment
    ]


class WorkoutManager:
    def __init__(self, config: Config, clock: Callable[[], datetime] = utcnow, factory=sdk_client):
        self.cfg = config
        self.clock = clock
        self.zone = ZoneInfo(config.workouts.timezone or config.timezone)
        self.session = WorkoutSession(config, factory)

    def today(self) -> date:
        return self.clock().astimezone(self.zone).date()

    def weekly_routine(self) -> dict[str, Any]:
        self.enabled()
        return {
            "routine": json.loads(self.meta("weekly_routine") or "{}"),
            "today": self.today().isoformat(),
            "timezone": self.zone.key,
            "weekly_running_sessions": training_profile(self.cfg).weekly_runs,
        }

    def save_weekly_routine(self, routine: WeeklyTrainingRoutine) -> dict[str, Any]:
        self.enabled()
        changes = routine.model_dump(exclude_unset=True)
        if not changes:
            raise AppError("workout_routine_empty_update")
        raw = compact(changes)
        self.write(
            """INSERT INTO meta(key,value) VALUES ('workouts_weekly_routine',json_patch('{}',?))
               ON CONFLICT(key) DO UPDATE SET value=json_patch(meta.value,?)""",
            raw,
            raw,
        )
        return self.weekly_routine()

    def preferences(self, start: str | None = None, end: str | None = None) -> dict[str, Any]:
        self.enabled()
        today = self.today()
        first = local_day(start) if start else today
        last = local_day(end) if end else first + timedelta(days=27)
        if not (self.cfg.data / "analyzer.sqlite3").is_file():
            return get_preferences(self.cfg, None, first, last, today)
        with open_store(self.cfg.data) as store:
            return get_preferences(self.cfg, store, first, last, today)

    def save_preferences(self, patch: PlanningPreferences) -> dict[str, Any]:
        self.enabled()
        update_preferences(self.cfg, patch)
        return self.preferences()

    def save_availability(
        self, exception: AvailabilityException, identifier: str | None = None
    ) -> dict[str, Any]:
        self.enabled()
        identifier = identifier or token_hex(16)
        with open_store(self.cfg.data, write=True) as store, store.db:
            save_exception(store, identifier, exception)
        return {"id": identifier, **exception.model_dump(mode="json")}

    def require_available(self, day: str, *, scheduled_sessions: int = 0) -> None:
        preferences = self.preferences(day, day)
        rule = rule_for_day(preferences, local_day(day))
        if rule["blocked"]:
            raise AppError("training_day_unavailable")
        limit = rule.get("max_sessions") or preferences["preferences"].get("max_sessions_per_day")
        if limit is not None and scheduled_sessions >= limit:
            raise AppError("training_session_limit_reached")

    def now(self) -> float:
        return self.clock().timestamp()

    def enabled(self) -> None:
        if not self.cfg.workouts.enabled:
            raise AppError("workout_management_disabled")
        if self.cfg.workouts.error:
            raise AppError(self.cfg.workouts.error)

    def rows(self, query: str, *args: object) -> list[sqlite3.Row]:
        if not (self.cfg.data / "analyzer.sqlite3").is_file():
            return []
        with open_store(self.cfg.data) as store:
            return store.db.execute(query, args).fetchall()

    def write(self, query: str, *args: object) -> None:
        with open_store(self.cfg.data, write=True) as store, store.db:
            store.db.execute(query, args)

    def meta(self, key: str, value: str | None = None) -> str | None:
        key = f"workouts_{key}"
        if value is not None:
            with open_store(self.cfg.data, write=True) as store, store.db:
                store.set_meta(key, value)
            return None
        rows = self.rows("SELECT value FROM meta WHERE key=?", key)
        return rows[0][0] if rows else None

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        self.enabled()
        with process_lock(self.cfg.data / ".workout.lock", busy_code="workout_operation_busy"):
            yield

    def execute[T](self, action: Callable[[], T]) -> T:
        try:
            return action()
        except Exception as exc:
            error = translate_error(exc)
            if error.status == 429:
                self.meta(
                    "retry_at", str(self.now() + max(error.retry_after, self.cfg.workouts.cooldown))
                )
            if error.status == 401:
                self.session.client = None
                self.meta("session_status", error.code)
            if error is exc:
                raise
            raise error from None

    def connect(self):
        if float(self.meta("retry_at") or 0) > self.now():
            raise AppError("workout_garmin_backoff", status=429)
        if self.meta("session_status") == "workout_reauthentication_required":
            raise AppError("workout_reauthentication_required", status=401)
        return self.execute(self.session.get)

    def authenticate(self, email: str, password: str, prompt) -> dict[str, Any]:
        with self.exclusive():
            if float(self.meta("retry_at") or 0) > self.now():
                raise AppError("workout_garmin_backoff")
            self.execute(lambda: self.session.authenticate(email, password, prompt))
            self.meta("session_status", "authenticated")
        return self.status()

    def session_check(self, *, forget: bool = False) -> dict[str, Any]:
        with self.exclusive():
            if forget:
                self.session.forget()
                self.meta("session_status", "workout_authentication_required")
            else:
                client = self.connect()
                self.execute(lambda: client.get_workouts(start=0, limit=1))
                self.success()
        return self.status()

    def success(self, kind: str = "operation") -> None:
        self.meta("session_status", "authenticated")
        self.meta("last_operation", self.clock().isoformat())
        if kind != "operation":
            self.meta(f"last_{kind}", self.clock().isoformat())

    def status(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "enabled": self.cfg.workouts.enabled,
            "library_version": library_version(),
            "configuration_error": self.cfg.workouts.error,
        }
        if not self.cfg.workouts.enabled or self.cfg.workouts.error:
            return result
        try:
            pending = self.rows(
                "SELECT count(*) FROM workout_requests WHERE state='pending' AND expires>?",
                self.now(),
            )
            issues = self.rows(
                "SELECT count(*) FROM workout_requests WHERE state IN ('in_progress','partial','failed')"
            )
            storage = self.session.status()
            status = self.meta("session_status") if storage == "token_saved" else storage
            result.update(
                session_status=status or storage,
                token_storage=storage,
                reauthentication_required=status
                in {"workout_reauthentication_required", "workout_authentication_required"},
                pending_approvals=pending[0][0] if pending else 0,
                incomplete_operations=issues[0][0] if issues else 0,
                last_successful_operation=self.meta("last_operation"),
                last_publication=self.meta("last_publication"),
                last_calendar_verification=self.meta("last_calendar"),
                timezone=self.zone.key,
                max_batch=self.cfg.workouts.batch,
                weekly_running_sessions=training_profile(self.cfg).weekly_runs,
            )
        except (AppError, OSError, sqlite3.Error):
            result["session_status"] = "workout_status_unavailable"
        return result

    def calendar_read(self, client, start: str, stop: str) -> list[dict[str, Any]]:
        if not 0 <= (local_day(stop) - local_day(start)).days < 90:
            raise AppError("invalid_workout_calendar_range")
        raw = self.execute(lambda: client.get_scheduled_workouts_by_period(start, stop))
        if not isinstance(raw, list) or len(raw) > 1000:
            raise AppError("workout_invalid_calendar_response")
        entries = [calendar_entry(item) for item in raw]
        owned = {
            row["id"]: (row["workout_id"], row["day"])
            for row in self.rows(
                "SELECT id, workout_id, day FROM workout_occurrences WHERE day BETWEEN ? AND ? AND state='published'",
                start,
                stop,
            )
        }
        for entry in entries:
            entry["managed"] = owned.get(entry["occurrence_id"]) == (
                entry["workout_id"],
                entry["date"],
            )
        self.success("calendar")
        return [entry for entry in entries if start <= entry["date"] <= stop]

    def scheduled(self, start: str, stop: str) -> dict[str, Any]:
        with self.exclusive():
            return {
                "status": "verified",
                "workouts": self.calendar_read(self.connect(), start, stop),
                "local_sessions": self.local_plan_days(start, stop),
                "watch_sync": "unknown",
            }

    def local_plan_days(self, start: str, stop: str) -> list[dict[str, Any]]:
        days: dict[str, dict[str, Any] | None] = {}
        plans = self.rows(
            """
            SELECT id,body FROM workout_requests
            WHERE operation='plan' AND state IN ('in_progress','succeeded','partial','failed')
              AND json_extract(body,'$.end_date')>=? AND json_extract(body,'$.start_date')<=?
            ORDER BY rowid DESC
        """,
            start,
            stop,
        )
        for row in plans:
            plan = json.loads(row["body"])
            for entry in plan["entries"]:
                days.setdefault(entry["date"], None)
            for day in plan["rest_days"]:
                days.setdefault(day, {"date": day, "activity": "rest", "operation_id": row["id"]})
            for session in plan.get("other_sessions", []):
                days.setdefault(session["date"], {**session, "operation_id": row["id"]})
        return [
            entry
            for day, entry in sorted(days.items())
            if entry is not None and start <= day <= stop
        ]

    def completed(self, start: str, stop: str) -> dict[str, Any]:
        self.enabled()
        first, last = local_day(start), local_day(stop)
        if not 0 <= (last - first).days < 90:
            raise AppError("invalid_workout_calendar_range")
        entries = []
        if (self.cfg.data / "analyzer.sqlite3").is_file():
            with open_store(self.cfg.data) as store:
                profile = get_preferences(self.cfg, store, first, last, self.today())
                entries = compare_period(
                    store,
                    self.zone,
                    first,
                    last,
                    self.clock(),
                    profile["preferences"].get("sport_references"),
                )
        return {"source": "local", "workouts": entries, "timezone": self.zone.key}

    def execution(self, occurrence_id: int | str) -> dict[str, Any]:
        self.enabled()
        if isinstance(occurrence_id, str):
            rows = self.rows(
                """SELECT s.*, a.activity_id FROM local_training_sessions s
                   LEFT JOIN training_local_associations a ON a.session_id=s.id WHERE s.id=? AND s.state='planned'""",
                occurrence_id,
            )
            if not rows:
                raise AppError("workout_not_found")
            row = rows[0]
            workout = StructuredWorkout.model_validate_json(row["definition"])
            with open_store(self.cfg.data) as store:
                evidence = (
                    store.training_analysis(row["activity_id"])
                    if row["activity_id"] is not None
                    else None
                )
            return {
                "session_id": occurrence_id,
                "activity_id": row["activity_id"],
                "date": row["day"],
                "name": workout.name,
                "sport": workout.sport_type,
                "candidate_activity_ids": [],
                "match": "manual" if row["activity_id"] is not None else None,
                "execution": interval_execution(workout, evidence or {}),
            }
        rows = self.rows("SELECT day,definition FROM workout_occurrences WHERE id=?", occurrence_id)
        if not rows:
            raise AppError("workout_occurrence_not_managed")
        day = rows[0]["day"]
        with open_store(self.cfg.data) as store:
            key = local_day(day)
            entry = next(
                item
                for item in compare_period(store, self.zone, key, key, self.clock())
                if item["occurrence_id"] == occurrence_id
            )
            evidence = (
                store.training_analysis(entry["activity_id"])
                if entry["activity_id"] is not None
                else None
            )
        analysis = interval_execution(
            StructuredWorkout.model_validate_json(rows[0]["definition"]), evidence or {}
        )
        return {**entry, "execution": analysis}

    def associate(
        self,
        occurrence_id: int | str,
        activity_id: int | None,
        reason: str = "",
        *,
        substitution: bool = False,
    ) -> dict[str, Any]:
        with self.exclusive(), open_store(self.cfg.data, write=True) as store, store.db:
            store.db.execute("BEGIN IMMEDIATE")
            return save_association(
                store, occurrence_id, activity_id, reason, self.now(), substitution=substitution
            )

    def _remote_workouts(
        self, client, offset: int, limit: int, *, running: bool = False
    ) -> list[dict[str, Any]]:
        filters = {"sport_type_keys": ["running"]} if running else {}
        raw = self.execute(
            lambda: client.get_workouts(
                start=offset, limit=limit, order_by="CREATED_DATE", order_seq="DESC", **filters
            )
        )
        if (
            not isinstance(raw, list)
            or len(raw) > limit
            or any(not isinstance(item, dict) for item in raw)
        ):
            raise AppError("workout_invalid_garmin_response")
        return raw

    def list_workouts(
        self, offset: int = 0, limit: int = 20, running: bool = False
    ) -> dict[str, Any]:
        if not 0 <= offset <= 10000 or not 1 <= limit <= 30:
            raise AppError("invalid_workout_pagination")
        with self.exclusive():
            markers = {
                row["garmin_id"]: row["marker"]
                for row in self.rows(
                    "SELECT garmin_id,marker FROM workout_library WHERE state='verified'"
                )
            }
            items = []
            for raw in self._remote_workouts(self.connect(), offset, limit, running=running):
                entry = remote_workout(raw)
                marker = markers.get(entry["workout_id"])
                entry["managed"] = bool(marker and str(raw.get("description", "")).endswith(marker))
                items.append(entry)
            self.success()
            return {
                "status": "available",
                "workouts": items,
                "next_offset": offset + limit if len(items) == limit else None,
            }

    def remote(self, client, workout_id: int) -> dict[str, Any]:
        item = self.execute(lambda: client.get_workout_by_id(workout_id))
        if remote_workout(item)["workout_id"] != workout_id:
            raise AppError("workout_invalid_garmin_response")
        return item

    def owned(self, workout_id: int, *, include_deleted: bool = False) -> sqlite3.Row:
        rows = self.rows(
            """SELECT * FROM workout_library WHERE garmin_id=?
               AND (state='verified' OR (? AND state='deleted'))""",
            workout_id,
            include_deleted,
        )
        if not rows:
            raise AppError("workout_not_managed")
        return rows[0]

    def details(self, workout_id: int) -> dict[str, Any]:
        with self.exclusive():
            item = self.remote(self.connect(), workout_id)
            detail = remote_workout(item)
            rows = self.rows(
                "SELECT * FROM workout_library WHERE garmin_id=? AND state='verified'", workout_id
            )
            owned = (
                rows[0]
                if rows and str(item.get("description", "")).endswith(rows[0]["marker"])
                else None
            )
            detail.update(
                managed=bool(owned),
                definition=json.loads(owned["definition"]) if owned else None,
                garmin_steps=workout_structure(item),
            )
            self.success()
            return detail

    def inspect_request(self, identifier: str) -> dict[str, Any]:
        if not re.fullmatch(r"[a-f0-9]{32}", identifier):
            raise AppError("workout_preview_not_found")
        rows = self.rows("SELECT * FROM workout_requests WHERE id=?", identifier)
        if not rows:
            raise AppError("workout_preview_not_found")
        item = dict(rows[0])
        item["body"] = json.loads(item["body"])
        item["result"] = json.loads(item["result"]) if item["result"] is not None else None
        if item["state"] in {"pending", "approved"} and item["expires"] <= self.now():
            item["state"] = "expired"
        return item

    def request(self, operation: str, body: dict[str, Any], source: str) -> dict[str, Any]:
        self.enabled()
        if operation not in WRITE_OPERATIONS:
            raise AppError("workout_invalid_operation")
        identifier = token_hex(16)
        now = self.now()
        self.write(
            "INSERT INTO workout_requests(id,digest,operation,body,source,created,expires,state) VALUES (?,?,?,?,?,?,?,'pending')",
            identifier,
            fingerprint([operation, body]),
            operation,
            compact(body),
            source,
            now,
            now + APPROVAL_SECONDS,
        )
        return {
            "preview_id": identifier,
            "operation": operation,
            "state": "pending",
            "approval_url": f"{self.cfg.workouts.dashboard_url}/planner/request?id={identifier}",
            "expires_at": datetime.fromtimestamp(now + APPROVAL_SECONDS, UTC).isoformat(),
        }

    def preview(self, workout: StructuredWorkout, source: str) -> dict[str, Any]:
        self.enabled()
        definition = workout.definition()
        day = workout.scheduled_date
        conflicts, warnings = (
            self.preview_calendar(day, day)
            if day and workout.sport_type in GARMIN_WORKOUT_SPORTS
            else ([], [])
        )
        existing = self.reusable_workout(
            workout, preferred_ids={entry["workout_id"] for entry in conflicts if entry["managed"]}
        )
        advice = {
            "duplicate_candidates": [existing["garmin_id"]]
            if existing and existing["garmin_id"]
            else [],
            "calendar_entries": conflicts,
            "warnings": warnings,
        }
        result = self.request(
            "create_schedule" if day else "create",
            {"workout": definition, "date": day, "advice": advice},
            source,
        )
        return {
            **result,
            "workout": definition,
            "date": day,
            "summary": workout_summary(workout),
            **advice,
        }

    def preview_multisport(
        self, plan: MultisportPlan, source: str, *, check_calendar: bool = True
    ) -> dict[str, Any]:
        from .planner_review import planned_volume

        self.enabled()
        if len(plan.sessions) > self.cfg.workouts.batch:
            raise AppError("workout_plan_batch_limit")
        remote = any(
            session.is_selected() and session.workout.sport_type in GARMIN_WORKOUT_SPORTS
            for session in plan.sessions
        )
        calendar, warnings = (
            self.preview_calendar(plan.start_date, plan.end_date)
            if check_calendar and remote
            else ([], [])
        )
        entries: list[dict[str, Any]] = []
        for session in sorted(plan.sessions, key=lambda item: item.workout.scheduled_date or ""):
            workout = session.workout
            entries.append(
                {
                    "date": workout.scheduled_date,
                    "workout": workout.definition(),
                    "role": session.role,
                    "selected": session.is_selected(),
                    "alternative_group": session.alternative_group,
                    "additional": True,
                }
            )
        body = {
            "name": plan.name,
            "start_date": plan.start_date,
            "end_date": plan.end_date,
            "rest_days": plan.rest_days,
            "entries": entries,
            "weeks": {},
            "advice": {"calendar_entries": calendar, "warnings": warnings},
        }
        annotated = [
            {**entry, "summary": workout_summary(parse_model(StructuredWorkout, entry["workout"]))}
            for entry in entries
        ]
        selected_groups = {
            (entry["date"], entry["alternative_group"]) for entry in entries if entry["selected"]
        }
        estimates = [
            {
                "sport": item["workout"]["sport_type"],
                "summary": item["summary"],
                "bucket": "unselected"
                if not item["selected"]
                and item["alternative_group"]
                and (item["date"], item["alternative_group"]) in selected_groups
                else "choices"
                if not item["selected"] and item["role"] == "alternative"
                else "optional"
                if item["role"] == "optional"
                else "committed",
            }
            for item in annotated
        ]
        return {
            **self.request("plan", body, source),
            **body,
            "entries": annotated,
            "planned_volume": planned_volume(estimates),
            "timezone": self.zone.key,
        }

    def submit_multisport(self, plan: MultisportPlan) -> dict[str, Any]:
        request = self.preview_multisport(plan, "mcp", check_calendar=False)
        return self.publish(request["preview_id"], "plan", direct_mcp=True)

    def local_structured(self, start: str, end: str) -> list[dict[str, Any]]:
        return [
            {key: value for key, value in dict(row).items() if key != "definition"}
            | {"workout": json.loads(row["definition"])}
            for row in self.rows(
                """SELECT s.id,s.day,s.role,s.definition,s.alternative_group,l.activity_id,
                   CASE WHEN s.state='choice' AND s.role='alternative' AND (
                     EXISTS (SELECT 1 FROM workout_occurrences o WHERE o.day=s.day AND o.state='published'
                       AND o.alternative_group=s.alternative_group)
                     OR EXISTS (SELECT 1 FROM local_training_sessions a WHERE a.day=s.day AND a.state='planned'
                       AND a.alternative_group=s.alternative_group)
                   ) THEN 'unselected' ELSE s.state END AS state
                   FROM local_training_sessions s LEFT JOIN training_local_associations l ON l.session_id=s.id
                   WHERE s.day BETWEEN ? AND ? AND s.state!='cancelled' ORDER BY s.day,s.created,s.id""",
                start,
                end,
            )
        ]

    def local_count(self, day: str) -> int:
        return self.rows(
            "SELECT count(*) FROM local_training_sessions WHERE day=? AND state='planned'", day
        )[0][0]

    def local_workout_match(self, entry: dict[str, Any]) -> sqlite3.Row | None:
        rows = self.rows(
            """SELECT s.id,s.state FROM local_training_sessions s JOIN workout_requests r ON r.id=s.request_id
               WHERE s.day IS ? AND s.role=? AND s.alternative_group IS ? AND s.definition=?
                 AND (CASE WHEN r.operation='replace' THEN json_extract(r.body,'$.occurrence_id') END) IS ?
               ORDER BY s.created,s.id LIMIT 1""",
            entry["date"],
            entry.get("role", "required"),
            entry.get("alternative_group"),
            compact(entry["workout"]),
            entry.get("replacing_occurrence"),
        )
        return rows[0] if rows else None

    def save_local_workout(self, entry: dict[str, Any], request_id: str) -> str:
        role = entry.get("role", "required")
        state = "choice" if entry.get("selected") is False else "planned"
        existing = self.local_workout_match(entry)
        identifier = (
            existing["id"]
            if existing
            else fingerprint(
                [
                    entry["date"],
                    role,
                    entry.get("alternative_group"),
                    entry["workout"],
                    None,  # Historical placeholder in local workout fingerprints.
                    entry.get("replacing_occurrence"),
                ]
            )[:32]
        )
        if (
            state == "planned"
            and (day := entry["date"])
            and (not existing or existing["state"] != "planned")
        ):
            remote = self.rows(
                "SELECT count(*) FROM workout_occurrences WHERE day=? AND state='published'",
                day,
            )[0][0]
            self.require_available(
                day,
                scheduled_sessions=self.local_count(day)
                + remote
                - int(entry.get("replacing_occurrence") is not None),
            )
        self.write(
            """INSERT INTO local_training_sessions(id,day,role,state,definition,request_id,created,alternative_group)
               VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
               state=excluded.state,request_id=excluded.request_id""",
            identifier,
            entry["date"],
            role,
            state,
            compact(entry["workout"]),
            request_id,
            self.now(),
            entry.get("alternative_group"),
        )
        return identifier

    def preview_calendar(self, start: str, stop: str) -> tuple[list[dict[str, Any]], list[str]]:
        try:
            return self.scheduled(start, stop)["workouts"], []
        except AppError as exc:
            return [], [exc.code]

    def preview_plan(
        self, plan: TrainingPlan, source: str, *, check_calendar: bool = True
    ) -> dict[str, Any]:
        self.enabled()
        if len(plan.workouts) > self.cfg.workouts.batch:
            raise AppError("workout_plan_batch_limit")
        calendar, warnings = (
            self.preview_calendar(plan.start_date, plan.end_date) if check_calendar else ([], [])
        )
        entries = []
        weeks: dict[str, dict[str, Any]] = {}
        for workout in sorted(plan.workouts, key=lambda workout: workout.scheduled_date or ""):
            day = workout.scheduled_date
            assert day is not None
            week = local_day(day) - timedelta(days=local_day(day).weekday())
            total = weeks.setdefault(
                week.isoformat(), {"known_duration_s": 0, "known_distance_m": 0, "workouts": 0}
            )
            summary = workout_summary(workout)
            total["workouts"] += 1
            for key in ("known_duration_s", "known_distance_m"):
                total[key] += summary[key]
            definition = workout.definition()
            duplicate = self.reusable_workout(
                workout,
                preferred_ids={
                    entry["workout_id"]
                    for entry in calendar
                    if entry["date"] == day and entry["managed"]
                },
            )
            entries.append(
                {
                    "date": day,
                    "workout": definition,
                    "summary": summary,
                    "duplicate_candidates": [duplicate["garmin_id"]]
                    if duplicate and duplicate["garmin_id"]
                    else [],
                }
            )
        body: dict[str, Any] = {
            "name": plan.name,
            "start_date": plan.start_date,
            "end_date": plan.end_date,
            "rest_days": plan.rest_days,
            "other_sessions": [session.model_dump() for session in plan.other_sessions],
            "entries": [{"date": entry["date"], "workout": entry["workout"]} for entry in entries],
            "weeks": weeks,
            "advice": {
                "calendar_entries": [
                    item
                    for item in calendar
                    if item["date"] in {entry["date"] for entry in entries}
                ],
                "warnings": warnings,
                "duplicate_candidates": sorted(
                    {
                        identifier
                        for entry in entries
                        for identifier in entry["duplicate_candidates"]
                    }
                ),
            },
        }
        return {
            **self.request("plan", body, source),
            **body,
            "entries": entries,
            "weeks": weeks,
            **body["advice"],
            "timezone": self.zone.key,
        }

    def preview_mutation(
        self,
        operation: str,
        source: str,
        *,
        workout_id: int | None = None,
        occurrence_id: int | None = None,
        day: str | None = None,
        workout: StructuredWorkout | None = None,
    ) -> dict[str, Any]:
        self.enabled()
        if operation not in {"schedule", "reschedule", "unschedule", "update", "delete"}:
            raise AppError("workout_invalid_operation")
        if (operation in {"schedule", "reschedule"}) != (day is not None):
            raise AppError("workout_invalid_operation")
        if operation in {"reschedule", "unschedule"}:
            if workout_id is not None or occurrence_id is None:
                raise AppError("workout_invalid_operation")
            rows = self.rows(
                "SELECT * FROM workout_occurrences WHERE id=? AND state='published'", occurrence_id
            )
            if not rows:
                raise AppError("workout_occurrence_not_managed")
            workout_id = rows[0]["workout_id"]
            original_day = rows[0]["day"]
        else:
            if occurrence_id is not None:
                raise AppError("workout_invalid_operation")
            original_day = None
        if workout_id is None:
            raise AppError("workout_id_required")
        owned = self.owned(workout_id)
        if day is not None:
            local_day(day)
        if (operation == "update") != (workout is not None) or (workout and workout.scheduled_date):
            raise AppError("workout_invalid_operation")
        changed = workout.definition() if workout else None
        body = {
            "workout_id": workout_id,
            "occurrence_id": occurrence_id,
            "date": day,
            "original_date": original_day,
            "workout": changed,
            "previous_fingerprint": owned["fingerprint"],
            "name": json.loads(owned["definition"])["name"],
        }
        conflicts, warnings = self.preview_calendar(day, day) if day else ([], [])
        body["advice"] = {"calendar_entries": conflicts, "warnings": warnings}
        return {
            **self.request(operation, body, source),
            **body,
            "calendar_entries": conflicts,
            "warnings": warnings,
        }

    def retry_plan(self, identifier: str, source: str) -> dict[str, Any]:
        item = self.inspect_request(identifier)
        if item["operation"] != "plan" or item["state"] not in {"partial", "failed"}:
            raise AppError("workout_plan_retry_unavailable")
        body = item["body"]
        success = {
            entry["date"]
            for entry in item["result"].get("entries", [])
            if entry["status"] == "succeeded"
        }
        remaining = [
            entry["workout"] | {"scheduled_date": entry["date"]}
            for entry in body["entries"]
            if entry["date"] not in success
        ]
        plan = parse_model(
            TrainingPlan,
            {key: value for key, value in body.items() if key not in {"entries", "advice", "weeks"}}
            | {"workouts": remaining},
        )
        return self.preview_plan(plan, source)

    def approve(self, identifier: str, confirmation: str) -> dict[str, Any]:
        self.enabled()
        with self.exclusive():
            item = self.inspect_request(identifier)
            if item["state"] != "pending":
                raise AppError("workout_preview_not_pending")
            required = self.confirmation(item)
            if confirmation != required:
                raise AppError("workout_confirmation_incorrect")
            self.write(
                "UPDATE workout_requests SET state='approved' WHERE id=? AND state='pending'",
                identifier,
            )
        return {"preview_id": identifier, "state": "approved"}

    def remove_calendar_workout(self, occurrence_id: int | str, day: str) -> None:
        self.enabled()
        local_day(day)
        if isinstance(occurrence_id, str):
            with self.exclusive(), open_store(self.cfg.data, write=True) as store, store.db:
                updated = store.db.execute(
                    """UPDATE local_training_sessions SET state='cancelled'
                       WHERE id=? AND day=? AND day>=? AND state IN ('planned','choice') AND NOT EXISTS (
                           SELECT 1 FROM training_local_associations WHERE session_id=?
                       )""",
                    (occurrence_id, day, self.today().isoformat(), occurrence_id),
                )
                if updated.rowcount != 1:
                    raise AppError("workout_occurrence_not_removable")
            return
        preview = self.preview_mutation("unschedule", "website", occurrence_id=occurrence_id)
        if preview["original_date"] != day:
            raise AppError("workout_occurrence_changed")
        identifier = preview["preview_id"]
        self.approve(identifier, self.confirmation({"operation": "unschedule", "body": preview}))
        result = self.publish(identifier, "unschedule")
        if result["status"] != "succeeded" or not result.get("verified"):
            raise AppError(result.get("error", AMBIGUOUS))

    def delete_library_workout(self, workout_id: int) -> dict[str, Any]:
        preview = self.preview_mutation("delete", "website", workout_id=workout_id)
        identifier = preview["preview_id"]
        self.approve(identifier, self.confirmation({"operation": "delete", "body": preview}))
        return self.publish(identifier, "delete")

    @staticmethod
    def confirmation(item: dict[str, Any]) -> str:
        if item["operation"] == "delete":
            return f"DELETE {item['body']['workout_id']}"
        if item["operation"] == "unschedule":
            return f"REMOVE {item['body']['occurrence_id']}"
        return "approve"

    def submit_workout(
        self, operation: str, workout: StructuredWorkout, *, additional: bool = False
    ) -> dict[str, Any]:
        day = workout.scheduled_date
        if operation == "create_schedule":
            day = day or self.today().isoformat()
        elif operation != "create" or day is not None:
            raise AppError("workout_invalid_operation")
        body: dict[str, Any] = {"workout": workout.definition(), "date": day}
        if additional:
            body["additional"] = True
        request = self.request(operation, body, "mcp")
        return self.publish(request["preview_id"], operation, direct_mcp=True)

    def submit_plan(self, plan: TrainingPlan) -> dict[str, Any]:
        request = self.preview_plan(plan, "mcp", check_calendar=False)
        return self.publish(request["preview_id"], "plan", direct_mcp=True)

    def submit_replacement(
        self, occurrence_id: int, workout: StructuredWorkout, *, allow_local_only: bool = False
    ) -> dict[str, Any]:
        self.enabled()
        occurrences = self.rows(
            "SELECT day,workout_id,role,alternative_group FROM workout_occurrences WHERE id=?",
            occurrence_id,
        )
        if not occurrences:
            raise AppError("workout_occurrence_not_managed")
        day = occurrences[0]["day"]
        if workout.scheduled_date is not None and workout.scheduled_date != day:
            raise AppError("workout_replacement_date_mismatch")
        self.require_available(day)
        local = workout.sport_type not in GARMIN_WORKOUT_SPORTS
        if local and not allow_local_only:
            raise AppError("workout_local_substitution_confirmation_required")
        request = self.request(
            "replace",
            {
                "workout": workout.definition(),
                "date": day,
                "occurrence_id": occurrence_id,
                "workout_id": occurrences[0]["workout_id"],
                "role": occurrences[0]["role"],
                "alternative_group": occurrences[0]["alternative_group"],
                **({"local_substitution": True} if local else {}),
            },
            "mcp",
        )
        return self.publish(request["preview_id"], "replace", direct_mcp=True)

    def retry_replacement(self, identifier: str) -> dict[str, Any]:
        item = self.inspect_request(identifier)
        body = item["body"]
        if (
            item["operation"] != "replace"
            or item["state"] != "partial"
            or item["source"] != "mcp"
            or item["digest"] != fingerprint(["replace", body])
            or (item["result"] or {}).get("replacement_retry_id")
        ):
            raise AppError("workout_replacement_retry_unavailable")
        result = self.submit_replacement(
            body["occurrence_id"],
            parse_model(StructuredWorkout, body["workout"] | {"scheduled_date": body["date"]}),
            allow_local_only=bool(body.get("local_substitution")),
        )
        if result.get("operation_id") and result["status"] in {"partial", "succeeded"}:
            self.write(
                "UPDATE workout_requests SET result=json_set(result,'$.replacement_retry_id',?) WHERE id=?",
                result["operation_id"],
                identifier,
            )
        return result

    def publish(
        self, identifier: str, expected: str, *, direct_mcp: bool = False
    ) -> dict[str, Any]:
        with self.exclusive():
            item = self.inspect_request(identifier)
            if item["operation"] != expected or item["digest"] != fingerprint(
                [expected, item["body"]]
            ):
                raise AppError("workout_preview_mismatch")
            if item["state"] == "expired":
                raise AppError("workout_preview_expired")
            if item["state"] in {"succeeded", "partial", "failed"}:
                return {"status": "already_consumed", "previous_result": item["result"]}
            authorized = (
                direct_mcp and item["source"] == "mcp" and expected in MCP_DIRECT_OPERATIONS
            )
            if item["state"] != "approved" and not (authorized and item["state"] == "pending"):
                raise AppError(
                    "workout_approval_required"
                    if item["state"] == "pending"
                    else "workout_reconciliation_required"
                )
            if item["state"] == "pending":
                self.write("UPDATE workout_requests SET state='approved' WHERE id=?", identifier)
            if expected == "plan":
                return self.plan_batch(item)
            local = (
                expected in {"create", "create_schedule"}
                and item["body"]["workout"]["sport_type"] not in GARMIN_WORKOUT_SPORTS
            )
            client = None if local else self.connect()
            self.write("UPDATE workout_requests SET state='in_progress' WHERE id=?", identifier)
            try:
                result = self.apply(client, expected, item["body"], identifier, item["source"])
            except AppError as exc:
                result = {
                    "status": "partial" if exc.code == AMBIGUOUS else "failed",
                    "error": exc.code,
                }
            result["operation_id"] = identifier
            result["watch_sync"] = "unknown"
            self.write(
                "UPDATE workout_requests SET state=?,result=?,completed=? WHERE id=?",
                result["status"],
                compact(result),
                self.now(),
                identifier,
            )
            return result

    def continue_plan(self, identifier: str) -> dict[str, Any]:
        with self.exclusive():
            item = self.inspect_request(identifier)
            if item["operation"] != "plan" or item["digest"] != fingerprint(["plan", item["body"]]):
                raise AppError("workout_preview_mismatch")
            if item["state"] != "in_progress":
                raise AppError("workout_plan_not_in_progress")
            return self.plan_batch(item)

    def plan_batch(self, item: dict[str, Any]) -> dict[str, Any]:
        body = item["body"]
        processed = (item["result"] or {}).get("entries", [])
        start = len(processed)
        subset = body | {"entries": body["entries"][start : start + PLAN_STEP_BATCH]}
        remote = any(
            entry.get("selected", True) and entry["workout"]["sport_type"] in GARMIN_WORKOUT_SPORTS
            for entry in subset["entries"]
        )
        connection_error = None
        try:
            client = self.connect() if remote else None
        except AppError as error:
            if not any("role" in entry for entry in subset["entries"]):
                raise
            client, connection_error = None, error.code
        self.write("UPDATE workout_requests SET state='in_progress' WHERE id=?", item["id"])
        batch = self.apply(
            client, "plan", subset, item["id"], item["source"], blocked=connection_error
        )
        results = processed + batch["entries"]
        remaining = len(body["entries"]) - len(results)
        if remaining:
            status = "in_progress"
        elif all(entry["status"] == "succeeded" for entry in results):
            status = "succeeded"
        elif all(entry["status"] == "failed" for entry in results):
            status = "failed"
        else:
            status = "partial"
        result = {
            **batch,
            "status": status,
            "entries": results,
            "remaining": remaining,
            "operation_id": item["id"],
            "watch_sync": "unknown",
        }
        self.write(
            "UPDATE workout_requests SET state=?,result=?,completed=? WHERE id=?",
            status,
            compact(result),
            None if remaining else self.now(),
            item["id"],
        )
        return result

    def verified(self, item: dict[str, Any], payload: dict[str, Any], marker: str) -> bool:
        return (
            safe_string(item.get("description"), 900).endswith(marker)
            and item.get("workoutName") == payload.get("workoutName")
            and remote_workout(item)["sport"] == payload["sportType"]["sportTypeKey"]
            and workout_structure(item) == workout_structure(payload)
        )

    def backfill_distance(
        self, client, ident: int, item: dict[str, Any], payload: dict[str, Any], marker: str
    ) -> dict[str, Any]:
        """Add missing distance metadata to a verified remote workout."""
        distance = distance_readback(item, payload)
        if not distance or distance["garmin_estimated_distance_m"] is not None:
            return distance
        try:
            self.execute(
                lambda: client.update_workout(
                    ident, item | {GARMIN_DISTANCE_FIELD: payload[GARMIN_DISTANCE_FIELD]}
                )
            )
        except AppError as exc:
            if exc.status not in {0, 400, 422}:
                raise
        updated = self.remote(client, ident)
        if not self.verified(updated, payload, marker):
            raise AppError(AMBIGUOUS)
        return distance_readback(updated, payload)

    def reusable_workout(
        self, workout: StructuredWorkout, *, preferred_ids: Collection[int] = ()
    ) -> sqlite3.Row | None:
        key = workout_reuse_key(workout)
        best = None
        rows = self.rows(
            """SELECT * FROM workout_library
               WHERE state!='deleted' AND COALESCE(json_extract(definition,'$.sport_type'),'running')=?
               ORDER BY state!='verified', updated DESC, local_id""",
            workout.sport_type,
        )
        for row in rows:
            candidate = parse_model(StructuredWorkout, json.loads(row["definition"]))
            if workout_reuse_key(candidate) == key:
                if not preferred_ids or row["garmin_id"] in preferred_ids:
                    return row
                if best is None:
                    best = row
        return best

    def create(
        self, client, workout: StructuredWorkout, source: str, existing: sqlite3.Row | None
    ) -> tuple[int, str, dict[str, Any]]:
        local_id = existing["local_id"] if existing else token_hex(16)
        marker = existing["marker"] if existing else f"[GRA:{token_hex(12)}]"
        template = (
            parse_model(StructuredWorkout, json.loads(existing["definition"]))
            if existing
            else workout
        )
        payload = self.execute(lambda: garmin_payload(template, marker))
        ident = existing["garmin_id"] if existing else None
        creation = "reused" if existing else "created"
        if existing and ident is None:
            found: list[int] = []
            for offset in range(0, 90, 30):
                page = self._remote_workouts(
                    client, offset, 30, running=workout.sport_type == "running"
                )
                found.extend(
                    remote_workout(item)["workout_id"]
                    for item in page
                    if str(item.get("description", "")).endswith(marker)
                )
                if len(page) < 30:
                    break
            if len(found) != 1:
                raise AppError(AMBIGUOUS)
            ident, creation = found[0], "reconciled"
        if not existing:
            raw = workout.definition()
            self.write(
                "INSERT INTO workout_library VALUES (?,?,?,NULL,?,?,'creating',?,?)",
                local_id,
                fingerprint(raw),
                marker,
                compact(raw),
                source,
                self.now(),
                self.now(),
            )
            try:
                response = self.execute(lambda: client.upload_workout(payload))
            except AppError as exc:
                if exc.status in {400, 401, 409, 422, 429}:
                    self.write(
                        "DELETE FROM workout_library WHERE local_id=? AND garmin_id IS NULL",
                        local_id,
                    )
                    raise
                try:
                    pending = self.rows("SELECT * FROM workout_library WHERE local_id=?", local_id)[
                        0
                    ]
                    return self.create(client, workout, source, pending)
                except AppError:
                    raise AppError(AMBIGUOUS) from None
            ident = positive_id(response.get("workoutId")) if isinstance(response, dict) else None
            if ident is None:
                raise AppError(AMBIGUOUS)
            self.write(
                "UPDATE workout_library SET garmin_id=?,updated=? WHERE local_id=?",
                ident,
                self.now(),
                local_id,
            )
        assert ident is not None
        try:
            item = self.remote(client, ident)
            if not self.verified(item, payload, marker):
                return ident, "unverified", {}
        except AppError:
            return ident, "unverified", {}
        distance = (
            self.backfill_distance(client, ident, item, payload, marker)
            if creation == "reused"
            else distance_readback(item, payload)
        )
        self.write(
            "UPDATE workout_library SET garmin_id=?,state='verified',updated=? WHERE local_id=?",
            ident,
            self.now(),
            local_id,
        )
        self.success("publication")
        return ident, creation, distance

    def assert_owned(self, client, workout_id: int, expected: str | None = None) -> sqlite3.Row:
        return self.verified_workout(client, workout_id, expected)[0]

    def verified_workout(
        self, client, workout_id: int, expected: str | None = None
    ) -> tuple[sqlite3.Row, dict[str, Any], dict[str, Any]]:
        owned = self.owned(workout_id)
        if expected is not None and expected != owned["fingerprint"]:
            raise AppError("workout_preview_stale")
        item = self.remote(client, workout_id)
        if not str(item.get("description", "")).endswith(owned["marker"]):
            raise AppError("workout_ownership_changed")
        definition = parse_model(StructuredWorkout, json.loads(owned["definition"]))
        payload = self.execute(lambda: garmin_payload(definition, owned["marker"]))
        if not self.verified(item, payload, owned["marker"]):
            raise AppError("workout_definition_changed_in_garmin")
        return owned, item, payload

    def schedule(
        self,
        client,
        owned: sqlite3.Row,
        day: str,
        request_id: str,
        *,
        replace_occurrence: int | None = None,
        additional: bool = False,
        entry: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        workout_id = owned["garmin_id"]
        entries = self.calendar_read(client, day, day)
        matches = [entry for entry in entries if entry["workout_id"] == workout_id]
        if matches:
            occurrence = matches[0]
            if len(matches) != 1:
                raise AppError("workout_calendar_ambiguous")
            return {
                "scheduled": True,
                "verified": True,
                **occurrence,
                "scheduling": "already_present",
            }
        if any(
            not entry["managed"]
            or (not additional and entry["occurrence_id"] != replace_occurrence)
            for entry in entries
        ):
            raise AppError("workout_calendar_conflict")
        self.require_available(
            day,
            scheduled_sessions=len(entries)
            + self.local_count(day)
            - int(replace_occurrence is not None),
        )
        if replace_occurrence is not None and len(entries) != 1:
            raise AppError("workout_occurrence_changed")
        if self.rows(
            "SELECT 1 FROM workout_calendar_attempts WHERE workout_id=? AND day=? AND state='pending'",
            workout_id,
            day,
        ):
            raise AppError(AMBIGUOUS)
        self.write(
            "INSERT OR REPLACE INTO workout_calendar_attempts VALUES (?,?,?,'pending')",
            workout_id,
            day,
            request_id,
        )
        try:
            response = self.execute(lambda: client.schedule_workout(workout_id, day))
        except AppError as exc:
            if exc.status in {400, 401, 404, 409, 422, 429}:
                self.write(
                    "DELETE FROM workout_calendar_attempts WHERE workout_id=? AND day=?",
                    workout_id,
                    day,
                )
                raise
            try:
                found = [
                    entry
                    for entry in self.calendar_read(client, day, day)
                    if entry["workout_id"] == workout_id
                ]
            except AppError:
                found = []
            if len(found) == 1:
                return {
                    "scheduled": True,
                    "verified": True,
                    **found[0],
                    "scheduling": "present_ownership_unconfirmed",
                }
            raise AppError(AMBIGUOUS) from None
        try:
            entries = self.calendar_read(client, day, day)
        except AppError:
            return {"scheduled": True, "verified": False, "scheduling": AMBIGUOUS}
        matches = [
            entry
            for entry in entries
            if entry["workout_id"] == workout_id and entry["occurrence_id"]
        ]
        if len(matches) != 1:
            return {"scheduled": True, "verified": False, "scheduling": AMBIGUOUS}
        occurrence = matches[0]
        returned_id = (
            positive_id(response.get("workoutScheduleId") or response.get("scheduleId"))
            if isinstance(response, dict)
            else None
        )
        if returned_id is not None and returned_id != occurrence["occurrence_id"]:
            return {"scheduled": True, "verified": False, "scheduling": AMBIGUOUS}
        self.save_occurrence(occurrence["occurrence_id"], owned, day, request_id, entry)
        self.write(
            "UPDATE workout_calendar_attempts SET state='verified' WHERE workout_id=? AND day=?",
            workout_id,
            day,
        )
        return {
            "scheduled": True,
            "verified": True,
            **occurrence,
            "managed": True,
            "scheduling": "scheduled",
        }

    def save_occurrence(
        self,
        ident: int,
        owned: sqlite3.Row,
        day: str,
        request_id: str,
        entry: dict[str, Any] | None = None,
    ) -> None:
        definition = owned["definition"]
        if entry is not None:
            # Keep the actual Garmin title for matching recorded workouts.
            definition = compact(entry["workout"] | {"name": json.loads(definition)["name"]})
        self.write(
            """INSERT INTO workout_occurrences(id,local_id,workout_id,day,request_id,state,verified,definition,role,alternative_group)
                    VALUES (?,?,?,?,?, 'published', ?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET day=excluded.day,request_id=excluded.request_id,
                    state='published',verified=excluded.verified WHERE workout_occurrences.workout_id=excluded.workout_id""",
            ident,
            owned["local_id"],
            owned["garmin_id"],
            day,
            request_id,
            self.now(),
            definition,
            entry.get("role", "required") if entry else "required",
            entry.get("alternative_group") if entry else None,
        )

    def check_library_deletion(self, client, workout_id: int) -> None:
        today = self.today()
        start = today.isoformat()
        stop = (today + timedelta(days=89)).isoformat()
        with open_store(self.cfg.data) as store:
            occurrences = store.db.execute(
                """SELECT DISTINCT day FROM workout_occurrences WHERE workout_id=?
                   AND state='published' ORDER BY day DESC""",
                (workout_id,),
            ).fetchall()
            if occurrences and occurrences[0]["day"] >= start:
                raise AppError("workout_remove_occurrences_first")
            if store.db.execute(
                """SELECT 1 FROM workout_calendar_attempts
                   WHERE workout_id=? AND state='pending'""",
                (workout_id,),
            ).fetchone():
                raise AppError("workout_calendar_unresolved")
            for entry in occurrences:
                day = local_day(entry["day"])
                if any(
                    item["workout_id"] == workout_id
                    and item["status"] not in {"cancelled", "completed", "partially_completed"}
                    for item in compare_period(store, self.zone, day, day, self.clock())
                ):
                    raise AppError("workout_calendar_unresolved")
        observed = reconciliation_status(self, include_calendar=True)
        if any(
            item["workout_id"] == workout_id
            and item["kind"]
            in {"duplicate_calendar_occurrence", "different_workout", "moved_externally"}
            for item in observed.get("discrepancies", ())
        ):
            raise AppError("workout_calendar_unresolved")
        if any(
            item["workout_id"] == workout_id for item in self.calendar_read(client, start, stop)
        ) or any(
            item["workout_id"] == workout_id and item["date"] > stop
            for item in observed["calendar"]
        ):
            raise AppError("workout_remove_occurrences_first")

    def delete_workout_definition(self, client, workout_id: int, expected: str) -> dict[str, Any]:
        try:
            self.assert_owned(client, workout_id, expected)
        except AppError as exc:
            if exc.status != 404:
                raise
            already_absent = True
        else:
            already_absent = False
        self.check_library_deletion(client, workout_id)
        if not already_absent:
            try:
                self.execute(lambda: client.delete_workout(workout_id))
            except AppError as exc:
                if exc.status not in {0, 404}:
                    raise
            try:
                self.remote(client, workout_id)
            except AppError as exc:
                if exc.status != 404:
                    raise
            else:
                raise AppError(AMBIGUOUS)
        self.write(
            "UPDATE workout_library SET state='deleted',updated=? WHERE garmin_id=?",
            self.now(),
            workout_id,
        )
        self.success("publication")
        return {
            "status": "succeeded",
            "verified": True,
            "workout_id": workout_id,
            "occurrence_id": None,
            "date": None,
        }

    def modify(
        self, client, operation: str, body: dict[str, Any], request_id: str
    ) -> dict[str, Any]:
        ident = body["workout_id"]
        if operation == "delete":
            return self.delete_workout_definition(client, ident, body["previous_fingerprint"])
        if operation == "unschedule":
            day_to_remove = local_day(body["original_date"])
            with open_store(self.cfg.data) as store:
                occurrence = next(
                    (
                        entry
                        for entry in compare_period(
                            store, self.zone, day_to_remove, day_to_remove, self.clock()
                        )
                        if entry["occurrence_id"] == body["occurrence_id"]
                    ),
                    None,
                )
            if occurrence is None or occurrence["status"] in {
                "cancelled",
                "completed",
                "partially_completed",
            }:
                raise AppError("workout_occurrence_not_removable")
        owned, item, original_payload = self.verified_workout(
            client, ident, body["previous_fingerprint"]
        )
        day = body["date"]
        if operation == "schedule":
            distance = self.backfill_distance(
                client, ident, item, original_payload, owned["marker"]
            )
            outcome = self.schedule(client, owned, day, request_id)
            return {
                "status": "succeeded" if outcome["verified"] else "partial",
                **outcome,
                **distance,
            }
        distance = {}
        if operation == "update":
            raw = body["workout"]
            if raw["sport_type"] != json.loads(owned["definition"])["sport_type"]:
                raise AppError("workout_sport_change_requires_replacement")
            key = fingerprint(raw)
            if self.rows(
                "SELECT 1 FROM workout_library WHERE fingerprint=? AND (garmin_id IS NULL OR garmin_id!=?) AND state!='deleted'",
                key,
                ident,
            ):
                raise AppError("workout_duplicate_conflict")
            payload = self.execute(
                lambda: garmin_payload(parse_model(StructuredWorkout, raw), owned["marker"])
            )
            try:
                self.execute(lambda: client.update_workout(ident, payload))
            except AppError as exc:
                if exc.status:
                    raise
            updated = self.remote(client, ident)
            if not self.verified(updated, payload, owned["marker"]):
                raise AppError(AMBIGUOUS)
            distance = distance_readback(updated, payload)
            self.write(
                "UPDATE workout_library SET definition=?,fingerprint=?,updated=? WHERE garmin_id=?",
                compact(raw),
                key,
                self.now(),
                ident,
            )
        else:
            occurrence = body["occurrence_id"]
            original = body["original_date"]
            entries = self.calendar_read(client, original, original)
            if not any(
                row["occurrence_id"] == occurrence and row["workout_id"] == ident and row["managed"]
                for row in entries
            ):
                raise AppError("workout_occurrence_changed")
            if operation == "reschedule":
                if day == original:
                    return {
                        "status": "succeeded",
                        "verified": True,
                        "workout_id": ident,
                        "occurrence_id": occurrence,
                        "date": day,
                    }
                if self.calendar_read(client, day, day):
                    raise AppError("workout_calendar_conflict")
                self.require_available(day, scheduled_sessions=self.local_count(day))
                try:
                    self.execute(lambda: client.reschedule_workout(occurrence, day))
                except AppError as exc:
                    if exc.status:
                        raise
                after = self.calendar_read(client, day, day)
                if not any(
                    row["occurrence_id"] == occurrence and row["workout_id"] == ident
                    for row in after
                ):
                    raise AppError(AMBIGUOUS)
                self.save_occurrence(occurrence, owned, day, request_id)
            else:
                try:
                    self.execute(lambda: client.unschedule_workout(occurrence))
                except AppError as exc:
                    if exc.status not in {0, 404}:
                        raise
                if any(
                    row["occurrence_id"] == occurrence
                    for row in self.calendar_read(client, original, original)
                ):
                    raise AppError(AMBIGUOUS)
                self.write(
                    "UPDATE workout_occurrences SET state='cancelled',verified=? WHERE id=?",
                    self.now(),
                    occurrence,
                )
        self.success("publication")
        return {
            "status": "succeeded",
            "verified": True,
            "workout_id": ident,
            "occurrence_id": body["occurrence_id"],
            "date": day,
            **distance,
        }

    def replace_on_day(
        self, client, body: dict[str, Any], request_id: str, source: str
    ) -> dict[str, Any]:
        day, old_id, old_workout = body["date"], body["occurrence_id"], body["workout_id"]
        rows = self.rows(
            "SELECT day,state FROM workout_occurrences WHERE id=? AND workout_id=?",
            old_id,
            old_workout,
        )
        if not rows or rows[0]["day"] != day:
            raise AppError("workout_occurrence_changed")
        workout = parse_model(StructuredWorkout, body["workout"])
        entries = self.calendar_read(client, day, day)
        known = self.reusable_workout(
            workout, preferred_ids={entry["workout_id"] for entry in entries if entry["managed"]}
        )
        new_workout = known["garmin_id"] if known else None
        original = [entry for entry in entries if entry["occurrence_id"] == old_id]
        replacement = [
            entry
            for entry in entries
            if entry["workout_id"] == new_workout and new_workout is not None
        ]
        if (
            len(original) > 1
            or len(replacement) > 1
            or any(
                not entry["managed"] or (entry not in original and entry not in replacement)
                for entry in entries
            )
        ):
            raise AppError("workout_calendar_conflict")
        if original and (
            original[0]["workout_id"] != old_workout or rows[0]["state"] != "published"
        ):
            raise AppError("workout_occurrence_changed")
        if not original and not replacement:
            raise AppError("workout_occurrence_changed")
        if not original and replacement:
            ident = replacement[0]["workout_id"]
            owned, item, payload = self.verified_workout(client, ident)
            distance = self.backfill_distance(client, ident, item, payload, owned["marker"])
            self.write(
                "UPDATE workout_occurrences SET state='cancelled',verified=? WHERE id=?",
                self.now(),
                old_id,
            )
            return {
                "status": "succeeded",
                **replacement[0],
                "previous_occurrence_id": old_id,
                "replacement": "already_replaced",
                **distance,
            }
        old, item, payload = self.verified_workout(client, old_workout)
        if old_workout == new_workout:
            distance = self.backfill_distance(client, old_workout, item, payload, old["marker"])
            return {
                "status": "succeeded",
                **original[0],
                "previous_occurrence_id": old_id,
                "replacement": "unchanged",
                **distance,
            }

        result: dict[str, Any] = {
            "date": day,
            "name": body["workout"]["name"],
            "previous_occurrence_id": old_id,
        }
        try:
            ident, created, distance = self.create(client, workout, source, known)
            result.update(
                workout_id=ident,
                creation=created,
                creation_verified=created != "unverified",
                **distance,
            )
            if created == "unverified":
                raise AppError("workout_verification_incomplete")
            scheduled = self.schedule(
                client,
                self.owned(ident),
                day,
                request_id,
                replace_occurrence=old_id,
                entry=body,
            )
            result.update(scheduled)
            result["calendar_verified"] = scheduled["verified"]
            if not scheduled["verified"] or not scheduled.get("managed"):
                raise AppError("workout_replacement_verification_incomplete")
            self.modify(
                client,
                "unschedule",
                {
                    "workout_id": old_workout,
                    "occurrence_id": old_id,
                    "date": None,
                    "original_date": day,
                    "previous_fingerprint": old["fingerprint"],
                },
                request_id,
            )
            return {**result, "status": "succeeded", "replacement": "replaced"}
        except AppError as exc:
            status = "partial" if result.get("workout_id") or exc.code == AMBIGUOUS else "failed"
            return {**result, "status": status, "error": exc.code, "replacement": "not_confirmed"}

    def replace_with_local(self, client, body: dict[str, Any], request_id: str) -> dict[str, Any]:
        old_id, day = body["occurrence_id"], body["date"]
        rows = self.rows("SELECT state,day,workout_id FROM workout_occurrences WHERE id=?", old_id)
        if not rows or rows[0]["day"] != day or rows[0]["workout_id"] != body["workout_id"]:
            raise AppError("workout_occurrence_changed")
        entry = {**body, "replacing_occurrence": old_id}
        pending = self.local_workout_match(entry)
        observed = self.calendar_read(client, day, day)
        original = [item for item in observed if item["occurrence_id"] == old_id]
        if not original and (not pending or pending["state"] != "planned"):
            raise AppError("workout_occurrence_changed")
        if original and (
            len(original) != 1
            or not original[0]["managed"]
            or original[0]["workout_id"] != body["workout_id"]
        ):
            raise AppError("workout_occurrence_changed")
        if original:
            self.assert_owned(client, body["workout_id"])
        local_id = self.save_local_workout(entry, request_id)
        result = {
            "previous_occurrence_id": old_id,
            "local_id": local_id,
            "date": day,
            "replacement": "local_only",
            "publication": "unsupported",
            "status": "partial",
        }
        if original:
            try:
                self.execute(lambda: client.unschedule_workout(old_id))
                if any(
                    item["occurrence_id"] == old_id for item in self.calendar_read(client, day, day)
                ):
                    return {**result, "error": AMBIGUOUS}
            except AppError as error:
                return {**result, "error": error.code}
        self.write(
            "UPDATE workout_occurrences SET state='cancelled',verified=? WHERE id=?",
            self.now(),
            old_id,
        )
        return {**result, "status": "succeeded", "original_removed": True}

    def apply(
        self,
        client,
        operation: str,
        body: dict[str, Any],
        request_id: str,
        source: str,
        *,
        blocked: str | None = None,
    ) -> dict[str, Any]:
        if operation == "replace":
            if body.get("local_substitution"):
                return self.replace_with_local(client, body, request_id)
            return self.replace_on_day(client, body, request_id, source)
        if operation not in {"create", "create_schedule", "plan"}:
            return self.modify(client, operation, body, request_id)
        results = []
        entries = body["entries"] if operation == "plan" else [body]
        for entry in entries:
            date_value = entry["date"]
            result: dict[str, Any] = {"date": date_value, "name": entry["workout"]["name"]}
            try:
                workout = parse_model(StructuredWorkout, entry["workout"])
                sport = workout.sport_type
                supported = sport in GARMIN_WORKOUT_SPORTS
                if entry.get("alternative_group") and entry.get("selected") and date_value:
                    selected = self.rows(
                        """SELECT definition FROM workout_occurrences WHERE day=?
                           AND alternative_group=? AND state='published'
                           UNION ALL SELECT definition FROM local_training_sessions WHERE day=?
                           AND alternative_group=? AND state='planned'""",
                        date_value,
                        entry["alternative_group"],
                        date_value,
                        entry["alternative_group"],
                    )
                    key = workout_reuse_key(workout)
                    alternatives = (json.loads(row["definition"]) for row in selected)
                    if any(
                        workout_reuse_key(parse_model(StructuredWorkout, saved)) != key
                        if supported
                        else saved != entry["workout"]
                        for saved in alternatives
                    ):
                        raise AppError("workout_alternative_already_selected")
                if not supported or entry.get("selected") is False:
                    result.update(
                        local_id=self.save_local_workout(entry, request_id),
                        status="succeeded",
                        sport=sport,
                        role=entry.get("role", "required"),
                        publication="not_requested" if supported else "unsupported",
                        planning="choice" if entry.get("selected") is False else "local_only",
                    )
                    results.append(result)
                    continue
                if blocked:
                    raise AppError(blocked)
                additional = entry.get("additional", False)
                occupied = self.calendar_read(client, date_value, date_value) if date_value else []
                known = self.reusable_workout(
                    workout,
                    preferred_ids={
                        item["workout_id"] for item in occupied if item["workout_id"] is not None
                    },
                )
                if date_value:
                    already_present = known and any(
                        item["workout_id"] == known["garmin_id"] for item in occupied
                    )
                    if occupied and not (
                        additional
                        and all(item["managed"] for item in occupied)
                        or len(occupied) == 1
                        and already_present
                    ):
                        raise AppError("workout_calendar_conflict")
                    if not already_present:
                        self.require_available(
                            date_value,
                            scheduled_sessions=len(occupied) + self.local_count(date_value),
                        )
                ident, created, distance = self.create(client, workout, source, known)
                result.update(
                    workout_id=ident,
                    creation=created,
                    verified=created != "unverified",
                    creation_verified=created != "unverified",
                    **distance,
                )
                if created == "unverified":
                    raise AppError("workout_verification_incomplete")
                if date_value:
                    scheduled = self.schedule(
                        client,
                        self.owned(ident),
                        date_value,
                        request_id,
                        additional=additional,
                        entry=entry,
                    )
                    result.update(scheduled)
                    result["calendar_verified"] = scheduled["verified"]
                    if not scheduled["verified"]:
                        raise AppError("workout_calendar_verification_incomplete")
                result["status"] = "succeeded"
            except AppError as exc:
                result.update(
                    status="partial"
                    if result.get("workout_id") or exc.code == AMBIGUOUS
                    else "failed",
                    error=exc.code,
                )
                if exc.status in {401, 429}:
                    blocked = exc.code
            results.append(result)
        if operation != "plan":
            return results[0]
        status = (
            "succeeded"
            if all(item["status"] == "succeeded" for item in results)
            else ("failed" if all(item["status"] == "failed" for item in results) else "partial")
        )
        return {
            "status": status,
            "name": body["name"],
            "entries": results,
            "rest_days": body["rest_days"],
            "other_sessions": body.get("other_sessions", []),
        }
