from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from secrets import token_hex
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field, model_validator

from .config import AppError
from .planner_preferences import PlanningPreferences, ShortNote
from .store import open_store
from .workout_model import Day, GarminId, Model, local_day, parse_model

if TYPE_CHECKING:
    from .workout_service import WorkoutManager

Status = Literal["draft", "active", "paused", "completed", "archived", "cancelled"]
TRANSITIONS = {
    "draft": {"active", "archived", "cancelled"},
    "active": {"paused", "completed", "cancelled"},
    "paused": {"active", "completed", "cancelled", "archived"},
    "completed": {"archived"},
    "archived": set(),
    "cancelled": {"archived"},
}


class WeekObjective(Model):
    objective: ShortNote = ""
    notes: ShortNote = ""
    running_distance_km: Annotated[float, Field(gt=0, le=500)] | None = None
    total_minutes: Annotated[int, Field(gt=0, le=10080)] | None = None
    rowing_minutes: Annotated[int, Field(ge=0, le=10080)] | None = None
    cycling_minutes: Annotated[int, Field(ge=0, le=10080)] | None = None
    key_workouts: ShortNote = ""


class Strategy(Model):
    name: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    start_date: Day | None = None
    end_date: Day | None = None
    description: ShortNote | None = None
    objective: ShortNote | None = None
    focus: ShortNote | None = None
    notes: ShortNote | None = None
    event_ids: Annotated[list[GarminId], Field(max_length=12)] | None = None
    primary_event_id: GarminId | None = None
    overrides: PlanningPreferences | None = None
    target_total_minutes: Annotated[int, Field(gt=0, le=10080)] | None = None
    weeks: Annotated[dict[Day, WeekObjective | None], Field(max_length=105)] | None = None

    @model_validator(mode="after")
    def valid_dates(self):
        start = local_day(self.start_date) if self.start_date else None
        end = local_day(self.end_date) if self.end_date else None
        if start and end and not 0 <= (end - start).days <= 730:
            raise ValueError("A training plan spans at most 731 days")
        if self.weeks:
            for value in self.weeks:
                day = local_day(value)
                if day.weekday() or start and day + timedelta(days=6) < start or end and day > end:
                    raise ValueError(
                        "Weekly objectives use the Monday of a calendar week within the plan"
                    )
        return self


def iso_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat()


def plan_week(plan: dict[str, Any], when: date) -> dict[str, Any] | None:
    if not plan["start_date"] <= when.isoformat() <= plan["end_date"]:
        return None
    first = date.fromisoformat(plan["start_date"])
    monday = when - timedelta(days=when.weekday())
    first_monday = first - timedelta(days=first.weekday())
    return {
        "number": (monday - first_monday).days // 7 + 1,
        "calendar_week": monday.isocalendar().week,
        "week_start": monday.isoformat(),
        "week_end": (monday + timedelta(days=6)).isoformat(),
        **plan.get("weeks", {}).get(monday.isoformat(), {}),
    }


