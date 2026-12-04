from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aerobic_data import easy, ride, row, store_activity, store_run
from test_dashboard import configure, request
from test_workouts import setup

from garmin_run_analyzer.aerobic import performance, period_rows
from garmin_run_analyzer.config import AppError, Config
from garmin_run_analyzer.mcp_server import RunReports
from garmin_run_analyzer.records import (
    EFFORTS_VERSION,
    efforts,
    garmin_records,
    normalize_garmin_records,
    personal_records,
    refresh_garmin_records,
)
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.worker import Worker

ZONE = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 12, 2, 17, tzinfo=UTC)


def minutes(values: list[dict], key: str = "speed_mps", covered: float = 60) -> list[dict]:
    return [
        {"offset_s": 60 * index, "values": {key: value}, "covered_s": {key: covered}}
        for index, value in enumerate(values)
        if value is not None
    ]


def test_distance_efforts_use_continuous_minutes_and_standard_distances():
    bins = minutes([3.0] * 20 + [4.0] * 30 + [3.0] * 50)
    found = efforts(bins, 60, "running")["distance_s"]
    assert found["5000"] == pytest.approx(1250, abs=1)  # 5 km at 4 m/s inside the fast part.
    assert "16093.44" in found and "1609.344" in found
    assert "1000" not in found  # 1 km would span fewer than five minutes.
    paused = minutes([4.0] * 15 + [None] + [4.0] * 15)
    assert "10000" not in efforts(paused, 60, "running")["distance_s"]  # A pause ends the effort.
    jump = minutes([3.0] * 10 + [25.0] + [3.0] * 10)
    assert efforts(jump, 60, "running")["distance_s"]["1609.344"] == pytest.approx(536.4, abs=1)
    partial = [{**item, "covered_s": {"speed_mps": 40}} for item in minutes([4.0] * 30)]
    assert efforts(partial, 60, "running")["distance_s"] == {}


def test_power_efforts_include_coasting_and_need_complete_recordings():
    bins = minutes([250.0] * 10 + [0.0] * 2 + [250.0] * 30, key="power_w")
    found = efforts(bins, 60, "cycling")["power_w"]
    assert found["300"] == 250 and found["1200"] == 250
    assert "3600" not in found
    coasting = minutes([250.0, 0.0] * 30, key="power_w")
    assert efforts(coasting, 60, "cycling")["power_w"]["1200"] == 125  # Zeros count.
    gaps = [{**item, "covered_s": {"power_w": 30}} for item in minutes([250.0] * 30, key="power_w")]
    assert efforts(gaps, 60, "cycling")["power_w"] == {}
    rowing = efforts(minutes([4.0] * 40), 60, "rowing")
    assert rowing["distance_m"]["1800"] == 7200 and "3600" not in rowing["distance_m"]
    assert rowing["distance_s"]["2000"] == 500


