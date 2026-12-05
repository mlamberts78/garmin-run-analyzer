import json
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_dashboard import configure, request
from test_workouts import DAY, NOW, approved, setup, step, threshold

from garmin_run_analyzer.cli import main
from garmin_run_analyzer.config import AppError
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.mcp_server import RunReports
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
from garmin_run_analyzer.sports import SPORT_TYPES
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.util import compact
from garmin_run_analyzer.worker import Worker
from garmin_run_analyzer.workout_completion import interval_execution
from garmin_run_analyzer.workout_model import (
    MultisportPlan,
    StructuredWorkout,
    WeeklyTrainingRoutine,
    fingerprint,
    garmin_payload,
    sport_capabilities,
    workout_summary,
)
from garmin_run_analyzer.workout_service import WorkoutManager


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


def test_training_ambition_defaults_and_preserves_partial_updates(tmp_path):
    service, _ = setup(tmp_path, authenticate=False)
    assert service.preferences()["preferences"]["training_ambition"] == 3
    legacy = service.save_preferences(PlanningPreferences(running_sessions=4))
    assert legacy["preferences"]["training_ambition"] == 3
    assert "training_ambition" not in legacy["configured"]

    for level in range(1, 6):
        service.save_preferences(PlanningPreferences(training_ambition=level))
        assert service.preferences()["preferences"]["training_ambition"] == level

    partial = service.save_preferences(PlanningPreferences(running_sessions=5))
    assert partial["preferences"]["training_ambition"] == 5
    reset = service.save_preferences(PlanningPreferences(training_ambition=None))
    assert reset["preferences"]["training_ambition"] == 3
    assert reset["configured"] == {"running_sessions": 5}


@pytest.mark.parametrize("value", [0, 6, 2.5, "3", True])
def test_training_ambition_rejects_values_outside_the_integer_scale(value):
    with pytest.raises(ValidationError, match="training_ambition"):
        PlanningPreferences.model_validate({"training_ambition": value})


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
    assert payload["estimatedDistanceInMeters"] == 12000
    bike_step = payload["workoutSegments"][0]["workoutSteps"][0]
    assert bike_step["targetValueOne"] == pytest.approx(24 / 3.6)
    assert bike_step["targetType"]["workoutTargetTypeKey"] == "speed.zone"
    with pytest.raises(ValidationError, match="Unsupported target"):
        indoor("cycling", steps=[step("run", target={"type": "pace", "low": 300, "high": 320})])
    assert workout_summary(bike)["estimated_distance_m"] == [12000, 12000]
    assert workout_summary(rowing)["estimated_distance_m"] == [7500, 7500]