def strategies(service: WorkoutManager, identifier: str | None = None) -> dict[str, Any]:
    service.enabled()
    active = service.rows("SELECT * FROM training_strategies WHERE status='active'")
    if identifier is None:
        rows = service.rows(
            "SELECT id,status,definition,revision,created,updated FROM training_strategies ORDER BY updated DESC LIMIT 25"
        )
        return {
            "active_plan": strategy_row(active[0], service.today()) if active else None,
            "plans": [strategy_row(row, service.today(), brief=True) for row in rows],
        }
    rows = service.rows("SELECT * FROM training_strategies WHERE id=?", identifier)
    if not rows:
        raise AppError("training_plan_not_found")
    revisions = service.rows(
        "SELECT revision,changed,source,reason,status FROM training_strategy_revisions WHERE plan_id=? ORDER BY revision DESC LIMIT 20",
        identifier,
    )
    requests = service.rows(
        """SELECT id,state,created,operation FROM workout_requests WHERE json_extract(body,'$.strategy_id')=?
           AND state NOT IN ('pending','expired') ORDER BY created DESC LIMIT 20""",
        identifier,
    )
    workouts = service.rows(
        """SELECT id, day, role, state, definition, 'garmin' AS source FROM workout_occurrences WHERE strategy_id=?
           UNION ALL SELECT id, day, role, state, definition, 'local' FROM local_training_sessions WHERE strategy_id=?
           ORDER BY day DESC LIMIT 40""",
        identifier,
        identifier,
    )
    return {
        "plan": strategy_row(rows[0], service.today()),
        "revisions": [dict(row) | {"changed": iso_timestamp(row["changed"])} for row in revisions],
        "publication_operations": [
            dict(row) | {"created": iso_timestamp(row["created"])} for row in requests
        ],
        "linked_workouts": [
            {
                "id": row["id"],
                "date": row["day"],
                "name": definition["name"],
                "sport": definition["sport_type"],
                "role": row["role"],
                "status": row["state"],
                "source": row["source"],
            }
            for row in workouts
            if (definition := json.loads(row["definition"]))
        ],
    }


def strategy_row(row: Any, today: date, *, brief: bool = False) -> dict[str, Any]:
    definition = json.loads(row["definition"])
    fields = (
        {key: definition[key] for key in ("name", "start_date", "end_date")}
        if brief
        else definition
    )
    return {
        **fields,
        "id": row["id"],
        "status": row["status"],
        "revision": row["revision"],
        "created_at": iso_timestamp(row["created"]),
        "updated_at": iso_timestamp(row["updated"]),
        "current_week": plan_week(definition, today),
    }


def save_strategy(
    service: WorkoutManager,
    patch: Strategy,
    *,
    identifier: str | None = None,
    status: Status | None = None,
    expected_revision: int | None = None,
    reason: str = "",
    source: str = "mcp",
) -> dict[str, Any]:
    service.enabled()
    changes = patch.model_dump(mode="json", exclude_unset=True)
    now = service.now()
    with open_store(service.cfg.data, write=True) as store, store.db:
        store.db.execute("BEGIN IMMEDIATE")
        if identifier is None:
            if status not in {None, "draft"}:
                raise AppError("training_plan_start_as_draft")
            identifier = token_hex(16)
            old_json, old_status, revision, created = "{}", "draft", 1, now
        else:
            old = store.db.execute(
                "SELECT * FROM training_strategies WHERE id=?", (identifier,)
            ).fetchone()
            if old is None:
                raise AppError("training_plan_not_found")
            if expected_revision is not None and old["revision"] != expected_revision:
                raise AppError("training_plan_revision_conflict")
            old_json, old_status, revision, created = (
                old["definition"],
                old["status"],
                old["revision"] + 1,
                old["created"],
            )
        new_status = status or old_status
        if new_status != old_status and new_status not in TRANSITIONS[old_status]:
            raise AppError("invalid_training_plan_transition")
        if (
            new_status == "active"
            and store.db.execute(
                "SELECT 1 FROM training_strategies WHERE status='active' AND id!=?", (identifier,)
            ).fetchone()
        ):
            raise AppError("training_plan_already_active")
        raw = store.db.execute(
            "SELECT json_patch(?,?)", (old_json, json.dumps(changes))
        ).fetchone()[0]
        definition = parse_model(Strategy, json.loads(raw))
        if not (definition.name and definition.start_date and definition.end_date):
            raise AppError("training_plan_name_and_dates_required")
        if raw != old_json or new_status != old_status:
            store.db.execute(
                """INSERT INTO training_strategies VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                   status=excluded.status,definition=excluded.definition,revision=excluded.revision,updated=excluded.updated""",
                (identifier, new_status, raw, revision, created, now),
            )
            store.db.execute(
                "INSERT INTO training_strategy_revisions VALUES (?,?,?,?,?,?,?)",
                (identifier, revision, now, source, reason[:400], new_status, raw),
            )
    return strategies(service, identifier)
