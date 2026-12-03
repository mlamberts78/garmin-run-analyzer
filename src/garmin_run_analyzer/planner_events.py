from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from .config import AppError
from .store import open_store
from .util import compact
from .workout_model import local_day
from .workout_service import positive_id, safe_string

if TYPE_CHECKING:
    from .workout_service import WorkoutManager

DISTANCE_UNITS = {"meter": 1, "kilometer": 1000, "mile": 1609.344, "yard": 0.9144}
TIME_UNITS = {"second": 1, "minute": 60, "hour": 3600}


def positive_number(value: object, maximum: float) -> float | None:
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= maximum
        else None
    )


def unit_target(
    raw: object, units: dict[str, float] | dict[str, int], maximum: float
) -> float | None:
    if not isinstance(raw, dict):
        return None
    unit = safe_string(raw.get("unit"), 24).lower()
    multiplier = units.get(unit.removesuffix("s"))
    value = positive_number(raw.get("value"), maximum)
    return (
        value * multiplier
        if multiplier is not None and value is not None and value * multiplier <= maximum
        else None
    )


def normalize_event(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise AppError("garmin_event_invalid_response")
    if isinstance(raw.get("event"), dict):
        raw = raw["event"]
    identifier = positive_id(raw.get("eventId") or raw.get("id"))
    day = raw.get("eventDate") or raw.get("date") or raw.get("startDate")
    name = safe_string(raw.get("eventName") or raw.get("name"), 120)
    if identifier is None or not isinstance(day, str) or not name:
        raise AppError("garmin_event_invalid_response")
    day = local_day(day[:10]).isoformat()
    kind = raw.get("eventType")
    if isinstance(kind, dict):
        kind = kind.get("typeKey") or kind.get("eventTypeKey") or kind.get("key")
    sport = raw.get("sportType") or raw.get("activityType") or kind
    if isinstance(sport, dict):
        sport = sport.get("sportTypeKey") or sport.get("typeKey") or sport.get("key")
    sport_name = safe_string(sport, 60).lower().replace(" ", "_")
    normalized_sport = next(
        (
            sport
            for prefix, sport in (("run", "running"), ("cycl", "cycling"), ("row", "rowing"))
            if sport_name.startswith(prefix)
        ),
        None,
    )
    distance = positive_number(raw.get("distanceInMeters") or raw.get("distanceMeters"), 10_000_000)
    if distance is None:
        distance = unit_target(
            raw.get("completionTarget") or raw.get("distance"), DISTANCE_UNITS, 10_000_000
        )
    target_time = positive_number(
        raw.get("goalTimeSeconds")
        or raw.get("goalTimeInSeconds")
        or raw.get("targetTimeInSeconds"),
        604_800,
    )
    customization = raw.get("eventCustomization")
    if target_time is None and isinstance(customization, dict):
        target_time = unit_target(customization.get("customGoal"), TIME_UNITS, 604_800)
    clock = raw.get("eventTimeLocal")
    clock = clock if isinstance(clock, dict) else {}
    start_time_raw = clock.get("startTimeHhMm") or raw.get("startTime") or raw.get("eventStartTime")
    local_start = None
    if isinstance(start_time_raw, str):
        try:
            local_start = time.fromisoformat(start_time_raw).isoformat()
        except ValueError:
            pass
    location = raw.get("location") or raw.get("eventLocation")
    if isinstance(location, dict):
        location = location.get("name") or location.get("city")
    state = safe_string(raw.get("eventStatus") or raw.get("status"), 40).lower()
    return {
        "event_id": identifier,
        "name": name,
        "date": day,
        "start_local_time": local_start,
        "timezone": safe_string(
            clock.get("timeZoneId") or raw.get("timeZoneId") or raw.get("timezone"), 80
        )
        or None,
        "sport": normalized_sport,
        "type": safe_string(kind, 60) or None,
        "distance_m": round(distance, 3) if distance else None,
        "target_time_s": target_time,
        "target_pace_s_per_km": round(target_time * 1000 / distance, 2)
        if target_time and distance and normalized_sport == "running"
        else None,
        "target_speed_mps": round(distance / target_time, 3) if target_time and distance else None,
        "location": safe_string(location, 120) or None,
        "garmin_status": state or None,
        "race": raw["race"] if isinstance(raw.get("race"), bool) else None,
        "source": "garmin_connect",
    }


def refresh_events(service: WorkoutManager) -> None:
    first = service.today() - timedelta(days=30)
    last = service.today() + timedelta(days=service.cfg.workouts.event_days)
    with service.exclusive():
        service.meta("event_attempt", str(service.now()))
        try:
            client = service.connect()
            found = {}
            # The pinned SDK takes a date range without a page cursor. Split large responses
            # so a possible limit never turns into a false deletion.
            windows = []
            start = first
            while start <= last:
                stop = min(start + timedelta(days=89), last)
                windows.append((start, stop))
                start = stop + timedelta(days=1)
            attempts = 0
            while windows:
                start, stop = windows.pop()
                attempts += 1
                if attempts > 24:
                    raise AppError("garmin_event_incomplete_response")
                raw = service.execute(
                    partial(client.get_calendar_events, start.isoformat(), stop.isoformat())
                )
                if not isinstance(raw, list):
                    raise AppError("garmin_event_invalid_response")
                if len(raw) >= 100:
                    if start == stop:
                        raise AppError("garmin_event_incomplete_response")
                    midpoint = start + (stop - start) // 2
                    windows.extend([(start, midpoint), (midpoint + timedelta(days=1), stop)])
                    continue
                for item in raw:
                    event = normalize_event(item)
                    if start.isoformat() <= event["date"] <= stop.isoformat():
                        found[event["event_id"]] = event
            primary_raw = service.execute(client.get_primary_event)
            primary = normalize_event(primary_raw) if primary_raw is not None else None
            if primary:
                found[primary["event_id"]] = primary
            removed = []
            missing = service.rows(
                "SELECT id FROM garmin_events WHERE state='observed' AND day BETWEEN ? AND ? ORDER BY day,id",
                first.isoformat(),
                last.isoformat(),
            )
            for identifier in [row["id"] for row in missing if row["id"] not in found][:12]:
                try:
                    raw = service.execute(partial(client.get_calendar_event, identifier))
                except AppError as error:
                    if error.status != 404:
                        raise
                    removed.append(identifier)
                else:
                    event = normalize_event(raw)
                    if event["event_id"] != identifier:
                        raise AppError("garmin_event_invalid_response")
                    found[identifier] = event
            now = service.now()
            with open_store(service.cfg.data, write=True) as store, store.db:
                store.db.executemany(
                    """INSERT INTO garmin_events VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                       day=excluded.day,state=excluded.state,observed=excluded.observed,definition=excluded.definition""",
                    [
                        (identifier, item["date"], "observed", now, compact(item))
                        for identifier, item in found.items()
                    ],
                )
                store.db.executemany(
                    "UPDATE garmin_events SET state='removed',observed=? WHERE id=?",
                    [(now, identifier) for identifier in removed],
                )
                store.set_meta(
                    "workouts_event_snapshot",
                    compact(
                        {
                            "checked_at": now,
                            "start_date": first.isoformat(),
                            "end_date": last.isoformat(),
                            "primary_event_id": primary["event_id"] if primary else None,
                        }
                    ),
                )
                store.db.execute("DELETE FROM meta WHERE key='workouts_event_error'")
        except AppError as error:
            service.meta("event_error", error.code)
            raise


def observed_event(row: Any, today: date, checked: float, stale: bool) -> dict[str, Any]:
    event = json.loads(row["definition"])
    days = (date.fromisoformat(event["date"]) - today).days
    return {
        **event,
        "days_remaining": days,
        "weeks_remaining": math.floor(days / 7),
        "state": row["state"],
        "observed_at": datetime.fromtimestamp(row["observed"], UTC).isoformat(),
        "stale": stale or row["observed"] < checked,
    }


def event_context(
    service: WorkoutManager, *, limit: int = 12, event_id: int | None = None
) -> dict[str, Any]:
    snapshot = json.loads(service.meta("event_snapshot") or "{}")
    checked = snapshot.get("checked_at", 0)
    error = service.meta("event_error")
    stale = (
        not checked
        or bool(error)
        or service.now() - checked > service.cfg.workouts.event_refresh_s * 2
    )
    today = service.today()
    primary_id = snapshot.get("primary_event_id")
    primary = (
        service.rows("SELECT * FROM garmin_events WHERE id=?", primary_id) if primary_id else []
    )
    rows = service.rows(
        """SELECT * FROM garmin_events WHERE state='observed' AND day BETWEEN ? AND ?
           AND COALESCE(json_extract(definition,'$.garmin_status'),'') NOT IN ('cancelled','canceled')
           ORDER BY day,id LIMIT ?""",
        today.isoformat(),
        snapshot.get("end_date", today.isoformat()),
        limit + 1,
    )
    result = {
        "source": "garmin_connect",
        "status": "stale" if checked and stale else "fresh" if checked else "unavailable",
        "last_successful_sync": datetime.fromtimestamp(checked, UTC).isoformat()
        if checked
        else None,
        "window_start": snapshot.get("start_date"),
        "window_end": snapshot.get("end_date"),
        "error": error,
        "primary_event": observed_event(primary[0], today, checked, stale) if primary else None,
        "upcoming_events": [
            observed_event(row, today, checked, stale) | {"primary": row["id"] == primary_id}
            for row in rows[:limit]
        ],
        "truncated": len(rows) > limit,
    }
    if event_id is not None:
        detail = service.rows("SELECT * FROM garmin_events WHERE id=?", event_id)
        result["event"] = (
            observed_event(detail[0], today, checked, stale) | {"primary": event_id == primary_id}
            if detail
            else None
        )
    return result