def test_cycling_variants_are_kept_in_the_calendar_and_publish_as_cycling(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    cycling_types = sport_capabilities()["cycling"]["activity_types"]
    assert SPORT_TYPES["cycling"] - {"cycling", "indoor_cycling", "virtual_ride"} <= set(
        cycling_types
    )
    assert indoor("cycling", activity_type="virtual_ride").activity_type == "virtual"
    assert indoor("cycling", activity_type="indoor_cycling").activity_type == "indoor"
    with pytest.raises(ValidationError, match="Unsupported activity type"):
        indoor("cycling", activity_type="lap_swimming")
    gravel = indoor("cycling", name="Easy ride", activity_type="gravel_cycling")
    result = service.submit_workout("create_schedule", gravel)
    assert result["status"] == "succeeded"
    garmin = fake.calendar[result["occurrence_id"]]["workout"]
    assert garmin["sportType"]["sportTypeKey"] == "cycling"
    assert garmin["workoutSegments"][0]["sportType"]["sportTypeKey"] == "cycling"
    assert service.completed(DAY, DAY)["workouts"][0]["activity_type"] == "gravel_cycling"

    next_day = (date.fromisoformat(DAY) + timedelta(days=1)).isoformat()
    fake.calendar[999] = {
        "id": 999,
        "calendarDate": next_day,
        "workoutName": "External ride",
        "activityType": {"typeKey": "mountain_biking"},
    }
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        builder = request(server, "/planner/builder?lang=en")[2]
        assert 'value="gravel_cycling">Gravel cycling</option>' in builder
        assert 'value="mountain_biking">Mountain biking</option>' in builder
        assert 'value="strength_training">Strength training</option>' in builder
        assert 'value="lap_swimming">Pool swimming</option>' in builder
        for period in ("week", "month"):
            page = request(server, f"/planner?date={DAY}&period={period}&live=1&lang=en")[2]
            grid = page.split('<div class="planner-calendar">', 1)[1]
            assert "Easy ride" in grid and "Gravel cycling" in grid
            assert "External ride" in grid and "Mountain biking" in grid


def test_additional_sports_schedule_locally_and_count_in_calendar_totals(tmp_path, monkeypatch):
    service, fake = setup(tmp_path, authenticate=False)
    start = date.fromisoformat(DAY) - timedelta(days=2)
    end = start + timedelta(days=3)
    sports = ["walking", "hiking", "swimming", "strength_training"]
    sessions = [
        {
            "workout": {
                "name": f"Session {index}",
                "sport_type": sport,
                "scheduled_date": (start + timedelta(days=index)).isoformat(),
                "steps": [step("run", value=1800)],
            }
        }
        for index, sport in enumerate(sports)
    ]
    plan = MultisportPlan.model_validate(
        {
            "name": "Cross-training",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "sessions": sessions,
        }
    )
    preview = service.preview_multisport(plan, "mcp")
    assert set(preview["planned_volume"]["committed"]["by_sport"]) == set(sports)
    result = service.submit_multisport(plan)
    assert result["status"] == "in_progress"
    result = service.continue_plan(result["operation_id"])
    assert result["status"] == "succeeded"
    assert {entry["sport"] for entry in result["entries"]} == set(sports)
    assert all(entry["planning"] == "local_only" for entry in result["entries"])
    assert not fake.calls and not fake.reloads
    with open_store(tmp_path, write=True) as store, store.db:
        started = datetime.fromisoformat(f"{DAY}T07:00:00+01:00")
        store.discover_activity(
            Activity(4324, "strength_training", started, {"timer_s": 1200}), NOW.timestamp()
        )
    review = review_period(service, start, end)
    assert review["actual"]["by_sport"]["strength_training"]["duration_s"]["recorded_sum"] == 1200
    assert review["actual"]["total_duration_s"]["recorded_sum"] == 1200
    assert review["planned"]["committed"]["total_duration_s"]["value"] == 7200

    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        calendar = request(server, f"/planner?date={DAY}")[2]
        assert all(
            label in calendar for label in ("Wandelen", "Trektocht", "Zwemmen", "Krachttraining")
        )
        assert "20:00 / 2:00:00" in calendar
        assert request(server, "/planner/preferences")[0] == 200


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


def remove_occurrence(server, identifier):
    return request(
        server,
        "/planner/remove-occurrence",
        body={
            "csrf": server.csrf,
            "id": identifier,
            "date": DAY,
            "view_date": DAY,
            "period": "month",
        },
    )


@pytest.mark.parametrize("sport", ["running", "cycling", "rowing"])
def test_removing_from_workout_details_preserves_definitions_and_publication_history(
    tmp_path, monkeypatch, sport
):
    service, fake = setup(tmp_path, authenticate=sport != "rowing")
    workout = threshold(DAY) if sport == "running" else indoor(sport)
    created = service.submit_workout("create_schedule", workout)
    published = sport != "rowing"
    identifier = created["occurrence_id" if published else "local_id"]
    details = (
        f"/planner/workout?id={created['workout_id']}&occurrence={identifier}"
        if published
        else f"/planner/local-workout?id={identifier}"
    ) + f"&date={DAY}&period=month"
    path = f"/planner?date={DAY}&period=month"
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        calendar = request(server, path)[2]
        assert f'href="{escape(details)}"' in calendar
        assert 'action="/planner/remove-occurrence"' not in calendar
        detail_page = request(server, details)[2]
        assert 'data-confirm="Deze workout uit de agenda verwijderen?"' in detail_page
        assert f'name="id" value="{identifier}"' in detail_page
        assert 'name="period" value="month"' in detail_page
        status, headers, _ = remove_occurrence(server, identifier)
        assert status == 303 and f"Location: {path}" in headers
        calendar = request(server, path)[2]
        assert 'action="/planner/remove-occurrence"' not in calendar
        grid = calendar.split('<div class="planner-calendar">', 1)[1].split("</div></section>", 1)[
            0
        ]
        assert workout.name not in grid
    assert service.inspect_request(created["operation_id"])["state"] == "succeeded"
    if published:
        assert not fake.calendar and list(fake.library) == [created["workout_id"]]
        assert service.owned(created["workout_id"])["state"] != "deleted"
        assert fake.calls.count("unschedule") == 1 and "delete" not in fake.calls
        operation = service.rows("SELECT id FROM workout_requests WHERE operation='unschedule'")[0]
        assert service.inspect_request(operation["id"])["result"]["verified"] is True
        assert (
            service.rows("SELECT state FROM workout_occurrences WHERE id=?", identifier)[0][0]
            == "cancelled"
        )
    else:
        row = service.rows(
            "SELECT state,definition FROM local_training_sessions WHERE id=?", identifier
        )[0]
        assert row["state"] == "cancelled"
        assert json.loads(row["definition"]) == workout.definition()
        assert service.local_structured(DAY, DAY) == [] and not fake.calls


@pytest.mark.parametrize(
    ("role", "selected", "bucket"),
    [
        ("optional", True, "optional"),
        ("optional", False, "choices"),
        ("alternative", True, "committed"),
        ("alternative", False, "choices"),
        ("alternative", False, "unselected"),
    ],
)
def test_local_calendar_removal_excludes_optional_and_alternative_workouts_from_totals(
    tmp_path, monkeypatch, role, selected, bucket
):
    service, fake = setup(tmp_path, authenticate=False)
    preferences = service.save_preferences(
        PlanningPreferences.model_validate({"weekly_days": {"thursday": {"sport": "rowing"}}})
    )
    workout = indoor("rowing", name="Synthetic rowing workout")
    group = "main" if role == "alternative" else None
    sessions = [
        {
            "workout": workout.model_dump(),
            "role": role,
            "alternative_group": group,
            "selected": selected,
        }
    ]
    if bucket == "unselected":
        sessions.append(
            {
                "workout": indoor("walking", steps=[step("run", value=1800)]).model_dump(),
                "role": "alternative",
                "alternative_group": group,
                "selected": True,
            }
        )
    plan = MultisportPlan.model_validate(
        {"name": "Synthetic plan", "start_date": DAY, "end_date": DAY, "sessions": sessions}
    )
    published = service.submit_multisport(plan)
    assert published["status"] == "succeeded"
    identifier = published["entries"][0]["local_id"]
    day = date.fromisoformat(DAY)
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover_activity(Activity(4325, "walking", NOW, {"timer_s": 1200}), NOW.timestamp())
    week_start = day - timedelta(days=day.weekday())
    before = review_period(service, week_start, day)
    assert before["planned"][bucket]["by_sport"]["rowing"]["duration_s"]["value"] == 1800

    details = f"/planner/local-workout?id={identifier}&date={DAY}&period=month"
    path = f"/planner?date={DAY}&period=month"
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        calendar = request(server, path)[2]
        assert f'href="{escape(details)}"' in calendar
        assert 'action="/planner/remove-occurrence"' not in calendar
        if bucket == "unselected":
            grid = calendar.split('<div class="planner-calendar">', 1)[1].split(
                "</div></section>", 1
            )[0]
            assert workout.name not in grid and "Niet gekozen alternatieven" in calendar
        status, _, page = request(server, details)
        assert status == 200 and 'action="/planner/remove-occurrence"' in page
        assert "Verwijderen uit agenda" in page and "data-confirm=" in page
        status, headers, _ = remove_occurrence(server, identifier)
        assert status == 303 and f"Location: {path}" in headers
        assert f'href="{escape(details)}"' not in request(server, path)[2]
        assert 'action="/planner/remove-occurrence"' not in request(server, details)[2]
        assert remove_occurrence(server, identifier)[0] == 400

    after = review_period(service, week_start, day)
    assert "rowing" not in after["planned"][bucket]["by_sport"]
    assert after["actual"] == before["actual"]
    if bucket == "unselected":
        assert after["planned"]["committed"] == before["planned"]["committed"]
    assert service.preferences() == preferences
    assert service.inspect_request(published["operation_id"])["state"] == "succeeded"
    assert not fake.calls and not fake.reloads


def test_local_calendar_removal_leaves_past_and_undated_workouts_alone(tmp_path, monkeypatch):
    service, fake = setup(tmp_path, authenticate=False)
    past = service.submit_workout("create_schedule", indoor("rowing"))["local_id"]
    undated = service.submit_workout("create", indoor("rowing", day=None))["local_id"]
    service.clock = lambda: NOW + timedelta(days=2)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        for identifier in (past, undated):
            page = request(server, f"/planner/local-workout?id={identifier}")[2]
            assert 'action="/planner/remove-occurrence"' not in page
            assert remove_occurrence(server, identifier)[0] == 400
    assert service.local_structured(DAY, DAY)[0]["id"] == past
    assert not fake.calls and not fake.reloads


def test_workout_details_target_the_selected_occurrence_of_a_reused_workout(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    first = service.submit_workout("create_schedule", threshold(DAY))
    later_day = (date.fromisoformat(DAY) + timedelta(days=1)).isoformat()
    revised = threshold(later_day).model_copy(update={"notes": "Synthetic later note"})
    later = service.submit_workout("create_schedule", revised)
    assert first["workout_id"] == later["workout_id"]
    details = (
        f"/planner/workout?id={first['workout_id']}&occurrence={first['occurrence_id']}"
        f"&date={later_day}&period=month"
    )
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        _, _, page = request(server, details)
        assert page.count('action="/planner/remove-occurrence"') == 1
        assert f'name="id" value="{first["occurrence_id"]}"' in page
        assert f'name="view_date" value="{later_day}"' in page
        assert "Synthetic later note" not in page
        later_details = details.replace(
            f"occurrence={first['occurrence_id']}", f"occurrence={later['occurrence_id']}"
        )
        assert "Synthetic later note" in request(server, later_details)[2]
        assert remove_occurrence(server, first["occurrence_id"])[0] == 303
    assert set(fake.calendar) == {later["occurrence_id"]}


def test_library_groups_legacy_copies_and_reuses_the_existing_calendar_occurrence(
    tmp_path, monkeypatch
):
    service, fake = setup(tmp_path)
    original = service.submit_workout("create_schedule", threshold(DAY))
    legacy_day = "2026-12-04"
    legacy = threshold(legacy_day).model_copy(update={"notes": "Synthetic legacy note"})
    definition = legacy.definition()
    marker = "[GRA:000000000000000000000000]"
    legacy_id = fake.upload_workout(garmin_payload(legacy, marker))["workoutId"]
    service.write(
        "INSERT INTO workout_library VALUES (?,?,?,?,?,?,'verified',?,?)",
        "legacy-copy",
        fingerprint(definition),
        marker,
        legacy_id,
        compact(definition),
        "website",
        NOW.timestamp(),
        NOW.timestamp(),
    )
    scheduled = service.preview_mutation(
        "schedule", "website", workout_id=legacy_id, day=legacy_day
    )
    legacy_result = service.publish(approved(service, scheduled), "schedule")
    repeated = service.submit_workout("create_schedule", threshold(legacy_day))
    assert repeated["status"] == "succeeded" and repeated["scheduling"] == "already_present"
    assert repeated["occurrence_id"] == legacy_result["occurrence_id"]
    assert set(fake.library) == {original["workout_id"], legacy_id}
    assert len(fake.calendar) == 2

    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        status, _, page = request(server, "/planner/library")
        assert status == 200 and page.count(f">{threshold().name}</") == 1
        status, _, page = request(
            server, f"/planner/workout?id={legacy_id}&occurrence={repeated['occurrence_id']}"
        )
        assert status == 200 and "Synthetic legacy note" in page


def delete_workouts(server, *identifiers):
    status, headers, _ = request(
        server,
        "/planner/delete-workouts",
        body=[("csrf", server.csrf), *(("workout_id", identifier) for identifier in identifiers)],
    )
    assert status == 303
    location = headers.split("Location: ", 1)[1].splitlines()[0]
    return request(server, location, request_headers=(("Cookie", "gra_language=en"),))[2]


def test_library_bulk_delete_reports_success_and_protects_active_and_external_workouts(
    tmp_path, monkeypatch
):
    service, fake = setup(tmp_path)
    idle = [
        service.submit_workout("create", threshold().model_copy(update={"name": name}))[
            "workout_id"
        ]
        for name in ("Unused intervals", "Unused recovery")
    ]
    active = service.submit_workout("create_schedule", threshold(DAY))["workout_id"]
    external = 800
    fake.library[external] = fake.library[active] | {
        "workoutId": external,
        "workoutName": "External Coach workout",
        "description": "Owned by Garmin Coach",
    }

    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        _, _, page = request(server, "/planner/library?lang=en")
        assert page.count('name="workout_id"') == 3
        assert "Delete selected workouts" in page and "Permanently delete" in page
        external_page = request(server, "/planner/library?ownership=external")[2]
        assert "External Coach workout" in external_page
        assert 'action="/planner/delete-workouts"' not in external_page
        assert (
            request(
                server, "/planner/delete-workouts", body={"csrf": "wrong", "workout_id": idle[0]}
            )[0]
            == 403
        )
        assert "Select at least one managed workout." in delete_workouts(server)
        outcome = delete_workouts(server, idle[0], active, external, idle[1], idle[0])
        assert "Deleted from the workout library: 2." in outcome
        assert "Still scheduled. Remove calendar occurrences first: 1." in outcome
        assert "Unmanaged or changed in Garmin Connect: 1." in outcome
        assert "Unused intervals" not in outcome and "Unused recovery" not in outcome
        assert threshold().name in outcome
    assert set(fake.library) == {active, external}
    assert fake.calls.count("delete") == 2 and "unschedule" not in fake.calls
    for identifier in idle:
        assert service.owned(identifier, include_deleted=True)["state"] == "deleted"


def test_library_delete_keeps_historical_completed_workout_and_analysis(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    published = service.submit_workout("create_schedule", threshold(DAY))
    identifier = published["workout_id"]
    occurrence = published["occurrence_id"]
    service.clock = lambda: NOW + timedelta(days=2)
    started = datetime.fromisoformat(f"{DAY}T07:00:00+01:00")
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover(Run(4800, "running", started, {"timer_s": 2600}), started.timestamp())
        store.save_training_analysis(4800, started.timestamp(), {"workouts": []})
    service.associate(occurrence, 4800)
    reports = RunReports(service.cfg, clock=service.clock)
    reports.save_activity_analysis(4800, "Synthetic completed workout analysis")
    before = service.execution(occurrence)
    assert before["status"] == "partially_completed"

    details = f"/planner/workout?id={identifier}&occurrence={occurrence}"
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        page = request(server, f"{details}&lang=en")[2]
        assert "Delete workout" in page and 'action="/planner/delete-workouts"' in page
        assert 'action="/planner/remove-occurrence"' not in page
        assert "Deleted from the workout library: 1." in delete_workouts(server, identifier)
        status, _, page = request(server, f"{details}&lang=en")
        assert status == 200 and "Workout deleted from the library" in page
        assert 'action="/planner/delete-workouts"' not in page and "Permanently delete" not in page
        assert 'action="/planner/change"' not in page and threshold().name in page
        assert request(server, f"/planner/execution?id={occurrence}")[0] == 200
    assert not fake.library
    assert service.execution(occurrence) == before
    assert service.inspect_request(published["operation_id"])["result"] == published
    assert reports.get_activity_analysis(4800)["markdown"] == "Synthetic completed workout analysis"
    assert reconcile(service, DAY, DAY)["discrepancies"] == []


@pytest.mark.parametrize("reason", ["past_unmatched", "pending", "remote", "observed_future"])
def test_library_delete_blocks_unresolved_or_remote_occurrences(tmp_path, reason):
    service, fake = setup(tmp_path)
    if reason == "pending":
        fake.schedule_error = TimeoutError("Synthetic failure")
    if reason in {"past_unmatched", "pending"}:
        result = service.submit_workout("create_schedule", threshold(DAY))
    else:
        result = service.submit_workout("create", threshold())
    identifier = result["workout_id"]
    if reason == "past_unmatched":
        service.clock = lambda: NOW + timedelta(days=2)
    elif reason == "remote":
        fake.schedule_workout(identifier, DAY)
    elif reason == "observed_future":
        observed_day = (service.today() + timedelta(days=130)).isoformat()
        fake.schedule_workout(identifier, observed_day)
        reconcile(service, observed_day, observed_day)

    result = service.delete_library_workout(identifier)
    assert result["status"] == "failed"
    assert result["error"] == (
        "workout_calendar_unresolved"
        if reason in {"past_unmatched", "pending"}
        else "workout_remove_occurrences_first"
    )
    assert "delete" not in fake.calls and service.owned(identifier)["state"] == "verified"


def test_library_delete_requires_garmin_readback_and_can_retry(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    identifier = service.submit_workout("create", threshold())["workout_id"]
    with monkeypatch.context() as patch:
        patch.setattr(fake, "delete_workout", lambda _: None)
        with configure(tmp_path, patch, workouts=True) as server:
            server.workouts = service
            page = delete_workouts(server, identifier)
            assert "Garmin Connect could not confirm deletion: 1." in page
            assert threshold().name in page
    assert service.owned(identifier)["state"] == "verified"

    get_workout = fake.get_workout_by_id
    with monkeypatch.context() as patch:

        def verify_unavailable_after_deletion(workout_id):
            if workout_id not in fake.library:
                raise AppError("workout_garmin_unavailable", status=503)
            return get_workout(workout_id)

        patch.setattr(fake, "get_workout_by_id", verify_unavailable_after_deletion)
        assert service.delete_library_workout(identifier)["status"] == "failed"
    assert service.owned(identifier)["state"] == "verified"
    assert service.delete_library_workout(identifier)["verified"]
    assert fake.calls.count("delete") == 1


@pytest.mark.parametrize("remote_error", [None, 503])
def test_calendar_keeps_managed_workout_when_removal_is_not_verified(
    tmp_path, monkeypatch, remote_error
):
    service, fake = setup(tmp_path)
    created = service.submit_workout("create_schedule", threshold(DAY))
    identifier = created["occurrence_id"]

    def unschedule(_):
        if remote_error:
            raise AppError("workout_garmin_http_503", status=remote_error)

    monkeypatch.setattr(fake, "unschedule_workout", unschedule)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        status, _, page = remove_occurrence(server, identifier)
        assert status == 400 and "kon niet worden bevestigd" in page
        calendar = request(server, f"/planner?date={DAY}")[2]
        assert threshold().name in calendar
        assert 'action="/planner/remove-occurrence"' not in calendar
        details = f"/planner/workout?id={created['workout_id']}&occurrence={identifier}"
        assert 'action="/planner/remove-occurrence"' in request(server, details)[2]
    assert identifier in fake.calendar
    assert (
        service.rows("SELECT state FROM workout_occurrences WHERE id=?", identifier)[0][0]
        == "published"
    )


def test_calendar_protects_external_workouts_events_and_linked_activities(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    created = service.submit_workout("create_schedule", threshold(DAY))
    identifier = created["occurrence_id"]
    local = service.submit_workout("create_schedule", indoor("rowing"))["local_id"]
    fake.calendar[999] = dict(fake.calendar[identifier], workoutScheduleId=999)
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover(Run(4321, "running", NOW, {}), NOW.timestamp())
        store.discover_activity(Activity(4322, "indoor_rowing", NOW, {}), NOW.timestamp())
        event = normalize_event(garmin_event(998, DAY))
        store.db.execute(
            "INSERT INTO garmin_events VALUES (998,?,'observed',?,?)",
            (DAY, NOW.timestamp(), compact(event)),
        )
        store.set_meta("workouts_event_snapshot", compact({"end_date": DAY}))
    service.associate(identifier, 4321)
    service.associate(local, 4322)
    reports = RunReports(service.cfg, clock=lambda: NOW)
    reports.save_activity_analysis(4321, "Synthetic running analysis")
    reports.save_activity_analysis(4322, "Synthetic rowing analysis")
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        for item in (identifier, local, 999, 998, 4321, 4322):
            assert remove_occurrence(server, item)[0] == 400
        calendar = request(server, f"/planner?date={DAY}&live=1")[2]
        assert 'href="/runs/4321#chatgpt-analysis"' in calendar
        assert 'href="/activities/4322#chatgpt-analysis"' in calendar
        assert 'action="/planner/remove-occurrence"' not in calendar
        for details in (
            f"/planner/workout?id={created['workout_id']}",
            f"/planner/local-workout?id={local}",
        ):
            status, _, page = request(server, details)
            assert status == 200 and 'action="/planner/remove-occurrence"' not in page
        assert "Synthetic 10 Miles" in calendar and "Externe Garmin-workout" in calendar
        assert "Synthetic running analysis" not in calendar
        assert "Synthetic rowing analysis" not in calendar
    assert "unschedule" not in fake.calls and set(fake.calendar) == {identifier, 999}
    with open_store(tmp_path) as store:
        assert store.activity_exists(4321) and store.activity_exists(4322)
        assert store.db.execute("SELECT id FROM garmin_events").fetchone()[0] == 998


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


@pytest.mark.parametrize("key", ["goalTimeSeconds", "goalTimeInSeconds", "targetTimeInSeconds"])
def test_garmin_goal_fields_are_normalized_as_seconds(key):
    raw = garmin_event(1, "2027-01-02", goal=None) | {key: 4500}
    event = normalize_event(raw)
    assert event["target_time_status"] == "available" and event["target_time_s"] == 4500
    assert event["target_pace_s_per_km"] == pytest.approx(279.62)


def test_summary_goal_survives_thin_primary_and_detail_fills_non_primary_event(tmp_path):
    service, fake = setup(tmp_path)
    events, _ = fake_events(fake)
    events[2]["eventCustomization"]["customGoal"] = {
        "value": 210,
        "unit": "minute",
        "unitType": "time",
    }
    summary = {
        k: v for k, v in events[2].items() if k not in {"eventCustomization", "completionTarget"}
    }
    fake.get_calendar_events = lambda start, end: [
        item for item in (events[1], summary) if start <= item["date"] <= end
    ]
    fake.get_primary_event = lambda: {"id": 1}
    calls = []

    def detail(identifier):
        calls.append(identifier)
        return {
            "id": identifier,
            "eventCustomization": events[identifier]["eventCustomization"],
            "completionTarget": events[identifier]["completionTarget"],
        }

    fake.get_calendar_event = detail
    refresh_events(service)
    result = event_context(service, event_id=2)
    assert result["primary_event"]["target_time_s"] == 4500
    assert result["event"]["target_time_s"] == 12600
    assert result["event"]["target_time_source"] == "detail"
    assert result["event"]["target_pace_s_per_km"] == pytest.approx(782.93)
    refresh_events(service)
    cached = event_context(service, event_id=2)["event"]
    assert cached["target_time_s"] == 12600 and cached["distance_m"] == 16093.44
    assert cached["target_pace_s_per_km"] == pytest.approx(782.93)
    assert calls == [2]


def test_event_detail_partial_failure_keeps_cached_target_and_explicit_null_clears_it(tmp_path):
    service, fake = setup(tmp_path)
    events, _ = fake_events(fake)
    thin = {key: value for key, value in events[1].items() if key != "eventCustomization"}
    fake.get_calendar_events = lambda start, end: [thin] if start <= thin["date"] <= end else []
    fake.get_primary_event = lambda: thin
    previous = normalize_event(events[1])
    previous.pop("target_time_status")
    service.write(
        "INSERT INTO garmin_events VALUES (?,?,?,?,?)",
        1,
        previous["date"],
        "observed",
        service.now(),
        compact(previous),
    )

    def unavailable(_):
        raise AppError("workout_garmin_rate_limited", status=429)

    fake.get_calendar_event = unavailable
    refresh_events(service)
    saved = event_context(service)["primary_event"]
    assert saved["target_time_s"] == 4500 and saved["target_time_stale"]
    service.meta("retry_at", "0")
    fake.get_calendar_event = lambda _: {"id": 1}
    refresh_events(service, force_details=True)
    assert event_context(service)["primary_event"]["target_time_s"] == 4500
    fake.get_calendar_event = lambda _: {"id": 1, "eventCustomization": {"customGoal": None}}
    refresh_events(service, force_details=True)
    saved = event_context(service)["primary_event"]
    assert saved["target_time_status"] == "no_goal" and saved["target_time_s"] is None
    assert saved["target_pace_s_per_km"] is None
    refresh_events(service)
    assert event_context(service)["primary_event"]["target_time_status"] == "no_goal"
    fake.get_calendar_event = lambda _: {
        "id": 1,
        "eventCustomization": {"customGoal": {"value": 4450, "unit": "second"}},
    }
    refresh_events(service, force_details=True)
    assert event_context(service)["primary_event"]["target_time_s"] == 4450


def test_event_diagnostic_outputs_only_recognized_field_shapes(tmp_path, monkeypatch, capsys):
    service, fake = setup(tmp_path)
    fake.get_calendar_event = lambda _: (
        garmin_event(1, "2027-01-02") | {"unrelatedField": "synthetic private data"}
    )
    monkeypatch.setattr("garmin_run_analyzer.workout_cli.WorkoutManager", lambda _: service)
    assert main(["workouts", "diagnose-event", "1"]) == 0
    diagnostic = json.loads(capsys.readouterr().out)
    assert diagnostic == {
        "source": "garmin_event_detail",
        "target_time_status": "available",
        "target_field_shapes": {
            "eventCustomization.customGoal": "dict",
            "eventCustomization.customGoal.unit": "second",
            "eventCustomization.customGoal.value": "int",
        },
    }


def test_scheduled_worker_refreshes_incomplete_events_without_a_dashboard_request(
    tmp_path, monkeypatch
):
    service, fake = setup(tmp_path)
    fake_events(fake)
    calls = []
    fetch = fake.get_calendar_event

    def detail(identifier):
        calls.append(identifier)
        return fetch(identifier)

    fake.get_calendar_event = detail
    monkeypatch.setattr("garmin_run_analyzer.worker.WorkoutManager", lambda *_: service)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(service.cfg, store, None, lambda _: None, clock=service.clock)
        monkeypatch.setattr(worker, "poll_for_sync", lambda *args, **kwargs: True)
        monkeypatch.setattr(worker, "imports", lambda *args: True)
        assert worker.once()
        assert worker.once()
    assert calls == [2]
    assert event_context(service, event_id=2)["event"]["target_time_status"] == "no_goal"


def test_previous_strategy_linked_workouts_and_unfinished_batches_are_preserved(tmp_path):
    service, fake = setup(tmp_path)
    strategy_id = "a" * 32
    revision = compact({"name": "Historical objectives"})
    service.write(
        "INSERT INTO training_strategies VALUES (?,?,?,1,?,?)",
        strategy_id,
        "active",
        revision,
        service.now(),
        service.now(),
    )
    service.write(
        "INSERT INTO training_strategy_revisions VALUES (?,1,?,?,?,?,?)",
        strategy_id,
        service.now(),
        "mcp",
        "",
        "active",
        revision,
    )
    week = MultisportPlan.model_validate(
        {
            "name": "Saved week",
            "start_date": DAY,
            "end_date": "2026-12-06",
            "strategy_id": strategy_id,
            "sessions": [
                {"workout": workout.model_dump()}
                for workout in (
                    threshold(DAY),
                    indoor("rowing", "2026-12-04"),
                    indoor("cycling", "2026-12-05"),
                    threshold("2026-12-06"),
                )
            ],
        }
    )
    preview = service.preview_multisport(week, "mcp", check_calendar=False)
    body = service.inspect_request(preview["preview_id"])["body"] | {"strategy_id": strategy_id}
    request_id = service.request("plan", body, "mcp")["preview_id"]
    partial = service.publish(request_id, "plan", direct_mcp=True)
    assert partial["remaining"] == 1
    local_id = partial["entries"][1]["local_id"]
    old_local_id = "b" * 32
    service.write(
        "UPDATE local_training_sessions SET id=?,strategy_id=? WHERE id=?",
        old_local_id,
        strategy_id,
        local_id,
    )
    occurrence_id = partial["entries"][0]["occurrence_id"]
    service.write(
        "UPDATE workout_occurrences SET strategy_id=? WHERE id=?", strategy_id, occurrence_id
    )
    upgraded = WorkoutManager(service.cfg, service.clock, factory=fake.configure)
    assert upgraded.local_structured(DAY, "2026-12-06")[0]["id"] == old_local_id
    assert upgraded.completed(DAY, DAY)["workouts"][0]["occurrence_id"] == occurrence_id
    assert upgraded.continue_plan(request_id)["status"] == "succeeded"
    repeated = upgraded.submit_workout("create_schedule", indoor("rowing", "2026-12-04"))
    assert repeated["local_id"] == old_local_id
    replacement = upgraded.submit_replacement(
        occurrence_id, threshold(DAY).model_copy(update={"name": "Updated intervals"})
    )
    assert replacement["status"] == "succeeded"
    assert upgraded.rows("SELECT definition FROM training_strategy_revisions")[0][0] == revision
    assert upgraded.inspect_request(request_id)["digest"] == fingerprint(["plan", body])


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


@pytest.mark.parametrize(
    ("sport", "target", "metric", "rate"),
    [
        ("cycling", "cadence", "cycling_cadence_rpm", 91),
        ("rowing", "stroke_rate", "stroke_rate_spm", 28),
    ],
)
def test_workout_execution_uses_sport_specific_cadence_targets(sport, target, metric, rate):
    workout = StructuredWorkout.model_validate(
        {
            "name": "Cadence drill",
            "sport_type": sport,
            "steps": [
                step("run", value=180, target={"type": target, "low": rate - 1, "high": rate + 1})
            ],
        }
    )
    execution = interval_execution(
        workout,
        {
            "workouts": [
                {
                    "name": workout.name,
                    "sport": sport.upper(),
                    "steps": [
                        {"index": 0, "duration_type": "TIME", "duration": 180},
                    ],
                }
            ],
            "matched_laps": [
                {"step": 0, "lap": 1, "timer_s": 180, metric: rate, "cadence_spm": 180}
            ],
        },
    )
    assert execution["steps"][0]["actual_target_value"] == rate
    assert execution["steps"][0]["target_achieved_by_average"] is True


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
            "/planner/events",
            "/planner/library",
            "/planner/reconcile",
        ):
            assert request(server, path)[0] == 200
        assert request(server, "/planner/plans")[0] == 404
        assert "Trainingsplannen" not in request(server, "/planner")[2]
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
        assert "Hardlopen of Roeien" in request(server, "/planner?date=2026-12-07")[2]
        # Past days do not show "not planned yet" preference hints.
        assert "Hardlopen of Roeien" not in request(server, "/planner")[2]
        events_page = request(server, "/planner/events")[2]
        assert "Synthetic 10 Miles" in events_page and "1:15:00" in events_page
        assert "1:15:00" in request(server, "/")[2]
        coach = coaching_context(service)
        assert coach["events"]["primary_event"]["event_id"] == 1
        assert coach["events"]["primary_event"]["target_time_s"] == 4500
        assert coach["calendar_week"]["week"] == 49 and "active_plan" not in coach
        assert coach["preferences"]["preferences"]["weekly_days"]["monday"]["alternatives"] == [
            "rowing"
        ]


def test_dashboard_shows_todays_workouts_and_distinct_garmin_events(tmp_path, monkeypatch):
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    service, fake = setup(tmp_path)
    today = service.today().isoformat()
    remote = service.submit_workout("create_schedule", threshold(today))
    local = service.submit_workout("create_schedule", indoor("rowing", today))["local_id"]
    _, primary = fake_events(fake)
    refresh_events(service)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        page = request(server, "/")[2]
        top = page.split('<div class="today-grid">', 1)[1].split('class="athlete-grid"', 1)[0]
        assert "<h2>Vandaag</h2>" in top and "2 trainingen vandaag" in top
        assert "Threshold 3 × 6" in top and "Gepland in Garmin" in top
        assert "Hardlopen · Drempel" in top and "Doel 4:35–4:45 /km" in top
        assert escape(f"/planner/workout?id={remote['workout_id']}") in top
        assert "Indoor rowing" in top and "Alleen lokaal" in top and "Doel 2:00 /500 m" in top
        assert escape(f"/planner/local-workout?id={local}") in top
        assert "Eerstvolgend · Primair in Garmin" in top
        assert top.count("Synthetic 10 Miles") == 1 and "Synthetic Marathon" not in top
        assert "2 januari 2027 · Hardlopen · 16,09 km · over 31 dagen · 4 wk" in top
        assert "Doel 1:15:00 · 4:40 /km" in top
        primary[0] = 2
        refresh_events(service)
        top = request(server, "/")[2].split('<div class="today-grid">', 1)[1]
        assert top.count("Synthetic 10 Miles") == 1 and top.count("Synthetic Marathon") == 1
        assert '<p class="label">Eerstvolgend</p>' in top and "Primair in Garmin" in top
        assert "Geen doeltijd ingesteld" in top
        assert top.index("Vandaag") < top.index("Periode en datum kiezen")


@pytest.mark.parametrize(
    ("preferences", "expected"),
    [
        ({"mandatory_rest_days": ["wednesday"]}, "Rustdag"),
        ({"weekly_days": {"wednesday": {"sport": "running"}}}, "Geen workout gepland"),
    ],
)
def test_dashboard_reports_rest_and_empty_days_without_recommendations(
    tmp_path, monkeypatch, preferences, expected
):
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    service, _ = setup(tmp_path)
    service.save_preferences(PlanningPreferences.model_validate(preferences))
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        top = request(server, "/")[2].split('<div class="today-grid">', 1)[1]
        assert f'<p class="today-state">{expected}</p>' in top
        assert "Geen aankomende Garmin-evenementen" in top or "nog niet gesynchroniseerd" in top
        if expected == "Geen workout gepland":
            assert "Weekindeling · Hardlopen" in top


def test_calendar_shows_stored_metrics_status_and_compact_month_entries(tmp_path, monkeypatch):
    service, _ = setup(tmp_path)
    created = service.submit_workout("create_schedule", threshold(DAY))
    started = datetime.fromisoformat(f"{DAY}T07:00:00+01:00")
    run = {"distance_m": 10000, "timer_s": 3000, "speed_mps": 10 / 3, "heart_rate_bpm": 150}
    rowing = {"distance_m": 6000, "timer_s": 1500, "heart_rate_bpm": 0}
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover(Run(4321, "running", started, run), NOW.timestamp())
        store.discover_activity(Activity(4322, "indoor_rowing", started, rowing), NOW.timestamp())
        store.discover_activity(Activity(4323, "walking", started, {}), NOW.timestamp())
    service.associate(created["occurrence_id"], 4321)
    RunReports(service.cfg, clock=lambda: NOW).save_activity_analysis(4322, "Synthetic analysis")
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        week = request(server, f"/planner?date={DAY}")[2]
        grid = week.split('<div class="planner-calendar">', 1)[1]
        linked = grid.split("entry-completed workout-threshold", 1)[1].split("</li>", 1)[0]
        assert "✓</span> Uitgevoerd" in linked and "Hardlopen · Drempel" in linked
        assert "10,00 km · 50:00 · 5:00 /km · 150 bpm" in linked
        assert 'href="/runs/4321">Activiteit bekijken</a>' in linked
        assert "49:00" not in linked
        row = grid.split('href="/activities/4322">Binnen roeien</a>', 1)[1].split("</li>", 1)[0]
        assert "25:00 · 6,00 km · 2:05 /500 m" in row and "bpm" not in row
        assert 'href="/activities/4322#chatgpt-analysis"' in row
        walk = grid.split('href="/activities/4323">Wandelen</a>', 1)[1].split("</li>", 1)[0]
        assert "0,00 km" not in walk and "0:00" not in walk and "Extra activiteit" in walk
        assert "<strong>Week 49</strong>" in week and "30 november 2026 t/m 6 december 2026" in week
        progress = week.split('class="panel planner-progress"', 1)[1].split("</section>", 1)[0]
        assert "10,00 km / ca." in progress and "1 van 1 verplichte workouts" in progress
        assert "<dd>25:00</dd>" in progress and "1 niet gepland" in progress
        assert "Totale trainingstijd" in progress
        assert week.index("planner-progress") < week.index('<div class="planner-calendar">')
        assert "<summary>Trainingsoverzicht per sport en intensiteit</summary>" in week
        month = request(server, f"/planner?date={DAY}&period=month")[2]
        grid = month.split('<div class="planner-calendar">', 1)[1]
        assert 'class="panel planner-month"' in month and "<strong>December 2026</strong>" in month
        linked = grid.split("entry-completed workout-threshold", 1)[1].split("</li>", 1)[0]
        assert 'title="Threshold 3 × 6"' in linked and "<small>10,00 km</small>" in linked
        assert "Hardlopen · Drempel" not in linked and "150 bpm" not in linked
        assert 'href="/runs/4321">Activiteit</a>' in linked
        assert 'action="/planner/remove-occurrence"' not in month

        year = request(server, f"/planner?date={DAY}&period=year")[2]
        assert "Workouts in de planner" in year
        assert (
            'date=2026-12-01&amp;period=month">December 2026</a></td><td>1</td><td>3</td>' in year
        )


def test_calendar_marks_missed_optional_and_problem_entries(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    created = service.submit_workout("create_schedule", threshold(DAY))
    fake.calendar[created["occurrence_id"]]["calendarDate"] = "2026-12-04"
    reconcile(service)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        grid = request(server, f"/planner?date={DAY}")[2]
        assert "entry-problem" in grid and "!</span> Gepland · Garmin controleren" in grid
    with open_store(tmp_path, write=True) as store, store.db:
        store.db.execute(
            "UPDATE workout_occurrences SET day='2026-11-30', role='optional' WHERE id=?",
            (created["occurrence_id"],),
        )
    entries = service.completed("2026-11-30", "2026-11-30")["workouts"]
    assert entries[0]["status"] in {"unmatched", "missed"}
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        grid = request(server, f"/planner?date={DAY}")[2]
        assert "Optioneel · " in grid


def test_preferences_page_summarizes_weekdays_and_keeps_saved_values(tmp_path, monkeypatch):
    service, _ = setup(tmp_path, authenticate=False)
    service.save_preferences(
        PlanningPreferences.model_validate(
            {
                "mandatory_rest_days": ["friday"],
                "max_sessions_per_day": 2,
                "weekly_days": {
                    "monday": {
                        "sport": "running",
                        "strength": "preferred",
                        "alternatives": ["rowing"],
                        "optional_sports": ["cycling"],
                    }
                },
            }
        )
    )
    service.save_availability(
        AvailabilityException(
            start_date=DAY, end_date=DAY, availability="unavailable", reason="Synthetic trip"
        )
    )
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        page = request(server, "/planner/preferences")[2]
    monday = page.split('class="weekday-rule weekday-planned"', 1)[1].split("</summary>", 1)[0]
    assert "Hardlopen (voorkeur) · of Roeien · optioneel Fietsen" in monday
    friday = page.split('<span class="weekday-name">Vrijdag</span>', 1)[1].split("</summary>")[0]
    assert "Verplichte rust" in friday
    assert page.index("Vaste trainingsweek") < page.index("<h2>Algemeen</h2>")
    advanced = page.split('<details class="settings-more"><summary>Meer instellingen', 1)[1]
    assert 'name="max_sessions_per_day" type="number" value="2"' in advanced.split("</details>")[0]
    assert '<option value="rowing" selected>' not in monday
    assert 'name="alternatives" value="rowing" checked' in page
    assert "3 december 2026" in page and "Niet beschikbaar" in page and ">unavailable<" not in page


def test_training_ambition_form_saves_and_localizes_the_five_levels(tmp_path, monkeypatch):
    service, _ = setup(tmp_path, authenticate=False)
    path = "/planner/preferences"
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        initial = request(server, path)[2]
        assert '<option value="3" selected>3. Gebalanceerd</option>' in initial
        assert "Wat betekenen de ambitieniveaus?" in initial
        body = {"csrf": server.csrf, "training_ambition": "4"}
        assert request(server, path, body=body)[0] == 303
        assert request(server, path, body=body | {"training_ambition": "6"})[0] == 400
        assert request(server, path, body={"csrf": server.csrf})[0] == 303
        assert service.preferences()["preferences"]["training_ambition"] == 4
        english = request(server, f"{path}?lang=en")[2]

    assert "What do the ambition levels mean?" in english
    explanations = (
        ("Relaxed", "Focus on enjoyment"),
        ("Conservative", "Improve gradually"),
        ("Balanced", "Balance performance improvement"),
        ("Ambitious", "Choose challenging"),
        ("Performance-oriented", "Maximize sustainable performance development"),
    )
    for level, (label, explanation) in enumerate(explanations, 1):
        selected = " selected" if level == 4 else ""
        assert f'<option value="{level}"{selected}>{level}. {label}</option>' in english
        assert f"<strong>{label}</strong> {explanation}" in english


def test_dashboard_keeps_rendering_when_todays_training_cannot_be_loaded(tmp_path, monkeypatch):
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    service, _ = setup(tmp_path)

    def unavailable(*_):
        raise AppError("workout_status_unavailable")

    monkeypatch.setattr(service, "completed", unavailable)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        status, _, page = request(server, "/")
    assert status == 200 and "kan nu niet worden geladen" in page
    assert "<h2>Herstel</h2>" in page and "<h2>Evenementen</h2>" in page
