from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from secrets import token_hex
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppError, Config
from .store import open_store
from .util import compact, process_lock, utcnow
from .workout_completion import compare_period
from .workout_model import (
    RunningWorkout,
    TrainingPlan,
    WeeklyTrainingRoutine,
    fingerprint,
    garmin_payload,
    local_day,
    parse_model,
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
            "weekly_running_sessions": self.cfg.athlete.weekly_runs,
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
                weekly_running_sessions=self.cfg.athlete.weekly_runs,
                training_phase=self.cfg.athlete.phase,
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
                entries = compare_period(store, self.zone, first, last, self.clock())
        return {"source": "local", "workouts": entries, "timezone": self.zone.key}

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

    def owned(self, workout_id: int) -> sqlite3.Row:
        rows = self.rows(
            "SELECT * FROM workout_library WHERE garmin_id=? AND state='verified'", workout_id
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

    def preview(self, workout: RunningWorkout, source: str) -> dict[str, Any]:
        self.enabled()
        definition = workout.definition()
        existing = self.rows(
            "SELECT garmin_id FROM workout_library WHERE fingerprint=? AND state!='deleted'",
            fingerprint(definition),
        )
        day = workout.scheduled_date
        conflicts, warnings = self.preview_calendar(day, day) if day else ([], [])
        advice = {
            "duplicate_candidates": [row["garmin_id"] for row in existing if row["garmin_id"]],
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
            duplicate = self.rows(
                "SELECT garmin_id FROM workout_library WHERE fingerprint=? AND state='verified'",
                fingerprint(definition),
            )
            entries.append(
                {
                    "date": day,
                    "workout": definition,
                    "summary": summary,
                    "duplicate_candidates": [row["garmin_id"] for row in duplicate],
                }
            )
        body: dict[str, Any] = {
            "name": plan.name,
            "start_date": plan.start_date,
            "end_date": plan.end_date,
            "phase": plan.phase,
            "race_objective": plan.race_objective,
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
        workout: RunningWorkout | None = None,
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

    @staticmethod
    def confirmation(item: dict[str, Any]) -> str:
        if item["operation"] == "delete":
            return f"DELETE {item['body']['workout_id']}"
        if item["operation"] == "unschedule":
            return f"REMOVE {item['body']['occurrence_id']}"
        return "approve"

    def submit_workout(self, operation: str, workout: RunningWorkout) -> dict[str, Any]:
        day = workout.scheduled_date
        if operation == "create_schedule":
            day = day or self.today().isoformat()
        elif operation != "create" or day is not None:
            raise AppError("workout_invalid_operation")
        request = self.request(operation, {"workout": workout.definition(), "date": day}, "mcp")
        return self.publish(request["preview_id"], operation, direct_mcp=True)

    def submit_plan(self, plan: TrainingPlan) -> dict[str, Any]:
        request = self.preview_plan(plan, "mcp", check_calendar=False)
        return self.publish(request["preview_id"], "plan", direct_mcp=True)

    def submit_replacement(self, occurrence_id: int, workout: RunningWorkout) -> dict[str, Any]:
        self.enabled()
        occurrences = self.rows(
            "SELECT day,workout_id FROM workout_occurrences WHERE id=?", occurrence_id
        )
        if not occurrences:
            raise AppError("workout_occurrence_not_managed")
        day = occurrences[0]["day"]
        if workout.scheduled_date is not None and workout.scheduled_date != day:
            raise AppError("workout_replacement_date_mismatch")
        request = self.request(
            "replace",
            {
                "workout": workout.definition(),
                "date": day,
                "occurrence_id": occurrence_id,
                "workout_id": occurrences[0]["workout_id"],
            },
            "mcp",
        )
        return self.publish(request["preview_id"], "replace", direct_mcp=True)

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
            client = self.connect()
            self.write("UPDATE workout_requests SET state='in_progress' WHERE id=?", identifier)
            if expected == "plan":
                return self.plan_batch(client, item)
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
            return self.plan_batch(self.connect(), item)

    def plan_batch(self, client, item: dict[str, Any]) -> dict[str, Any]:
        body = item["body"]
        processed = (item["result"] or {}).get("entries", [])
        start = len(processed)
        subset = body | {"entries": body["entries"][start : start + PLAN_STEP_BATCH]}
        batch = self.apply(client, "plan", subset, item["id"], item["source"])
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
            and remote_workout(item)["sport"] == "running"
            and workout_structure(item) == workout_structure(payload)
        )

    def create(self, client, raw: dict[str, Any], source: str) -> tuple[int, str]:
        workout = parse_model(RunningWorkout, raw)
        key = fingerprint(raw)
        rows = self.rows(
            "SELECT * FROM workout_library WHERE fingerprint=? AND state!='deleted'", key
        )
        existing = rows[0] if rows else None
        local_id = existing["local_id"] if existing else token_hex(16)
        marker = existing["marker"] if existing else f"[GRA:{token_hex(12)}]"
        payload = self.execute(lambda: garmin_payload(workout, marker))
        ident = existing["garmin_id"] if existing else None
        creation = "reused" if existing else "created"
        if existing and ident is None:
            found = [
                remote_workout(item)["workout_id"]
                for item in self._remote_workouts(client, 0, 30, running=True)
                if str(item.get("description", "")).endswith(marker)
            ]
            if len(found) != 1:
                raise AppError(AMBIGUOUS)
            ident, creation = found[0], "reconciled"
        if not existing:
            self.write(
                "INSERT INTO workout_library VALUES (?,?,?,NULL,?,?,'creating',?,?)",
                local_id,
                key,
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
                    return self.create(client, raw, source)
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
                return ident, "unverified"
        except AppError:
            return ident, "unverified"
        self.write(
            "UPDATE workout_library SET garmin_id=?,state='verified',updated=? WHERE local_id=?",
            ident,
            self.now(),
            local_id,
        )
        self.success("publication")
        return ident, creation

    def assert_owned(self, client, workout_id: int, expected: str | None = None) -> sqlite3.Row:
        owned = self.owned(workout_id)
        item = self.remote(client, workout_id)
        if not str(item.get("description", "")).endswith(owned["marker"]):
            raise AppError("workout_ownership_changed")
        if expected is not None and expected != owned["fingerprint"]:
            raise AppError("workout_preview_stale")
        definition = parse_model(RunningWorkout, json.loads(owned["definition"]))
        payload = self.execute(lambda: garmin_payload(definition, owned["marker"]))
        if not self.verified(item, payload, owned["marker"]):
            raise AppError("workout_definition_changed_in_garmin")
        return owned

    def schedule(
        self,
        client,
        owned: sqlite3.Row,
        day: str,
        request_id: str,
        *,
        replace_occurrence: int | None = None,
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
            not entry["managed"] or entry["occurrence_id"] != replace_occurrence
            for entry in entries
        ):
            raise AppError("workout_calendar_conflict")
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
        self.save_occurrence(occurrence["occurrence_id"], owned, day, request_id)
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

    def save_occurrence(self, ident: int, owned: sqlite3.Row, day: str, request_id: str) -> None:
        self.write(
            """INSERT INTO workout_occurrences(id,local_id,workout_id,day,request_id,state,verified,definition)
                    VALUES (?,?,?,?,?, 'published', ?,?)
                    ON CONFLICT(id) DO UPDATE SET day=excluded.day,request_id=excluded.request_id,
                    state='published',verified=excluded.verified WHERE workout_occurrences.workout_id=excluded.workout_id""",
            ident,
            owned["local_id"],
            owned["garmin_id"],
            day,
            request_id,
            self.now(),
            owned["definition"],
        )

    def modify(
        self, client, operation: str, body: dict[str, Any], request_id: str
    ) -> dict[str, Any]:
        ident = body["workout_id"]
        owned = self.assert_owned(client, ident, body["previous_fingerprint"])
        day = body["date"]
        if operation == "schedule":
            outcome = self.schedule(client, owned, day, request_id)
            return {"status": "succeeded" if outcome["verified"] else "partial", **outcome}
        if operation == "update":
            raw = body["workout"]
            key = fingerprint(raw)
            if self.rows(
                "SELECT 1 FROM workout_library WHERE fingerprint=? AND (garmin_id IS NULL OR garmin_id!=?) AND state!='deleted'",
                key,
                ident,
            ):
                raise AppError("workout_duplicate_conflict")
            payload = self.execute(
                lambda: garmin_payload(parse_model(RunningWorkout, raw), owned["marker"])
            )
            try:
                self.execute(lambda: client.update_workout(ident, payload))
            except AppError as exc:
                if exc.status:
                    raise
            updated = self.remote(client, ident)
            if not self.verified(updated, payload, owned["marker"]):
                raise AppError(AMBIGUOUS)
            self.write(
                "UPDATE workout_library SET definition=?,fingerprint=?,updated=? WHERE garmin_id=?",
                compact(raw),
                key,
                self.now(),
                ident,
            )
        elif operation == "delete":
            if self.rows(
                "SELECT 1 FROM workout_occurrences WHERE workout_id=? AND state='published'", ident
            ):
                raise AppError("workout_remove_occurrences_first")
            today = self.today()
            if any(
                row["workout_id"] == ident
                for row in self.calendar_read(
                    client, today.isoformat(), (today + timedelta(days=89)).isoformat()
                )
            ):
                raise AppError("workout_remove_occurrences_first")
            try:
                self.execute(lambda: client.delete_workout(ident))
            except AppError as exc:
                if exc.status not in {0, 404}:
                    raise
            try:
                self.remote(client, ident)
            except AppError as exc:
                if exc.status != 404:
                    raise
            else:
                raise AppError(AMBIGUOUS)
            self.write(
                "UPDATE workout_library SET state='deleted',updated=? WHERE garmin_id=?",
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
        known = self.rows(
            "SELECT garmin_id FROM workout_library WHERE fingerprint=? AND state='verified'",
            fingerprint(body["workout"]),
        )
        new_workout = known[0]["garmin_id"] if known else None
        entries = self.calendar_read(client, day, day)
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
            self.assert_owned(client, replacement[0]["workout_id"])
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
            }
        old = self.assert_owned(client, old_workout)
        if old_workout == new_workout:
            return {
                "status": "succeeded",
                **original[0],
                "previous_occurrence_id": old_id,
                "replacement": "unchanged",
            }

        result: dict[str, Any] = {
            "date": day,
            "name": body["workout"]["name"],
            "previous_occurrence_id": old_id,
        }
        try:
            ident, created = self.create(client, body["workout"], source)
            result.update(
                workout_id=ident, creation=created, creation_verified=created != "unverified"
            )
            if created == "unverified":
                raise AppError("workout_verification_incomplete")
            scheduled = self.schedule(
                client, self.owned(ident), day, request_id, replace_occurrence=old_id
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

    def apply(
        self, client, operation: str, body: dict[str, Any], request_id: str, source: str
    ) -> dict[str, Any]:
        if operation == "replace":
            return self.replace_on_day(client, body, request_id, source)
        if operation not in {"create", "create_schedule", "plan"}:
            return self.modify(client, operation, body, request_id)
        results = []
        entries = body["entries"] if operation == "plan" else [body]
        blocked: str | None = None
        for entry in entries:
            date_value = entry["date"]
            result: dict[str, Any] = {"date": date_value, "name": entry["workout"]["name"]}
            try:
                if blocked:
                    raise AppError(blocked)
                if date_value:
                    occupied = self.calendar_read(client, date_value, date_value)
                    known = self.rows(
                        "SELECT garmin_id FROM workout_library WHERE fingerprint=? AND state!='deleted'",
                        fingerprint(entry["workout"]),
                    )
                    if occupied and (
                        len(occupied) != 1
                        or not known
                        or occupied[0]["workout_id"] != known[0]["garmin_id"]
                    ):
                        raise AppError("workout_calendar_conflict")
                ident, created = self.create(client, entry["workout"], source)
                result.update(
                    workout_id=ident,
                    creation=created,
                    verified=created != "unverified",
                    creation_verified=created != "unverified",
                )
                if created == "unverified":
                    raise AppError("workout_verification_incomplete")
                if date_value:
                    scheduled = self.schedule(client, self.owned(ident), date_value, request_id)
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
