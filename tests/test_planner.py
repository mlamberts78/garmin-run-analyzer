import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_dashboard import configure, request
from test_workouts import DAY, NOW, setup, step, threshold

from garmin_run_analyzer.config import AppError
from garmin_run_analyzer.garmin import Run
from garmin_run_analyzer.planner_events import event_context, normalize_event, refresh_events
from garmin_run_analyzer.planner_preferences import (
    AvailabilityException,
    PlanningPreferences,
    rule_for_day,
)
from garmin_run_analyzer.planner_reconciliation import (
    accept_calendar_change,
    reconcile,
    reconciliation_status,
)
from garmin_run_analyzer.planner_review import coaching_context, review_period, volume_metric
from garmin_run_analyzer.planner_strategy import Strategy, save_strategy, strategies
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.workout_completion import interval_execution
from garmin_run_analyzer.workout_model import (
    MultisportPlan,
    StructuredWorkout,
    WeeklyTrainingRoutine,
    garmin_payload,
    workout_summary,
)


def indoor(sport, day=DAY, **overrides):
    target = (
        {"type": "rowing_pace", "low": "2:00", "high": "2:00"}
        if sport == "rowing"
        else {"type": "speed", "low": 24, "high": 24}
    )
    return StructuredWorkout.model_validate(
        {
            "name": f"Indoor {sport}",
            "sport_type": sport,
            "activity_type": "indoor",
            "scheduled_date": day,
            "classification": "easy",
            "steps": [step("run", value=1800, target=target)],
            **overrides,
        }
    )


def test_preferences_keep_legacy_routine_and_distinguish_weekday_options(tmp_path):
    service, _ = setup(tmp_path, authenticate=False)
    service.save_weekly_routine(WeeklyTrainingRoutine(sunday="Long run"))
    service.save_preferences(
        PlanningPreferences.model_validate(
            {
                "mandatory_rest_days": ["tuesday", "friday"],
                "long_run_day": "sunday",
                "weekly_days": {
                    "monday": {"sport": "running", "alternatives": ["rowing"]},
                    "thursday": {
                        "sport": "running",
                        "optional_sports": ["rowing"],
                        "max_sessions": 2,
                    },
                },
            }
        )
    )
    profile = service.save_preferences(
        PlanningPreferences.model_validate(
            {
                "weekly_days": {"monday": {"notes": "Either sport"}},
                "sport_references": {"running": {"preferred_target": "pace"}},
            }
        )
    )
    days = profile["preferences"]["weekly_days"]
    assert days["monday"]["sport"] == "running" and days["monday"]["alternatives"] == ["rowing"]
    assert (
        days["thursday"]["optional_sports"] == ["rowing"] and days["thursday"]["max_sessions"] == 2
    )
    assert profile["legacy_routine"] == {"sunday": "Long run"}
    assert profile["preferences"]["sport_references"]["running"]["preferred_target"] == "pace"


def test_date_exception_takes_precedence_and_rest_prevents_publication(tmp_path):
    service, fake = setup(tmp_path)
    service.save_preferences(
        PlanningPreferences(mandatory_rest_days=["thursday"], total_sessions=2)
    )
    failure = service.submit_workout("create_schedule", threshold(DAY))
    assert failure["error"] == "training_day_unavailable" and fake.calls == []
    service.save_availability(
        AvailabilityException(
            start_date=DAY, end_date=DAY, availability="available", reason="An explicit exception"
        )
    )
    rules = service.preferences(DAY, DAY)
    assert not rule_for_day(rules, date.fromisoformat(DAY))["blocked"]
    assert rules["conflicts"] == [{"code": "running_frequency_exceeds_total_frequency"}]
    assert service.submit_workout("create_schedule", threshold(DAY))["status"] == "succeeded"
    assert service.preferences()["preferences"]["mandatory_rest_days"] == ["thursday"]


def test_cycling_uses_its_own_sport_payload_and_rowing_is_local_without_credentials(tmp_path):
    service, fake = setup(tmp_path, authenticate=False)
    rowing = indoor("rowing")
    result = service.submit_workout("create_schedule", rowing)
    assert result["planning"] == "local_only" and result["publication"] == "unsupported"
    assert not fake.calls
    local = service.local_structured(DAY, DAY)
    assert local[0]["workout"]["activity_type"] == "indoor"
    bike = indoor("cycling")
    payload = garmin_payload(bike, "synthetic-marker")
    assert payload["sportType"]["sportTypeId"] == 2
    bike_step = payload["workoutSegments"][0]["workoutSteps"][0]
    assert bike_step["targetValueOne"] == pytest.approx(24 / 3.6)
    assert bike_step["targetType"]["workoutTargetTypeKey"] == "speed.zone"
    with pytest.raises(ValidationError, match="Unsupported target"):
        indoor("cycling", steps=[step("run", target={"type": "pace", "low": 300, "high": 320})])
    assert workout_summary(bike)["estimated_distance_m"] == [12000, 12000]
    assert workout_summary(rowing)["estimated_distance_m"] == [7500, 7500]