def test_records_separate_sources_periods_and_environments(tmp_path):
    config = Config(data=tmp_path)
    store_run(config, 1, datetime(2026, 3, 1, 8, tzinfo=UTC), easy(60, 3.4, 142))
    store_run(config, 2, datetime(2026, 11, 1, 8, tzinfo=UTC), easy(40, 3.1, 142))
    store_run(
        config,
        3,
        datetime(2026, 11, 8, 8, tzinfo=UTC),
        easy(40, 3.6, 142, kind="treadmill_running"),
    )
    store_run(config, 4, datetime(2026, 10, 4, 8, tzinfo=UTC), easy(25, 3.5, 160))
    with open_store(tmp_path, write=True) as store, store.db:
        store.db.execute(
            "UPDATE training_analysis SET payload=json_set(payload,'$.race',json('true')) WHERE activity_id=4"
        )
        store.db.execute(
            "UPDATE activities SET metrics=json_set(metrics,'$.distance_m',5020,'$.elapsed_s',1430) WHERE id=4"
        )
    with open_store(tmp_path, write=True) as store:
        Worker(config, store, None, lambda _: None).update_efforts()
    with open_store(tmp_path) as store:
        rows = store.record_rows()
    result = personal_records(
        rows, ZONE, "running", "outdoor", date(2026, 11, 1), date(2026, 11, 30)
    )
    records = {item["key"]: item for item in result["records"]}
    five = records["distance_5000"]
    assert five["all_time"]["source"] == "race_result" and five["all_time"]["value"] == 1430
    assert five["period"]["activity_id"] == 2 and five["period"]["source"] == "best_effort"
    assert records["longest_distance"]["all_time"]["activity_id"] == 1
    assert all(item["all_time"]["activity_id"] != 3 for item in records.values())
    indoor = personal_records(rows, ZONE, "running", "indoor", date(2026, 1, 1), date(2026, 12, 1))
    assert {item["all_time"]["activity_id"] for item in indoor["records"]} == {3}
    assert result["history_since"] == "2026-03-01" and result["pending_calculations"] == 0

    garmin = {
        "fetched": NOW.timestamp(),
        "records": [
            {
                "type_id": 3,
                "activity_type": "running",
                "value": 1500.0,
                "unit": "s",
                "activity_id": 1,
            },
            {
                "type_id": 1,
                "activity_type": "running",
                "value": 240.0,
                "unit": "s",
                "activity_id": None,
            },
            {
                "type_id": 3,
                "activity_type": "running",
                "value": 1200.0,
                "unit": "s",
                "activity_id": 3,
            },
        ],
    }
    merged = personal_records(
        rows, ZONE, "running", "outdoor", date(2026, 1, 1), date(2026, 12, 1), garmin
    )
    records = {item["key"]: item for item in merged["records"]}
    # The Garmin record is authoritative; the faster local race stays visible as a calculation.
    assert records["distance_5000"]["all_time"]["source"] == "garmin_record"
    assert records["distance_5000"]["all_time"]["value"] == 1500.0
    assert records["distance_5000"]["calculated"]["value"] == 1430
    assert records["distance_1000"]["all_time"]["linked"] is False
    assert records["distance_1000"]["all_time"]["date"] is None


def test_worker_caches_efforts_incrementally_and_recalculates_corrections(tmp_path):
    config = Config(data=tmp_path)
    for index in range(3):
        store_run(
            config, 10 + index, datetime(2026, 11, 1 + index, 8, tzinfo=UTC), easy(40, 3.2, 142)
        )
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, None, lambda _: None)
        assert worker.update_efforts(limit=2) == 2
        assert worker.update_efforts() == 1 and worker.update_efforts() == 0
        saved = json.loads(
            store.db.execute(
                "SELECT efforts FROM activity_efforts WHERE activity_id=11"
            ).fetchone()[0]
        )
        assert saved["distance_s"]["5000"] == pytest.approx(5000 / 3.2, rel=0.03)
    store_run(
        config, 11, datetime(2026, 11, 2, 8, tzinfo=UTC), easy(40, 3.5, 142)
    )  # Corrected import.
    with open_store(tmp_path, write=True) as store:
        assert [row["id"] for row in store.pending_efforts(EFFORTS_VERSION, 10)] == [11]
        assert Worker(config, store, None, lambda _: None).update_efforts() == 1
        saved = json.loads(
            store.db.execute(
                "SELECT efforts FROM activity_efforts WHERE activity_id=11"
            ).fetchone()[0]
        )
        assert saved["distance_s"]["5000"] == pytest.approx(5000 / 3.5, rel=0.03)
        assert store.db.execute("SELECT count(*) FROM training_analysis").fetchone()[0] == 3


def test_garmin_records_are_validated_synchronised_and_kept_on_failure(tmp_path):
    raw = [
        {"typeId": 3, "activityType": "running", "value": 1290.5, "activityId": 77},
        {"typeId": 12, "activityType": "cycling", "value": 310},
        {"typeId": "3", "value": 1},
        {"typeId": 4, "activityType": "running", "value": True},
        "invalid",
    ]
    types = [{"id": 3, "key": "pr.label.run.5km", "sport": "RUNNING"}, {"id": 12, "key": "pr.x"}]
    records = normalize_garmin_records(raw, types)
    assert records == [
        {
            "type_id": 3,
            "type_key": "pr.label.run.5km",
            "sport": "RUNNING",
            "activity_type": "running",
            "value": 1290.5,
            "unit": "s",
            "activity_id": 77,
        },
        {
            "type_id": 12,
            "type_key": "pr.x",
            "sport": "cycling",
            "activity_type": "cycling",
            "value": 310.0,
            "unit": None,  # The library does not document the unit of other record types.
            "activity_id": None,
        },
    ]
    assert normalize_garmin_records({"records": raw}, types) is None

    service, fake = setup(tmp_path)
    calls = []
    fake.get_personal_record_types = lambda: types
    fake.get_personal_record = lambda include_history=None, months=None: (
        calls.append(include_history) or raw
    )
    refresh_garmin_records(service)
    assert calls == [True]
    with open_store(tmp_path) as store:
        saved = garmin_records(store)
    assert saved["records"] == records and saved["fetched"] == NOW.timestamp()

    def failing(**_):
        raise RuntimeError("synthetic outage")

    fake.get_personal_record = failing
    with pytest.raises(AppError):  # The worker catches it and keeps the saved records.
        refresh_garmin_records(service)
    fake.get_personal_record = lambda include_history=None, months=None: {"unexpected": True}
    refresh_garmin_records(service)
    with open_store(tmp_path) as store:
        assert garmin_records(store)["records"] == records  # Earlier records are preserved.
    delattr(fake, "get_personal_record")
    refresh_garmin_records(service)  # An older library without the method changes nothing.


