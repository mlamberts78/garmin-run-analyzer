import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from garmin_run_analyzer.cli import main
from garmin_run_analyzer.config import AppError, Config, WorkoutConfig
from garmin_run_analyzer.store import MIGRATIONS, open_store
from garmin_run_analyzer.workout_completion import completed_candidate
from garmin_run_analyzer.workout_model import (
    RunningWorkout,
    TrainingPlan,
    garmin_payload,
    parse_model,
    workout_summary,
)
from garmin_run_analyzer.workout_service import WorkoutManager

NOW = datetime(2026, 12, 2, 17, tzinfo=UTC)
DAY = "2026-12-03"


def step(kind, duration="time", value=300, target=None):
    return {"kind": kind, "duration": {"type": duration, "value": value}, "target": target}


def threshold(day=None):
    easy = {"type": "pace", "low": "5:40", "high": "6:00"}
    fast = {"type": "pace", "low": "4:35", "high": "4:45"}
    return RunningWorkout.model_validate(
        {
            "name": "Threshold 3 × 6",
            "classification": "threshold",
            "scheduled_date": day,
            "steps": [
                step("warmup", value=900, target=easy),
                {
                    "kind": "repeat",
                    "repetitions": 3,
                    "steps": [
                        step("run", value=360, target=fast),
                        step("recovery", value=180, target=easy),
                    ],
                },
                step("cooldown", value=600, target=easy),
            ],
        }
    )


class FakeGarmin:
    def __init__(self):
        self.library = {}
        self.calendar = {}
        self.calls = []
        self.reloads = 0
        self.verified = True
        self.create_timeout = False
        self.schedule_error = None
        self.client = SimpleNamespace(dump=self.dump)
        self.prompt = None

    def configure(self, timeout, email=None, password=None, prompt=None):
        self.prompt = prompt
        return self

    def login(self, location=None):
        self.reloads += 1
        if self.prompt:
            assert self.prompt() == "123456"
        return None, None

    def dump(self, directory):
        token = Path(directory) / "garmin_tokens.json"
        token.write_text("synthetic-secret", encoding="utf-8")
        token.chmod(0o600)

    def get_workouts(self, start=0, limit=20, **options):
        return list(self.library.values())[::-1][start : start + limit]

    def get_workout_by_id(self, ident):
        if ident not in self.library:
            raise AppError("workout_garmin_http_404", status=404)
        item = copy.deepcopy(self.library[ident])
        if not self.verified:
            item["workoutName"] = "Different remote name"
        return item

    def get_scheduled_workouts_by_period(self, start, end):
        return [entry for entry in self.calendar.values() if start <= entry["calendarDate"] <= end]

    def upload_workout(self, payload):
        self.calls.append("create")
        ident = 100 + len(self.library)
        self.library[ident] = copy.deepcopy(payload) | {"workoutId": ident}
        if self.create_timeout:
            raise TimeoutError("secret upstream error")
        return {"workoutId": ident}

    def schedule_workout(self, ident, day):
        self.calls.append("schedule")
        if self.schedule_error:
            raise self.schedule_error
        occurrence = 200 + len(self.calendar)
        self.calendar[occurrence] = {
            "workoutScheduleId": occurrence,
            "calendarDate": day,
            "workout": self.library[ident],
        }
        return {"workoutScheduleId": occurrence}

    def update_workout(self, ident, payload):
        self.calls.append("update")
        self.library[ident] = copy.deepcopy(payload) | {"workoutId": ident}
        for item in self.calendar.values():
            if item["workout"]["workoutId"] == ident:
                item["workout"] = self.library[ident]
        return self.library[ident]

    def reschedule_workout(self, ident, day):
        self.calls.append("reschedule")
        self.calendar[ident]["calendarDate"] = day

    def unschedule_workout(self, ident):
        self.calls.append("unschedule")
        del self.calendar[ident]

    def delete_workout(self, ident):
        self.calls.append("delete")
        del self.library[ident]


def setup(tmp_path, *, authenticate=True):
    cfg = Config(data=tmp_path, workouts=WorkoutConfig(enabled=True))
    fake = FakeGarmin()
    manager = WorkoutManager(cfg, lambda: NOW, factory=fake.configure)
    if authenticate:
        manager.authenticate("synthetic@example.invalid", "synthetic-password", lambda: "123456")
    return manager, fake