def test_multisport_same_day_plan_publishes_only_selected_workouts(tmp_path):
    service, fake = setup(tmp_path)
    service.save_preferences(PlanningPreferences(max_sessions_per_day=3))
    plan = MultisportPlan.model_validate(
        {
            "name": "Mixed weekday",
            "start_date": DAY,
            "end_date": DAY,
            "sessions": [
                {
                    "workout": threshold(DAY).model_dump(),
                    "role": "alternative",
                    "alternative_group": "main",
                    "selected": True,
                },
                {
                    "workout": indoor("rowing").model_dump(),
                    "role": "alternative",
                    "alternative_group": "main",
                },
                {"workout": indoor("cycling").model_dump(), "role": "optional", "selected": True},
                {
                    "workout": indoor("rowing", name="Additional rowing").model_dump(),
                    "role": "optional",
                    "selected": True,
                },
            ],
        }
    )
    result = service.submit_multisport(plan)
    assert result["status"] == "in_progress"
    finished = service.continue_plan(result["operation_id"])
    assert finished["status"] == "succeeded" and len(fake.calendar) == 2
    assert sorted(
        item["workout"]["sportType"]["sportTypeKey"] for item in fake.calendar.values()
    ) == ["cycling", "running"]
    review = review_period(service, date.fromisoformat(DAY), date.fromisoformat(DAY))
    assert review["planned"]["committed"]["by_sport"]["running"]["sessions"] == 1
    assert review["planned"]["optional"]["by_sport"]["cycling"]["duration_s"]["value"] == 1800
    assert review["planned"]["optional"]["by_sport"]["rowing"]["sessions"] == 1
    assert review["planned"]["unselected"]["by_sport"]["rowing"]["sessions"] == 1


def test_local_substitution_requires_explicit_choice_and_preserves_original_template(tmp_path):
    service, fake = setup(tmp_path)
    original = service.submit_workout("create_schedule", threshold(DAY))
    with pytest.raises(AppError, match="workout_local_substitution_confirmation_required"):
        service.submit_replacement(original["occurrence_id"], indoor("rowing"))
    result = service.submit_replacement(
        original["occurrence_id"], indoor("rowing"), allow_local_only=True
    )
    assert result["replacement"] == "local_only" and result["original_removed"]
    assert list(fake.library) == [original["workout_id"]] and not fake.calendar
    repeat = service.submit_replacement(
        original["occurrence_id"], indoor("rowing"), allow_local_only=True
    )
    assert repeat["local_id"] == result["local_id"] and fake.calls.count("unschedule") == 1


def garmin_event(identifier, day, *, name="Synthetic 10 Miles", goal=4500):
    return {
        "id": identifier,
        "date": day,
        "eventName": name,
        "eventType": "running",
        "eventTimeLocal": {"startTimeHhMm": "10:00", "timeZoneId": "Europe/Amsterdam"},
        "completionTarget": {"value": 10, "unit": "mile", "unitType": "distance"},
        "eventCustomization": {
            "customGoal": {"value": goal, "unit": "second", "unitType": "time"} if goal else None
        },
        "unrelatedRawData": "omitted",
    }


def fake_events(fake):
    events = {
        1: garmin_event(1, "2027-01-02"),
        2: garmin_event(2, "2027-07-12", name="Synthetic Marathon", goal=None),
    }
    primary = [1]
    fake.get_calendar_events = lambda start, end: [
        item for item in events.values() if start <= item["date"] <= end
    ]
    fake.get_primary_event = lambda: events.get(primary[0])

    def detail(identifier):
        if identifier not in events:
            raise AppError("workout_garmin_http_404", status=404)
        return events[identifier]

    fake.get_calendar_event = detail
    return events, primary


def test_event_sync_uses_accurate_distance_updates_primary_and_verifies_removal(tmp_path):
    service, fake = setup(tmp_path)
    events, primary = fake_events(fake)
    refresh_events(service)
    data = event_context(service, event_id=1)
    assert data["primary_event"]["name"] == "Synthetic 10 Miles"
    assert data["event"]["distance_m"] == 16093.44
    assert data["event"]["target_pace_s_per_km"] == pytest.approx(279.62)
    assert "unrelatedRawData" not in data["event"]
    primary[0] = 2
    events.pop(1)
    events[2] = garmin_event(2, "2027-08-03", name="Moved race", goal=5000)
    refresh_events(service)
    data = event_context(service, event_id=1)
    assert data["primary_event"]["target_time_s"] == 5000
    assert data["primary_event"]["date"] == "2027-08-03"
    assert data["event"]["state"] == "removed"