def multisport(tmp_path):
    config = Config(data=tmp_path)
    first = datetime(2026, 8, 3, 7, tzinfo=UTC)
    for index in range(12):
        when = first + timedelta(days=7 * index)
        store_activity(
            config,
            100 + index,
            when,
            ride(70, 175 + 2 * index, 145 - 0.8 * index, seed=index),
            ftp=230 + index,
        )
        store_activity(
            config,
            200 + index,
            when + timedelta(hours=3),
            ride(50, 200, 140, seed=index, kind="indoor_cycling"),
        )
        store_activity(
            config,
            300 + index,
            when + timedelta(days=1),
            ride(60, 260, 140, seed=index, kind="e_bike_fitness"),
        )
        store_activity(
            config,
            400 + index,
            when + timedelta(days=2),
            row(40, 3.9 + 0.01 * index, 138, seed=index),
        )
        store_activity(
            config,
            500 + index,
            when + timedelta(days=3),
            row(40, 4.0, 138, seed=index, power=False, kind="rowing"),
        )
    return config


def test_cycling_and_rowing_use_the_shared_analysis(tmp_path):
    multisport(tmp_path)
    with open_store(tmp_path) as store:
        rows = period_rows(store, ZONE, date(2026, 8, 1), date(2026, 11, 30), "cycling")
    road = performance(rows, ZONE, "cycling", "outdoor")
    assert road["counts"]["activities_evaluated"] == 12  # Indoor and e-bike rides stay apart.
    assert road["trends"]["power_at_heart_rate"]["status"] == "improving"
    assert road["trends"]["heart_rate_at_power"]["status"] == "improving"
    assert road["assessment"] == "improving"
    assert performance(rows, ZONE, "cycling", "indoor")["counts"]["activities_evaluated"] == 12
    assert all(
        performance(rows, ZONE, "cycling", place)["counts"]["activities_evaluated"] != 24
        for place in ("outdoor", "mountain", "indoor")
    )
    erg = performance(rows, ZONE, "rowing", "indoor")
    assert erg["trends"]["power_at_heart_rate"]["status"] == "improving"
    assert erg["trends"]["pace_at_stroke_rate"]["status"] == "improving"
    assert "pace_at_heart_rate" not in erg["series"]  # Reliable power makes it redundant.
    water = performance(rows, ZONE, "rowing", "outdoor")
    assert water["counts"]["power_at_heart_rate"] == 0
    assert (
        water["counts"]["pace_at_heart_rate"] == 12 and water["counts"]["heart_rate_at_pace"] == 12
    )
    assert any("rowing_machine" in item for item in erg["limitations"])


def test_cycling_decoupling_is_independent_and_power_is_required(tmp_path):
    config = Config(data=tmp_path)
    store_activity(config, 1, NOW, ride(70, 200, 140, stops=[(2100, 120)]))
    store_activity(config, 2, NOW + timedelta(days=1), ride(70, 200, 140))
    store_activity(config, 3, NOW + timedelta(days=2), ride(70, 200, 140, power=False))
    with open_store(tmp_path) as store:
        rows = period_rows(store, ZONE, NOW.date(), NOW.date() + timedelta(days=3), "cycling")
    report = performance(rows, ZONE, "cycling", "outdoor")
    assert report["counts"]["eligible_efficiency_activities"] == 2
    assert report["counts"]["decoupling"] == 1  # Only the uninterrupted ride.
    assert report["exclusions"] == {"no_steady_segment": 1}