def approved(manager, view):
    identifier = view["preview_id"]
    manager.approve(identifier, manager.confirmation(manager.inspect_request(identifier)))
    return identifier


def test_threshold_does_not_add_final_recovery_and_converts_pace_to_speed():
    workout = threshold()
    assert workout_summary(workout)["exact_duration_s"] == 49 * 60
    data = garmin_payload(workout, "[GRA:synthetic]")
    assert data["estimatedDistanceInMeters"] == 9177
    repeat = data["workoutSegments"][0]["workoutSteps"][1]
    assert repeat["numberOfIterations"] == 3 and repeat["skipLastRestStep"] is True
    main = repeat["workoutSteps"][0]
    assert main["targetValueOne"] == pytest.approx(1000 / 285)
    assert main["targetValueTwo"] == pytest.approx(1000 / 275)
    assert main["targetType"]["workoutTargetTypeKey"] == "pace.zone"


@pytest.mark.parametrize(
    ("steps", "metres"),
    [
        ([step("run", value=600, target={"type": "pace", "low": "5:00", "high": "6:00"})], 1833.5),
        (
            [
                step("warmup", "distance", 800),
                step("run", "distance", 5000),
                step("cooldown", "distance", 1200),
            ],
            7000,
        ),
        (
            [
                step("warmup", "distance", 1200),
                step("run", target={"type": "pace", "low": "5:00", "high": "6:00"}),
            ],
            2116.5,
        ),
        (
            [
                step("warmup", "distance", 1200),
                step("run", target={"type": "heart_rate", "low": 140, "high": 150}),
            ],
            None,
        ),
        ([step("run", "distance", 5000), step("cooldown", "lap_button", None)], None),
    ],
    ids=["time", "distance", "mixed", "unknown-pace", "open-step"],
)
def test_garmin_payload_uses_only_complete_workout_distance(steps, metres):
    workout = RunningWorkout.model_validate({"name": "Synthetic workout", "steps": steps})
    payload = garmin_payload(workout, "[GRA:synthetic]")
    if metres is None:
        assert "estimatedDistanceInMeters" not in payload
    else:
        assert payload["estimatedDistanceInMeters"] == metres


@pytest.mark.parametrize(
    ("target", "identifier"),
    [
        ({"type": "heart_rate", "low": 135, "high": 145}, 4),
        ({"type": "power", "low": 340, "high": 360}, 2),
        ({"type": "cadence", "low": 175, "high": 185}, 3),
    ],
)
def test_target_units_and_distance_are_preserved(target, identifier):
    workout = RunningWorkout.model_validate(
        {"name": "Distance", "steps": [step("run", "distance", 10000, target)]}
    )
    assert workout_summary(workout)["exact_distance_m"] == 10000
    garmin = garmin_payload(workout, "[GRA:synthetic]")["workoutSegments"][0]["workoutSteps"][0]
    assert garmin["endCondition"]["conditionTypeId"] == 3
    assert garmin["targetType"]["workoutTargetTypeId"] == identifier
    assert (garmin["targetValueOne"], garmin["targetValueTwo"]) == (target["low"], target["high"])


def test_open_and_mixed_totals_and_bad_inputs():
    pace = {"type": "pace", "low": "5:40", "high": "6:00"}
    raw = {
        "name": "Mixed",
        "steps": [step("warmup", value=300), step("run", "distance", 10000, pace)],
    }
    summary = workout_summary(parse_model(RunningWorkout, raw))
    assert summary["exact_duration_s"] is None and summary["estimated_duration_s"] == [3700, 3900]
    raw["steps"].append(step("cooldown", "lap_button", None))
    summary = workout_summary(parse_model(RunningWorkout, raw))
    assert summary["estimated_duration_s"] is None and summary["warnings"]
    for bad in (
        step("run", value=0),
        step("run", target={"type": "pace", "low": "4:70", "high": "4:20"}),
        step("run", target={"type": "heart_rate", "low": 150, "high": 140}),
        {
            "kind": "repeat",
            "repetitions": 3,
            "steps": [{"kind": "repeat", "repetitions": 2, "steps": [step("run")]}],
        },
    ):
        with pytest.raises(AppError, match="invalid_workout_definition"):
            parse_model(RunningWorkout, {"name": "Invalid", "steps": [bad]})