def test_partial_or_unauthorized_event_scan_preserves_saved_data(tmp_path):
    service, fake = setup(tmp_path)
    fake_events(fake)
    refresh_events(service)
    fake.get_calendar_events = lambda *args: {"items": [], "more": True}
    with pytest.raises(AppError, match="garmin_event_invalid_response"):
        refresh_events(service)
    assert event_context(service, event_id=2)["status"] == "stale"
    assert event_context(service, event_id=2)["event"]["target_time_s"] is None
    assert event_context(service, event_id=1)["event"]["state"] == "observed"
    assert normalize_event(garmin_event(1, "2027-01-02", goal=None))["target_pace_s_per_km"] is None


def test_event_range_splits_when_upstream_returns_a_full_page(tmp_path):
    service, fake = setup(tmp_path)
    fake_events(fake)
    ranged = []

    def capped(start, end):
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        ranged.append((first, last))
        if (last - first).days >= 45:
            return [garmin_event(index, start) for index in range(1, 101)]
        return [garmin_event(1, "2027-01-02")] if start <= "2027-01-02" <= end else []

    fake.get_calendar_events = capped
    refresh_events(service)
    event = event_context(service, event_id=1)["event"]
    assert event["date"] == "2027-01-02"
    assert any((end - start).days < 45 for start, end in ranged)


def test_partial_local_replacement_reuses_persisted_session_on_retry(tmp_path):
    service, fake = setup(tmp_path)
    original = service.submit_workout("create_schedule", threshold(DAY))
    remove = fake.unschedule_workout

    def blocked(_):
        raise TimeoutError("synthetic timeout")

    fake.unschedule_workout = blocked
    partial = service.submit_replacement(
        original["occurrence_id"], indoor("rowing"), allow_local_only=True
    )
    assert partial["status"] == "partial" and len(fake.calendar) == 1
    assert len(service.local_structured(DAY, DAY)) == 1
    fake.unschedule_workout = remove
    completed = service.retry_replacement(partial["operation_id"])
    assert completed["status"] == "succeeded" and completed["local_id"] == partial["local_id"]
    assert reconciliation_status(service)["incomplete_operations"] == []


def test_strategy_lifecycle_is_local_revisioned_and_single_active(tmp_path):
    service, fake = setup(tmp_path, authenticate=False)
    raw = {
        "name": "Endurance",
        "start_date": "2026-11-30",
        "end_date": "2027-04-04",
        "objective": "Base training",
        "primary_event_id": 55,
        "weeks": {"2026-11-30": {"objective": "First week"}},
    }
    plan = save_strategy(service, Strategy.model_validate(raw))["plan"]
    another = save_strategy(service, Strategy.model_validate(raw | {"name": "Another plan"}))[
        "plan"
    ]
    identifier = plan["id"]
    active = save_strategy(
        service, Strategy(), identifier=identifier, status="active", expected_revision=1
    )["plan"]
    assert (
        active["current_week"]["number"] == 1
        and active["current_week"]["objective"] == "First week"
    )
    with pytest.raises(AppError, match="training_plan_already_active"):
        save_strategy(service, Strategy(), identifier=another["id"], status="active")
    with pytest.raises(AppError, match="training_plan_revision_conflict"):
        save_strategy(service, Strategy(notes="Stale"), identifier=identifier, expected_revision=1)
    for status in ("paused", "active", "completed", "archived"):
        save_strategy(service, Strategy(), identifier=identifier, status=status)
    assert strategies(service)["active_plan"] is None
    assert len(strategies(service, identifier)["revisions"]) == 6 and fake.calls == []


def test_volume_marks_partial_steps_and_weights_intensity_by_time():
    interval = workout_summary(threshold())
    assert interval["planned_intensity_s"]["high"] == 18 * 60
    assert interval["intensity_duration_unresolved_steps"] == 0
    open_workout = indoor(
        "rowing", steps=[step("run", value=600), step("cooldown", "lap_button", None)]
    )
    amount = volume_metric([interval, workout_summary(open_workout)], "duration_s")
    assert amount["value"] is None and amount["quality"] == "partial"
    assert amount["known_or_estimated_parts"] == 49 * 60 + 600