def test_website_and_mcp_show_the_same_multisport_results(tmp_path, monkeypatch):
    config = multisport(tmp_path)
    now = datetime(2026, 11, 1, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with open_store(tmp_path, write=True) as store:
        Worker(config, store, None, lambda _: None).update_efforts()
    with open_store(tmp_path) as store:
        rows = period_rows(store, ZONE, date(2026, 8, 4), date(2026, 11, 1), "cycling")
    expected = performance(rows, ZONE, "cycling", "outdoor")
    result = RunReports(config, clock=lambda: now).get_performance_history(
        "cycling", None, None, None
    )
    assert result["period"] == {"start_date": "2026-08-04", "end_date": "2026-11-01"}
    assert result["performance"]["counts"] == expected["counts"]
    assert result["performance"]["trends"] == expected["trends"]
    observations = result["performance"]["observations"]["power_at_heart_rate"]
    assert len(observations) == expected["counts"]["power_at_heart_rate"]
    records = {item["key"]: item for item in result["personal_records"]["records"]}
    assert records["power_1200"]["unit"] == "W" and records["ftp"]["all_time"]["value"] == 241
    assert records["power_1200"]["all_time"]["source"] == "best_effort"
    with pytest.raises(AppError, match="invalid_performance"):
        RunReports(config, clock=lambda: now).get_performance_history(
            "cycling", "trail", None, None
        )

    with configure(tmp_path, monkeypatch) as server:
        page = request(server, "/performance?period=rolling90&date=2026-11-01&sport=cycling")[2]
        eligible = expected["counts"]["eligible_efficiency_activities"]
        assert (
            f"{eligible} vergelijkbare activiteiten" in page
            and "<h2>Persoonlijke records</h2>" in page
        )
        assert "Vastgelegde FTP" in page and "Beste 20 minuten vermogen per rit" in page
        assert 'href="/activities/' in page and "Conditie en afstand" not in page
        assert '<option value="rowing">Roeien</option>' in page
        assert 'value="running"' not in page  # Only sports with recorded activities are offered.
        switched = request(server, "/performance?sport=rowing&surface=mountain&date=2026-11-01")
        assert switched[0] == 200 and "Roeimachine" in switched[2]
        assert request(server, "/performance?sport=swimming")[0] == 400
        english = request(
            server, "/performance?period=rolling90&date=2026-11-01&sport=rowing&lang=en"
        )[2]
        assert "Personal records" in english and "Pace at similar stroke rate" in english
        running = request(server, "/performance?period=rolling90&date=2026-11-01")[2]
        assert "Aerobe efficiëntie" in running and "Conditie en afstand" in running


def test_coaching_context_includes_compact_records_and_multisport_trends(tmp_path):
    from garmin_run_analyzer.planner_review import coaching_context

    multisport(tmp_path)
    service, _ = setup(tmp_path)
    service.clock = lambda: datetime(2026, 11, 1, 12, tzinfo=UTC)
    with open_store(tmp_path, write=True) as store:
        Worker(service.cfg, store, SimpleNamespace(), lambda _: None).update_efforts()
    context = coaching_context(service, "2026-11-01")["performance_and_records"]
    cycling = context["cycling"]["outdoor"]
    assert cycling["performance"]["assessment"] == "improving"
    assert "observations" not in cycling["performance"]
    assert all("period" not in item for item in cycling["personal_records"]["records"])
    assert "mountain" not in context["cycling"] and "indoor" in context["rowing"]


def test_worker_synchronises_garmin_records_daily_and_after_new_activities(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    clock = [NOW]
    service.clock = lambda: clock[0]
    calls = []
    fake.get_personal_record_types = list
    fake.get_personal_record = lambda include_history=None, months=None: calls.append(1) or []
    fake.get_calendar_events = lambda start, end: []
    fake.get_primary_event = lambda: None
    monkeypatch.setattr("garmin_run_analyzer.worker.WorkoutManager", lambda *_: service)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(service.cfg, store, None, lambda _: None, clock=service.clock)
        worker.refresh_planner()
        worker.refresh_planner()
        assert len(calls) == 1  # Not on every cycle.
        store_run(service.cfg, 5, NOW + timedelta(minutes=30), easy(30, 3.0, 140))
        clock[0] = NOW + timedelta(hours=2)
        worker.refresh_planner()
        assert len(calls) == 2  # A newer activity triggers an earlier synchronisation.
        clock[0] = NOW + timedelta(hours=27)
        worker.refresh_planner()
        assert len(calls) == 3