def test_approval_idempotency_expiry_and_exact_operation(tmp_path):
    manager, fake = setup(tmp_path)
    view = manager.preview(threshold(DAY), "mcp")
    ident = view["preview_id"]
    assert not fake.calls
    with pytest.raises(AppError, match="workout_approval_required"):
        manager.publish(ident, "create_schedule")
    approved(manager, view)
    with pytest.raises(AppError, match="workout_preview_mismatch"):
        manager.publish(ident, "create")
    result = manager.publish(ident, "create_schedule")
    assert (
        result["status"] == "succeeded" and result["verified"] and result["watch_sync"] == "unknown"
    )
    assert manager.publish(ident, "create_schedule")["status"] == "already_consumed"
    again = approved(manager, manager.preview(threshold(DAY), "mcp"))
    assert manager.publish(again, "create_schedule")["scheduling"] == "already_present"
    assert fake.calls == ["create", "schedule"]
    assert fake.reloads == 2  # interactive authentication and one saved token login
    expired = manager.preview(threshold(), "mcp")["preview_id"]
    manager.clock = lambda: NOW + timedelta(hours=1)
    with pytest.raises(AppError, match="workout_preview_expired"):
        manager.publish(expired, "create")


def test_creation_timeout_is_reconciled_and_calendar_failure_is_retried(tmp_path):
    manager, fake = setup(tmp_path)
    fake.create_timeout = True
    fake.schedule_error = AppError("workout_garmin_http_400", status=400)
    first = approved(manager, manager.preview(threshold(DAY), "mcp"))
    result = manager.publish(first, "create_schedule")
    assert result["status"] == "partial" and result["creation"] == "reconciled"
    assert result["workout_id"] == 100
    fake.schedule_error = None
    second = approved(manager, manager.preview(threshold(DAY), "mcp"))
    assert manager.publish(second, "create_schedule")["status"] == "succeeded"
    assert fake.calls == ["create", "schedule", "schedule"]


def test_scheduling_reuses_the_program_and_keeps_each_occurrences_notes(tmp_path):
    manager, fake = setup(tmp_path)
    original = threshold(DAY)
    first = manager.submit_workout("create_schedule", original)
    next_day = "2026-12-04"
    raw = threshold(next_day).model_dump()
    raw.update(
        name="threshold  3 × 6",
        description="Adjust recovery to today's conditions",
        purpose="Build threshold endurance",
        notes="Synthetic day-specific note",
    )
    raw["steps"][0]["intensity"] = "easy"
    revised = RunningWorkout.model_validate(raw)
    preview = manager.preview(revised, "website")
    assert preview["duplicate_candidates"] == [first["workout_id"]]
    second = manager.publish(approved(manager, preview), "create_schedule")
    assert second["status"] == "succeeded" and second["creation"] == "reused"
    assert first["workout_id"] == second["workout_id"]
    assert first["occurrence_id"] != second["occurrence_id"]
    assert fake.calls == ["create", "schedule", "schedule"]
    assert "Adjust recovery" not in fake.library[first["workout_id"]]["description"]

    with open_store(tmp_path) as store:
        original_row, revised_row = [
            json.loads(row["definition"])
            for row in store.db.execute("SELECT definition FROM workout_occurrences ORDER BY day")
        ]
    assert revised_row["name"] == original_row["name"] == original.name
    assert original_row["notes"] == "" and revised_row["notes"] == raw["notes"]
    assert revised_row["description"] == raw["description"]
    assert revised_row["purpose"] == raw["purpose"]
    assert revised_row["steps"][0]["intensity"] == "easy"

    plan = TrainingPlan.model_validate(
        {
            "name": "Repeat later",
            "start_date": "2026-12-05",
            "end_date": "2026-12-05",
            "workouts": [raw | {"scheduled_date": "2026-12-05"}],
        }
    )
    plan_preview = manager.preview_plan(plan, "website")
    assert plan_preview["entries"][0]["duplicate_candidates"] == [first["workout_id"]]
    assert manager.publish(approved(manager, plan_preview), "plan")["status"] == "succeeded"
    assert fake.calls.count("create") == 1

    raw["steps"][1]["steps"][0]["target"]["low"] = 273
    distinct = RunningWorkout.model_validate(raw | {"scheduled_date": "2026-12-06"})
    assert manager.preview(distinct, "website")["duplicate_candidates"] == []
    third = manager.submit_workout("create_schedule", distinct)
    assert third["status"] == "succeeded" and third["creation"] == "created"
    assert third["workout_id"] != first["workout_id"]