def test_interval_analysis_detects_average_target_and_partial_execution():
    workout = StructuredWorkout.model_validate(
        {
            "name": "Short blocks",
            "classification": "threshold",
            "steps": [
                step("run", value=360, target={"type": "pace", "low": 275, "high": 285}),
                step("recovery", value=180),
                step("run", value=360),
            ],
        }
    )
    plans = [
        {
            "name": "Short blocks",
            "sport": "RUNNING",
            "steps": [
                {"index": 0, "duration_type": "TIME", "duration": 360},
                {"index": 1, "duration_type": "TIME", "duration": 180},
                {"index": 2, "duration_type": "TIME", "duration": 360},
            ],
        }
    ]
    laps = [
        {"step": 0, "lap": 1, "timer_s": 358, "pace_s_per_km": 279, "end_heart_rate_bpm": 170},
        {"step": 1, "lap": 2, "timer_s": 180, "end_heart_rate_bpm": 145},
    ]
    execution = interval_execution(workout, {"workouts": plans, "matched_laps": laps})
    assert execution["status"] == "partial" and execution["matched_work_intervals"] == 1
    assert execution["steps"][0]["target_achieved_by_average"] is True
    assert execution["steps"][1]["recovery_heart_rate_drop_bpm"] == 25
    assert execution["steps"][2]["status"] == "unmatched"


def test_manual_association_is_unique_and_can_be_removed(tmp_path):
    service, _ = setup(tmp_path)
    first = service.submit_workout("create_schedule", threshold(DAY))["occurrence_id"]
    second_day = (date.fromisoformat(DAY) + timedelta(days=1)).isoformat()
    second = service.submit_workout("create_schedule", threshold(second_day))["occurrence_id"]
    sample = json.loads(Path("docs/examples/run.json").read_text())
    with open_store(tmp_path, write=True) as store, store.db:
        run = Run(4321, "running", NOW, {})
        store.discover(run, NOW.timestamp())
        store.finish(run.id, NOW.timestamp(), sample)
        store.export_pending()
        store.save_training_analysis(
            run.id, NOW.timestamp(), {"workouts": [{"schedule_id": first}]}
        )
    assert service.execution(first)["match"] == "explicit_garmin"
    service.associate(first, 4321, "Completed one day earlier")
    assert service.execution(first)["match"] == "manual"
    with pytest.raises(AppError, match="workout_activity_already_linked"):
        service.associate(second, 4321)
    service.associate(first, None)
    assert service.execution(first)["activity_id"] is None
    assert service.execution(first)["association_removed_locally"]
    assert len(service.rows("SELECT id FROM training_association_history")) == 2


def test_reconciliation_separates_external_move_from_local_continuity(tmp_path):
    service, fake = setup(tmp_path)
    result = service.submit_workout("create_schedule", threshold(DAY))
    identifier = result["occurrence_id"]
    fake.calendar[identifier]["calendarDate"] = "2026-12-05"
    fake.get_scheduled_workout_by_id = lambda item: fake.calendar[item]
    snapshot = reconcile(service)
    assert snapshot["discrepancies"][0]["kind"] == "moved_externally"
    assert service.rows("SELECT day FROM workout_occurrences")[0]["day"] == DAY
    accepted = accept_calendar_change(service, identifier, "accept_move")
    assert accepted["date"] == "2026-12-05" and "reschedule" not in fake.calls
    assert reconciliation_status(service)["last_attempt"] is not None


def test_planner_pages_use_the_same_saved_preferences_and_events(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    fake_events(fake)
    refresh_events(service)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        csrf = server.csrf
        for path in (
            "/planner",
            "/planner/preferences",
            "/planner/plans",
            "/planner/events",
            "/planner/library",
            "/planner/reconcile",
        ):
            assert request(server, path)[0] == 200
        body = {
            "csrf": csrf,
            "weekday": "monday",
            "strength": "required",
            "availability": "available",
            "sport": "running",
            "alternatives": "rowing",
            "optional_sports": "cycling",
            "max_sessions": "2",
            "duration_minutes": "50",
            "intensity": "easy",
            "notes": "Synthetic",
        }
        assert request(server, "/planner/weekday", body=body)[0] == 303
        assert request(server, "/planner/weekday", body=body | {"csrf": "bad"})[0] == 403
        assert "Hardlopen of Roeien" in request(server, "/planner")[2]
        assert "Synthetic 10 Miles" in request(server, "/planner/events")[2]
        coach = coaching_context(service)
        assert coach["events"]["primary_event"]["event_id"] == 1
        assert coach["preferences"]["preferences"]["weekly_days"]["monday"]["alternatives"] == [
            "rowing"
        ]
