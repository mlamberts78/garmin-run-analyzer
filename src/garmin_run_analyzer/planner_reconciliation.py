from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from .config import AppError
from .store import open_store
from .util import compact, iso_timestamp
from .workout_model import local_day

if TYPE_CHECKING:
    from .workout_service import WorkoutManager


def reconcile(
    service: WorkoutManager, start: str | None = None, end: str | None = None
) -> dict[str, Any]:
    today = service.today()
    start = start or (today - timedelta(days=14)).isoformat()
    end = end or (today + timedelta(days=28)).isoformat()
    if not 0 <= (local_day(end) - local_day(start)).days < 90:
        raise AppError("invalid_workout_calendar_range")
    with service.exclusive():
        service.meta("reconcile_attempt", str(service.now()))
        try:
            client = service.connect()
            observed = service.calendar_read(client, start, end)
            by_id: dict[int, list[dict[str, Any]]] = {}
            for entry in observed:
                if entry["occurrence_id"]:
                    by_id.setdefault(entry["occurrence_id"], []).append(entry)
            local = service.rows(
                """SELECT o.id,o.day,o.workout_id FROM workout_occurrences o
                   JOIN workout_library l ON l.local_id=o.local_id
                   WHERE o.state='published' AND l.state!='deleted' AND o.day BETWEEN ? AND ?
                   ORDER BY o.day,o.id""",
                start,
                end,
            )
            discrepancies = []
            verified_workouts: set[int] = set()
            incomplete = False
            for row in local:
                matches = by_id.get(row["id"], [])
                state = None
                if len(matches) > 1:
                    state = "duplicate_calendar_occurrence"
                elif not matches:
                    state = "missing_from_observed_window"
                elif matches[0]["workout_id"] != row["workout_id"]:
                    state = "different_workout"
                elif matches[0]["date"] != row["day"]:
                    state = "moved_externally"
                if row["workout_id"] not in verified_workouts and len(verified_workouts) < 6:
                    verified_workouts.add(row["workout_id"])
                    try:
                        service.assert_owned(client, row["workout_id"])
                    except AppError as error:
                        if error.status in {401, 429}:
                            raise
                        if error.status == 404:
                            state = state or "missing_workout_definition"
                        elif error.code in {
                            "workout_definition_changed_in_garmin",
                            "workout_ownership_changed",
                        }:
                            state = state or error.code
                        else:
                            incomplete = True
                if state:
                    discrepancies.append(
                        {
                            "occurrence_id": row["id"],
                            "workout_id": row["workout_id"],
                            "intended_date": row["day"],
                            "observed_date": matches[0]["date"] if len(matches) == 1 else None,
                            "kind": state,
                        }
                    )
            snapshot = {
                "checked_at": service.now(),
                "start_date": start,
                "end_date": end,
                "observed": observed,
                "discrepancies": discrepancies,
                "template_checks": len(verified_workouts),
                "verification_incomplete": incomplete
                or len({row["workout_id"] for row in local}) > len(verified_workouts),
            }
            with open_store(service.cfg.data, write=True) as store, store.db:
                store.set_meta("workouts_reconcile_snapshot", compact(snapshot))
                store.db.execute("DELETE FROM meta WHERE key='workouts_reconcile_error'")
        except AppError as error:
            service.meta("reconcile_error", error.code)
            raise
    return reconciliation_status(service)


def reconciliation_status(
    service: WorkoutManager, *, include_calendar: bool = False
) -> dict[str, Any]:
    snapshot = json.loads(service.meta("reconcile_snapshot") or "{}")
    observed = snapshot.pop("observed", [])
    checked = snapshot.pop("checked_at", 0)
    attempted = float(service.meta("reconcile_attempt") or 0)
    error = service.meta("reconcile_error")
    operations = service.rows(
        """SELECT id,operation,state FROM workout_requests WHERE state='in_progress'
           OR (operation='replace' AND state='partial' AND json_extract(result,'$.replacement_retry_id') IS NULL)
           ORDER BY created DESC LIMIT 10""",
    )
    unverified = service.rows("SELECT count(*) FROM workout_library WHERE state='creating'")
    return {
        **snapshot,
        "status": "unavailable"
        if not checked
        else "stale"
        if error or service.now() - checked > service.cfg.workouts.event_refresh_s * 2
        else "observed",
        "last_attempt": iso_timestamp(attempted) if attempted else None,
        "last_successful_sync": iso_timestamp(checked) if checked else None,
        "error": error,
        "incomplete_operations": [dict(row) for row in operations],
        "unresolved_creations": unverified[0][0] if unverified else 0,
        **({"calendar": observed} if include_calendar else {}),
    }


def accept_calendar_change(
    service: WorkoutManager, occurrence_id: int, decision: str
) -> dict[str, Any]:
    if decision not in {"accept_move", "accept_cancellation"}:
        raise AppError("invalid_workout_calendar_resolution")
    with service.exclusive():
        rows = service.rows(
            "SELECT day,workout_id FROM workout_occurrences WHERE id=? AND state='published'",
            occurrence_id,
        )
        if not rows:
            raise AppError("workout_occurrence_not_managed")
        before = rows[0]["day"]
        client = service.connect()
        try:
            raw = service.execute(lambda: client.get_scheduled_workout_by_id(occurrence_id))
        except AppError as error:
            if decision != "accept_cancellation" or error.status != 404:
                raise
            day = None
        else:
            from .workout_service import calendar_entry

            entry = calendar_entry(raw)
            if (
                decision != "accept_move"
                or entry["occurrence_id"] != occurrence_id
                or entry["workout_id"] != rows[0]["workout_id"]
            ):
                raise AppError("workout_occurrence_changed")
            service.assert_owned(client, entry["workout_id"])
            day = entry["date"]
            if day == before:
                raise AppError("workout_occurrence_unchanged")
        with open_store(service.cfg.data, write=True) as store, store.db:
            store.db.execute(
                "UPDATE workout_occurrences SET day=?,state=?,verified=? WHERE id=?",
                (day or before, "published" if day else "cancelled", service.now(), occurrence_id),
            )
            store.db.execute(
                "INSERT INTO training_calendar_resolutions(occurrence_id,previous_day,observed_day,decision,changed) VALUES (?,?,?,?,?)",
                (occurrence_id, before, day, decision, service.now()),
            )
            snapshot = json.loads(store.meta("workouts_reconcile_snapshot") or "{}")
            if snapshot:
                snapshot["discrepancies"] = [
                    item
                    for item in snapshot["discrepancies"]
                    if item["occurrence_id"] != occurrence_id
                ]
                snapshot["observed"] = [
                    item | {"managed": True} if item["occurrence_id"] == occurrence_id else item
                    for item in snapshot["observed"]
                    if day or item["occurrence_id"] != occurrence_id
                ]
                store.set_meta("workouts_reconcile_snapshot", compact(snapshot))
    return {
        "status": "accepted_locally",
        "occurrence_id": occurrence_id,
        "previous_date": before,
        "date": day,
    }