@pytest.mark.parametrize("operation", ["create_schedule", "schedule"])
def test_scheduling_backfills_legacy_distance_without_creating_a_workout(tmp_path, operation):
    manager, fake = setup(tmp_path)
    original = manager.submit_workout("create_schedule", threshold(DAY))
    ident = original["workout_id"]
    fake.library[ident].pop("estimatedDistanceInMeters")
    before = copy.deepcopy(fake.library[ident])
    next_day = "2026-12-04"

    if operation == "schedule":
        preview = manager.preview_mutation(operation, "mcp", workout_id=ident, day=next_day)
        result = manager.publish(approved(manager, preview), operation)
    else:
        result = manager.submit_workout(operation, threshold(next_day))
        assert result["creation"] == "reused"

    assert result["status"] == "succeeded" and result["workout_id"] == ident
    assert result["garmin_estimated_distance_m"] == 9177
    assert fake.calls == ["create", "schedule", "update", "schedule"]
    assert fake.library == {ident: before | {"estimatedDistanceInMeters": 9177}}


@pytest.mark.parametrize("reported", [None, 9200])
def test_publication_reports_distance_returned_by_garmin(tmp_path, monkeypatch, reported):
    manager, fake = setup(tmp_path)
    upload = fake.upload_workout

    def upload_with_server_distance(payload):
        assert payload["estimatedDistanceInMeters"] == 9177
        response = upload(payload)
        item = fake.library[response["workoutId"]]
        if reported is None:
            item.pop("estimatedDistanceInMeters")
        else:
            item["estimatedDistanceInMeters"] = reported
        return response

    monkeypatch.setattr(fake, "upload_workout", upload_with_server_distance)
    result = manager.submit_workout("create_schedule", threshold(DAY))
    assert result["status"] == "succeeded"
    assert result["estimated_distance_m"] == 9177
    assert result["garmin_estimated_distance_m"] == reported
    assert fake.calls == ["create", "schedule"]


def test_scheduling_preserves_verified_workout_if_garmin_refuses_distance(tmp_path, monkeypatch):
    manager, fake = setup(tmp_path)
    original = manager.submit_workout("create_schedule", threshold(DAY))
    ident = original["workout_id"]
    fake.library[ident].pop("estimatedDistanceInMeters")

    def reject_metadata(workout_id, payload):
        assert workout_id == ident and payload["estimatedDistanceInMeters"] == 9177
        fake.calls.append("update")
        raise AppError("workout_garmin_http_400", status=400)

    monkeypatch.setattr(fake, "update_workout", reject_metadata)
    result = manager.submit_workout("create_schedule", threshold("2026-12-04"))
    assert result["status"] == "succeeded" and result["workout_id"] == ident
    assert result["garmin_estimated_distance_m"] is None
    assert fake.calls == ["create", "schedule", "update", "schedule"]


def test_only_owned_occurrences_can_move_or_be_removed(tmp_path):
    manager, fake = setup(tmp_path)
    created = manager.publish(
        approved(manager, manager.preview(threshold(DAY), "mcp")), "create_schedule"
    )
    assert created["workout_id"] == 100 and created["occurrence_id"] == 200
    fake.library[101] = fake.library[100] | {"workoutId": 101, "description": "External Coach"}
    with pytest.raises(AppError, match="workout_not_managed"):
        manager.preview_mutation("delete", "mcp", workout_id=101)
    move = manager.preview_mutation("reschedule", "website", occurrence_id=200, day="2026-12-04")
    assert manager.publish(approved(manager, move), "reschedule")["verified"]
    remove = manager.preview_mutation("unschedule", "mcp", occurrence_id=200)
    with pytest.raises(AppError, match="workout_confirmation_incorrect"):
        manager.approve(remove["preview_id"], "approve")
    assert manager.publish(approved(manager, remove), "unschedule")["verified"]
    assert fake.library
    delete = manager.preview_mutation("delete", "mcp", workout_id=100)
    with pytest.raises(AppError, match="workout_approval_required"):
        manager.publish(delete["preview_id"], "delete", direct_mcp=True)
    assert manager.publish(approved(manager, delete), "delete")["verified"]
    assert set(fake.library) == {101}


def test_update_verifies_in_place_and_refuses_a_changed_external_definition(tmp_path):
    manager, fake = setup(tmp_path)
    original = approved(manager, manager.preview(threshold(), "mcp"))
    assert manager.publish(original, "create")["workout_id"] == 100
    fake.library[100].pop("estimatedDistanceInMeters")
    update = threshold().model_copy(update={"name": "Adjusted threshold"})
    preview = manager.preview_mutation("update", "website", workout_id=100, workout=update)
    result = manager.publish(approved(manager, preview), "update")
    assert result["verified"] and result["garmin_estimated_distance_m"] == 9177
    assert manager.details(100)["definition"]["name"] == "Adjusted threshold"
    assert fake.calls == ["create", "update"]
    fake.library[100]["workoutName"] = "Externally edited"
    preview = manager.preview_mutation("schedule", "mcp", workout_id=100, day=DAY)
    result = manager.publish(approved(manager, preview), "schedule")
    assert result["error"] == "workout_definition_changed_in_garmin"
    assert fake.calls == ["create", "update"]


def test_plan_continues_exact_approved_entries_and_records_partial_results(tmp_path):
    manager, fake = setup(tmp_path)
    plan = TrainingPlan.model_validate(
        {
            "name": "December",
            "start_date": DAY,
            "end_date": "2026-12-10",
            "rest_days": ["2026-12-09"],
            "workouts": [threshold(f"2026-12-0{day}").model_dump() for day in (3, 4, 5, 6)],
        }
    )
    view = manager.preview_plan(plan, "mcp")
    assert view["weeks"]["2026-11-30"]["workouts"] == 4
    identifier = approved(manager, view)
    first = manager.publish(identifier, "plan")
    assert first["status"] == "in_progress" and first["remaining"] == 1
    fake.schedule_error = AppError("workout_garmin_http_400", status=400)
    final = manager.continue_plan(identifier)
    assert final["status"] == "partial" and len(final["entries"]) == 4
    assert all(entry["garmin_estimated_distance_m"] == 9177 for entry in final["entries"])
    retry = manager.retry_plan(identifier, "mcp")
    assert [entry["date"] for entry in retry["entries"]] == ["2026-12-06"]
    assert fake.calls.count("create") == 1


def test_expired_session_and_rate_limit_are_redacted(tmp_path):
    manager, fake = setup(tmp_path)

    def denied(*a, **k):
        raise AppError("workout_reauthentication_required", status=401)

    fake.get_workouts = denied
    with pytest.raises(AppError, match="workout_reauthentication_required"):
        manager.list_workouts()
    assert manager.status()["reauthentication_required"]
    manager.authenticate("synthetic@example.invalid", "synthetic-password", lambda: "123456")
    fake.get_workouts = lambda *a, **k: (_ for _ in ()).throw(
        AppError("workout_garmin_rate_limited", status=429, retry_after=600)
    )
    with pytest.raises(AppError, match="workout_garmin_rate_limited"):
        manager.list_workouts()
    with pytest.raises(AppError, match="workout_garmin_backoff"):
        manager.list_workouts()
    assert "synthetic-secret" not in json.dumps(manager.status())


def test_legacy_migration_and_config_isolation(tmp_path, monkeypatch, capsys):
    import sqlite3

    with sqlite3.connect(tmp_path / "analyzer.sqlite3") as db:
        for number, migration in enumerate(MIGRATIONS[:11], 1):
            db.executescript(migration)
            db.execute(f"PRAGMA user_version={number}")
        db.execute("INSERT INTO meta VALUES ('kept','yes')")
    with open_store(tmp_path, write=True) as store:
        assert store.meta("kept") == "yes"
        assert store.db.execute("SELECT COUNT(*) FROM workout_requests").fetchone()[0] == 0
    monkeypatch.setenv("GRA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GRA_WORKOUTS_ENABLED", "1")
    monkeypatch.setenv("GRA_WORKOUTS_TIMEOUT", "broken")
    assert main(["workouts", "status"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["configuration_error"] == "invalid_GRA_WORKOUTS_TIMEOUT"
    )
    assert Config.load().timezone


def test_workout_completion_requires_recorded_name_and_step_evidence():
    workout = parse_model(
        RunningWorkout, {"name": "Steady", "steps": [step("run", "distance", 8000)]}
    )
    recorded = {
        "sport": "RUNNING",
        "name": "Steady",
        "steps": [{"duration_type": "DISTANCE", "duration": 8000}],
    }
    assert completed_candidate(workout, [recorded])
    assert not completed_candidate(workout, [recorded | {"name": "Another run"}])
    assert not completed_candidate(workout, [recorded | {"steps": []}])


def test_mcp_workout_preview_and_explicit_publication_share_the_same_definition(
    tmp_path, monkeypatch
):
    import asyncio
    import socket
    import sys

    from mcp.server.fastmcp import FastMCP
    from test_mcp import SOCKET_CONNECT

    from garmin_run_analyzer.workout_mcp import register_workout_tools

    service, fake = setup(tmp_path)
    server = FastMCP("Synthetic")
    register_workout_tools(server, service)

    async def verify():
        _, preview = await server.call_tool(
            "preview_running_workout",
            {
                "workout": threshold(DAY).model_dump(),
            },
        )
        identifier = preview["preview_id"]
        tools = {item.name: item for item in await server.list_tools()}
        assert {"get_training_plans", "save_training_plan"}.isdisjoint(tools)
        assert {
            "preview_training_plan",
            "publish_training_plan",
            "continue_training_plan",
            "preview_training_plan_retry",
        } <= tools.keys()
        assert tools["delete_workout"].annotations.destructiveHint
        assert tools["preview_running_workout"].annotations.readOnlyHint
        _, capabilities = await server.call_tool("get_supported_workout_sports", {})
        assert "gravel_cycling" in capabilities["sports"]["cycling"]["activity_types"]
        assert capabilities["sports"]["swimming"]["local_planning"]
        assert not capabilities["sports"]["swimming"]["garmin_calendar_scheduling"]
        assert not fake.calls
        _, outcome = await server.call_tool(
            "create_and_schedule_running_workout", {"preview_id": identifier}
        )
        assert outcome["status"] == "succeeded"
        _, saved = await server.call_tool(
            "save_weekly_training_routine",
            {
                "routine": {"sunday": "Lange duurloop"},
            },
        )
        assert saved["routine"]["sunday"] == "Lange duurloop"
        _, preferences = await server.call_tool(
            "save_training_preferences",
            {
                "preferences": {
                    "sport_references": {"running": {"preferred_target": "pace"}},
                    "training_ambition": 4,
                }
            },
        )
        assert (
            preferences["preferences"]["sport_references"]["running"]["preferred_target"] == "pace"
        )
        assert preferences["preferences"]["training_ambition"] == 4
        _, preferences = await server.call_tool("get_training_preferences", {})
        assert preferences["preferences"]["training_ambition"] == 4
        _, context = await server.call_tool("get_coaching_context", {})
        assert context["preferences"]["preferences"]["training_ambition"] == 4
        assert context["preferences"]["legacy_routine"]["sunday"] == "Lange duurloop"
        assert context["watch_sync"] == "unknown"
        _, today = await server.call_tool(
            "create_and_schedule_running_workout",
            {
                "workout": threshold().model_dump(),
            },
        )
        assert today["date"] == "2026-12-02" and today["status"] == "succeeded"
        assert fake.calls.count("create") == 1

    runner = asyncio.Runner()
    if sys.platform == "win32":
        with monkeypatch.context() as patch:
            patch.setattr(socket.socket, "connect", SOCKET_CONNECT)
            runner.get_loop()
    with runner:
        runner.run(verify())


def test_routine_persists_and_only_updates_explicit_weekdays(tmp_path):
    from garmin_run_analyzer.workout_model import WeeklyTrainingRoutine

    manager, fake = setup(tmp_path, authenticate=False)
    assert manager.weekly_routine()["routine"] == {}
    manager.save_weekly_routine(
        WeeklyTrainingRoutine(monday="Rowing or an easy run", sunday="Long run")
    )
    reloaded = WorkoutManager(manager.cfg, lambda: NOW)
    updated = reloaded.save_weekly_routine(WeeklyTrainingRoutine(tuesday="Rest", monday=None))
    assert updated["routine"] == {"sunday": "Long run", "tuesday": "Rest"}
    assert not fake.calls and fake.reloads == 0


def test_direct_plan_publishes_running_and_keeps_cross_training_local(tmp_path):
    manager, fake = setup(tmp_path)
    plan = TrainingPlan.model_validate(
        {
            "name": "First week",
            "start_date": "2026-11-30",
            "end_date": "2026-12-06",
            "workouts": [threshold(DAY).model_dump()],
            "rest_days": ["2026-12-01"],
            "other_sessions": [{"date": "2026-11-30", "activity": "Rowing"}],
        }
    )
    result = manager.submit_plan(plan)
    assert result["status"] == "succeeded"
    assert fake.calls == ["create", "schedule"]
    scheduled = manager.scheduled(plan.start_date, plan.end_date)
    assert [entry["activity"] for entry in scheduled["local_sessions"]] == ["Rowing", "rest"]
    assert [entry["date"] for entry in scheduled["workouts"]] == [DAY]


def test_replacement_verifies_new_occurrence_before_removing_the_old_one(tmp_path):
    manager, fake = setup(tmp_path)
    original = manager.submit_workout("create_schedule", threshold(DAY))
    old_id = original["occurrence_id"]
    alternative = threshold(DAY).model_copy(update={"name": "Alternative workout"})
    fake.schedule_error = AppError("workout_garmin_http_400", status=400)
    failed = manager.submit_replacement(old_id, alternative)
    assert failed["status"] == "partial" and old_id in fake.calendar
    assert "unschedule" not in fake.calls
    fake.schedule_error = None
    result = manager.submit_replacement(old_id, alternative)
    assert result["replacement"] == "replaced"
    assert result["garmin_estimated_distance_m"] == 9177
    assert old_id not in fake.calendar and len(fake.calendar) == 1
    assert set(fake.library) == {original["workout_id"], result["workout_id"]}
    replay = manager.submit_replacement(old_id, alternative)
    assert replay["replacement"] == "already_replaced" and fake.calls.count("unschedule") == 1


def test_replacement_refuses_external_occurrences_and_ambiguous_dates(tmp_path):
    manager, fake = setup(tmp_path)
    original = manager.submit_workout("create_schedule", threshold(DAY))
    fake.calendar[999] = {
        "workoutScheduleId": 999,
        "calendarDate": DAY,
        "workout": {"workoutId": 900},
    }
    with pytest.raises(AppError, match="workout_occurrence_not_managed"):
        manager.submit_replacement(999, threshold(DAY))
    result = manager.submit_replacement(
        original["occurrence_id"], threshold(DAY).model_copy(update={"name": "Another"})
    )
    assert result["error"] == "workout_calendar_conflict"
    assert fake.calls == ["create", "schedule"]


def test_replacement_retry_reuses_the_new_occurrence_if_removal_was_unconfirmed(
    tmp_path, monkeypatch
):
    manager, fake = setup(tmp_path)
    original = manager.submit_workout("create_schedule", threshold(DAY))
    alternative = threshold(DAY).model_copy(update={"name": "Easy instead"})

    def reject_removal(ident):
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(fake, "unschedule_workout", reject_removal)
        first = manager.submit_replacement(original["occurrence_id"], alternative)
    assert first["status"] == "partial" and first["calendar_verified"]
    assert len(fake.calendar) == 2
    retry = manager.submit_replacement(original["occurrence_id"], alternative)
    assert retry["status"] == "succeeded" and retry["occurrence_id"] == first["occurrence_id"]
    assert list(fake.calendar) == [retry["occurrence_id"]]
    assert fake.calls.count("schedule") == 2
