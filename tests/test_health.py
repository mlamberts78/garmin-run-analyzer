from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from garmin_run_analyzer.config import AppError, Config
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.health import HealthReports, calendar_days, partition_day
from garmin_run_analyzer.health_data import DATASETS, HISTORY_DATASETS, normalize_health
from garmin_run_analyzer.mcp_server import RunReports
from garmin_run_analyzer.store import MIGRATIONS, open_store
from garmin_run_analyzer.util import process_lock

NOW = datetime(2026, 11, 30, 16, tzinfo=UTC)
TODAY = NOW.date()
ZONE = ZoneInfo("Europe/Amsterdam")


def sample_for(dataset, day):
    iso = day.isoformat()
    if dataset == "weight":
        return {
            "summaryDate": iso,
            "latestWeight": {
                "weight": 73.4,
                "bodyFat": 18.5,
                "muscleMass": 32600,
                "timestampGMT": f"{iso}T06:00:00Z",
            },
        }
    if dataset == "daily_summary":
        return {
            "calendarDate": iso,
            "source": "garmin",
            "displayName": "ignored-private-name",
            "heartRate": {"restingValue": 43, "minValue": 43, "maxValue": 156},
            "movement": {"steps": {"value": 0, "goal": 9000, "distanceInMeters": 0}},
            "stress": {"avgLevel": 0, "maxLevel": 53},
            "bodyBattery": {"latestValue": 40, "maxValue": 95},
            "respiration": {
                "avgValue": 13,
                "latestValue": 15,
                "latestTimestampGmt": f"{iso}T12:12:00",
            },
            "pulseOx": {"avgValue": 96},
        }
    if dataset == "hrv":
        return {
            "calendarDate": iso,
            "lastNightAvg": 39 if day == TODAY else 47,
            "weeklyAvg": 45,
            "status": "BALANCED",
            "createTimeStamp": f"{iso}T07:55:00",
            "baseline": {"balancedLow": 41, "balancedUpper": 58, "ignored": 99},
        }
    if dataset == "sleep":
        return {
            "calendarDate": iso,
            "sleepWindowConfirmed": True,
            "sleepEndTimestampGMT": f"{iso}T07:45:00",
            "sleepTimeSeconds": 27600,
            "deepSleepSeconds": 6000,
            "remSleepSeconds": 0,
            "napTimeSeconds": 900,
            "sleepScores": {"overall": {"value": 79}},
            "kidSleepNote": "ignored-sleep-note",
        }
    if dataset == "hrv_night":
        return {"hrvSummary": {"calendarDate": iso}, "sleepEndTimestampGMT": f"{iso}T07:45:00"}
    if dataset == "vo2_max":
        return {
            "generic": {"calendarDate": iso, "vo2MaxPreciseValue": 53.7},
            "cycling": {"calendarDate": iso, "vo2MaxValue": 52},
        }
    if dataset == "heart_rate":
        return {
            "calendarDate": {"localDate": iso},
            "restingHeartRate": 51 if day == TODAY else 48,
            "lastSevenDaysAvgRestingHeartRate": 49,
            "minHeartRate": 43,
            "maxHeartRate": 156,
            "heartRateValueDescriptors": [
                {"index": 1, "key": "timestamp"},
                {"index": 0, "key": "heartrate"},
            ],
            "heartRateValues": [
                [52, f"{iso}T08:40:00Z"],
                [132, f"{iso}T08:59:00Z"],
                [151, f"{iso}T09:10:00Z"],
                [86, f"{iso}T10:40:00Z"],
                [None, f"{iso}T11:00:00Z"],
            ],
        }
    if dataset == "body_battery":
        return {
            "date": iso,
            "charged": 60,
            "drained": 55,
            "bodyBatteryValueDescriptorDTOList": [
                {
                    "bodyBatteryValueDescriptorIndex": 0,
                    "bodyBatteryValueDescriptorKey": "timestamp",
                },
                {
                    "bodyBatteryValueDescriptorIndex": 1,
                    "bodyBatteryValueDescriptorKey": "bodyBatteryLevel",
                },
            ],
            "bodyBatteryValuesArray": [
                [
                    int(datetime.combine(day, datetime.min.time(), UTC).timestamp() * 1000),
                    48,
                    "ignored-discarded",
                ]
            ],
        }
    return {
        "calendarDate": iso,
        "averageSpO2": 96,
        "lowestSpO2": 93,
        "latestSpO2": 97,
        "latestSpO2TimestampGMT": f"{iso}T10:45:00",
    }


class SyntheticHealth:
    def __init__(self):
        self.calls = []
        self.now = NOW
        self.error = None
        self.missing = set()

    @contextmanager
    def connect(self, _config, _wait):
        yield self

    def health(self, dataset, start, end):
        self.calls.append((dataset, start, end))
        if self.error:
            raise self.error
        if dataset in self.missing:
            return {}
        rows = [sample_for(dataset, day) for day in calendar_days(start, end)]
        if dataset in {"hrv_night", "heart_rate", "pulse_ox"}:
            rows = rows[0]
        if dataset == "weight":
            rows = {"dailyWeightSummaries": rows}
        return normalize_health(dataset, rows, start, end, ZONE)


def setup(directory: Path):
    source = SyntheticHealth()
    report = HealthReports(
        Config(data=directory),
        source.connect,
        lambda: source.now,
        lambda _: {"source": "unavailable", "report": None},
    )
    return source, report


def test_daily_health_preserves_zero_and_source_and_caches_only_allowlisted_data(tmp_path):
    source, report = setup(tmp_path)
    source.missing.add("pulse_ox")
    daily = report.get_daily_health(None)
    day = daily["day"]
    assert day["day_in_progress"] and day["date"] == TODAY.isoformat()
    assert (
        day["values"]["steps"] == day["values"]["sleep_rem"] == day["values"]["stress_average"] == 0
    )
    assert day["values"]["resting_heart_rate"] == 51
    assert day["values"]["resting_or_min_heart_rate"] == 43
    assert day["values"]["hrv_baseline_balanced_high"] == 58
    assert day["values"]["vo2_max_generic"] == 53.7
    assert day["values"]["sleep_score"] == 79
    assert day["values"]["weight_kg"] == 73.4
    assert day["values"]["body_fat_pct"] == 18.5
    assert day["values"]["muscle_mass_kg"] == 32.6
    assert day["series"]["heart_rate"]["points"][1] == ["2026-11-30T08:59:00+00:00", 132]
    assert day["series"]["body_battery"]["points"][0][1] == 48
    assert day["datasets"]["pulse_ox"]["status"] == "missing"
    assert daily["metric_definitions"]["hrv_nightly_average"]["unit"] == "ms"
    assert daily["metric_definitions"]["body_fat_pct"]["unit"] == "%"
    assert daily["metric_definitions"]["muscle_mass_kg"]["unit"] == "kg"
    assert "weigh_in_version" not in day
    assert (
        daily["unsupported_metrics"]["training_readiness"] == "not_exposed_by_garmin_personal_api"
    )
    assert "spo2_report_average" in daily["missing_metrics"]
    assert "steps" not in daily["missing_metrics"]
    assert len(source.calls) == len(DATASETS)
    assert report.get_daily_health(None) == daily
    assert len(source.calls) == len(DATASETS)
    with open_store(tmp_path) as store:
        stored = [
            row["payload"]
            for row in store.cached_health("Europe/Amsterdam", day["date"], day["date"])
        ]
    assert "ignored-" not in json.dumps(stored) + json.dumps(daily)


def test_history_batches_all_ninety_days_and_refreshes_only_new_dates(tmp_path):
    source, report = setup(tmp_path)
    start = TODAY - timedelta(days=89)
    history = report.get_health_history(start.isoformat(), TODAY.isoformat())
    batch_count = len(HISTORY_DATASETS) * 3
    assert len(history["days"]) == 90 and len(source.calls) == batch_count
    assert all((last - first).days == 29 for _, first, last in source.calls)
    assert history["statistics"]["hrv_nightly_average"]["sample_count"] == 90
    assert history["statistics"]["weight_kg"]["mean"] == 73.4
    assert history["statistics"]["body_fat_pct"]["sample_count"] == 90
    assert history["statistics"]["muscle_mass_kg"]["mean"] == 32.6
    assert history["statistics"]["hrv_nightly_average"]["recent_minus_earlier"] < 0
    assert history["days"][0]["datasets"]["heart_rate"]["status"] == "not_requested"
    assert "series" not in history["days"][0]
    for length in (7, 14, 28):
        subset = report.get_health_history(
            (TODAY - timedelta(days=length - 1)).isoformat(), TODAY.isoformat()
        )
        assert len(subset["days"]) == length
    assert len(source.calls) == batch_count
    source.now += timedelta(minutes=6)
    report.get_health_history(start.isoformat(), TODAY.isoformat())
    assert len(source.calls) == batch_count + len(HISTORY_DATASETS) and all(
        first == last == TODAY for _, first, last in source.calls[batch_count:]
    )
    with pytest.raises(AppError, match="invalid_health_date_range"):
        report.get_health_history((start - timedelta(days=1)).isoformat(), TODAY.isoformat())
    with pytest.raises(AppError, match="future_health_date"):
        report.get_daily_health((TODAY + timedelta(days=1)).isoformat())


def test_recovery_uses_prior_personal_baselines_and_actual_training_volume(tmp_path):
    source, report = setup(tmp_path)
    now = NOW.timestamp()
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover(
            Run(1, "running", NOW - timedelta(days=1), {"timer_s": 1800, "distance_m": 5000}), now
        )
        store.discover_activity(
            Activity(2, "walking", NOW - timedelta(days=1), {"timer_s": 600, "distance_m": 1000}),
            now,
        )
        store.discover(Run(3, "running", NOW, {"timer_s": 3000, "distance_m": 10000}), now)
    recovery = report.get_recovery_status(None, 28)
    assert recovery["comparisons"]["hrv_nightly_average"]["baseline_sample_count"] == 28
    assert recovery["comparisons"]["hrv_nightly_average"]["difference_from_baseline"] == -8
    assert recovery["comparisons"]["resting_heart_rate"]["difference_from_baseline"] == 3
    assert recovery["recent_sleep"]["sleep_score"]["mean"] == 79
    assert recovery["recent_training_volume"]["timer_s"] == 2400
    assert recovery["recent_training_volume"]["running_distance_m"] == 5000
    assert len([call for call in source.calls if call[0] == "heart_rate"]) == 29
    report.get_recovery_status(None, 28)
    assert len([call for call in source.calls if call[0] == "heart_rate"]) == 29


def test_training_context_separates_measurement_and_cache_time(tmp_path):
    source, report = setup(tmp_path)
    activity_start = NOW.replace(hour=9)
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover_activity(
            Activity(2, "walking", activity_start, {"timer_s": 1500, "elapsed_s": 1800}),
            NOW.timestamp(),
        )
    source.now = activity_start - timedelta(minutes=1)
    report.get_daily_health(None)
    source.now = activity_start + timedelta(hours=7)
    context = report.get_training_context(2, 7)
    assert context["activity"]["start_time"] == "2026-11-30T10:00:00+01:00"
    assert context["activity"]["end_time"] == "2026-11-30T10:30:00+01:00"
    assert context["activity"]["average_pace_s_per_km"] is None
    assert context["activity"]["heart_rate_zones"] is None
    assert len(context["prior_days"]) == 7
    day = context["activity_day"]
    assert any(item["values"].get("heart_rate") == 132 for item in day["before_start"])
    assert any(item["values"].get("sleep_score") == 79 for item in day["before_start"])
    weigh_in = next(
        item for item in day["before_start"] if item["timestamp_basis"] == "weight_measured_at"
    )
    assert weigh_in["values"] == {"weight_kg": 73.4, "body_fat_pct": 18.5, "muscle_mass_kg": 32.6}
    assert any(
        item["values"].get("hrv_nightly_average") == 39
        and item["timestamp_basis"] == "hrv_sleep_end"
        for item in day["before_start"]
    )
    assert day["whole_day_or_unknown_time"]["hrv_7_day_average"] == 45
    assert any(item["values"].get("heart_rate") == 151 for item in day["during_activity"])
    assert any(item["values"].get("heart_rate") == 86 for item in day["after_end"])
    assert day["whole_day_or_unknown_time"]["steps"] == 0
    assert day["whole_day_or_unknown_time"]["nap_duration"] == 900
    assert day["datasets_cached_before_start"] == []
    daily = report.get_daily_health(None)["day"]
    unknown_end = partition_day(daily, activity_start, None)
    assert unknown_end["after_end"] == [] and unknown_end["at_or_after_start_end_unknown"]


def test_activity_tools_expose_cycling_measurements_and_recording(tmp_path):
    _, health = setup(tmp_path)
    ride = Activity(100, "virtual_ride", NOW - timedelta(hours=2), {"distance_m": 20000})
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover_activity(ride, NOW.timestamp())
        store.finish_activity(
            ride.id,
            {
                "metrics": {"cycling_cadence_rpm": 93, "speed_mps": 11},
                "partial": False,
                "warnings": [],
                "laps": [
                    {
                        "index": 1,
                        "offset_s": 0,
                        "source": "garmin_fit",
                        "metrics": {"cycling_cadence_rpm": 94},
                    }
                ],
                "time_series": {
                    "bin_s": 60,
                    "bins": [
                        {
                            "offset_s": 0,
                            "values": {"cycling_cadence_rpm": 92},
                            "covered_s": {"cycling_cadence_rpm": 60},
                        }
                    ],
                },
            },
            (None, None),
        )
        store.save_training_analysis(
            ride.id,
            NOW.timestamp(),
            {
                "matched_laps": [{"step": 0, "cycling_cadence_rpm": 94}],
                "zones": {
                    "sport": "CYCLING",
                    "fetched": NOW.timestamp(),
                    "floors": [95, 110, 125, 145, 165],
                    "seconds": [0, 0, 0, 50, 10, 0],
                    "timer_s": 90,
                },
            },
        )
    listed = RunReports(Config(data=tmp_path)).list_recent_activities(10, "virtual_ride")[
        "activities"
    ][0]
    assert listed["sport"] == "cycling" and listed["activity_type"] == "virtual_ride"
    assert listed["cycling_cadence_rpm"] == 93
    result = health.get_training_context(ride.id, 1)["activity"]
    assert result["sport"] == "cycling" and result["recording_status"] == "available"
    assert result["recording"]["laps"][0]["metrics"]["cycling_cadence_rpm"] == 94
    assert result["recording"]["time_series"]["bins"][0]["values"]["cycling_cadence_rpm"] == 92
    assert result["workout_execution"]["matched_laps"][0]["cycling_cadence_rpm"] == 94
    assert result["heart_rate_zones"] == {
        "profile": "CYCLING",
        "profile_checked_at": NOW.isoformat(),
        "zone_floors_bpm": [95, 110, 125, 145, 165],
        "recorded_seconds": [0, 0, 0, 50, 10, 0],
        "timer_s": 90,
    }


def test_backoff_and_failed_refresh_keep_stale_values_and_share_the_worker_lock(tmp_path):
    source, report = setup(tmp_path)
    report.get_daily_health(None)
    source.now += timedelta(minutes=6)
    source.error = AppError("garmin_http_429", status=429, retry_after=90)
    with process_lock(tmp_path / ".worker.lock"):
        busy = report.get_daily_health(None)
    assert busy["warnings"] == ["worker_lock_busy"]
    assert busy["day"]["datasets"]["daily_summary"]["status"] == "stale"
    assert len(source.calls) == len(DATASETS)
    failed = report.get_daily_health(None)
    assert failed["retry_after_seconds"] == 90
    assert failed["day"]["values"]["steps"] == 0
    assert failed["day"]["datasets"]["daily_summary"]["error"] == "garmin_http_429"
    again = report.get_daily_health(None)
    assert again["warnings"] == ["garmin_backoff"] and len(source.calls) == len(DATASETS) + 1


def test_weight_uses_latest_daily_measurement_without_filling_gaps():
    end = TODAY.isoformat()
    before = (TODAY - timedelta(days=1)).isoformat()
    earlier = (TODAY - timedelta(days=2)).isoformat()
    raw = {
        "dailyWeightSummaries": [
            {"summaryDate": earlier, "latestWeight": {"weight": 0}},
            {
                "summaryDate": before,
                "allWeightMetrics": [
                    {"weight": 73450, "timestampGMT": f"{before}T08:00:00Z", "bodyFat": 16},
                    {"weight": 73400, "muscleMass": 32.6, "timestampGMT": f"{before}T07:00:00Z"},
                    {"weight": 75, "calendarDate": end, "timestampGMT": f"{end}T10:00:00Z"},
                ],
            },
            {
                "summaryDate": end,
                "latestWeight": {
                    "weight": 73.25,
                    "timestampGMT": f"{end}T09:30:00Z",
                    "bodyFat": 0,
                    "muscleMass": 75,
                    "bmi": 22,
                },
            },
        ],
        "previousDateWeight": {"calendarDate": earlier, "weight": 72},
        "totalAverage": {"weight": 74},
    }
    weights = normalize_health("weight", raw, TODAY - timedelta(days=2), TODAY, ZONE)
    assert list(weights) == [before, end]
    assert weights[before]["values"] == {
        "weight_kg": 73.45,
        "body_fat_pct": 16,
        "muscle_mass_kg": 32.6,
    }
    assert weights[before]["timestamps"]["muscle_mass_measured_at"] == f"{before}T07:00:00+00:00"
    assert weights[end]["values"] == {"weight_kg": 73.25}
    assert weights[end]["timestamps"] == {"weight_measured_at": f"{end}T09:30:00+00:00"}


def test_individual_weigh_ins_use_latest_time_on_each_local_date():
    before = TODAY - timedelta(days=1)
    measured = datetime.combine(before, time(23, 30), UTC)
    after_midnight = int(measured.timestamp() * 1000)
    raw = [
        {"weight": 73450, "timestampGMT": after_midnight, "bodyFat": 16},
        {"weight": 73.1, "calendarDate": TODAY.isoformat(), "timestampGMT": measured.isoformat()},
        {"weight": 71, "calendarDate": TODAY.isoformat()},
        {"weight": 73.8, "timestampGMT": f"{before}T06:00:00Z"},
        {"weight": 0, "calendarDate": (before - timedelta(days=1)).isoformat()},
    ]
    weights = normalize_health("weight", raw, before - timedelta(days=1), TODAY, ZONE)
    assert set(weights) == {before.isoformat(), TODAY.isoformat()}
    assert weights[before.isoformat()]["values"] == {"weight_kg": 73.8}
    assert weights[TODAY.isoformat()]["values"] == {"weight_kg": 73.45, "body_fat_pct": 16}
    assert weights[TODAY.isoformat()]["timestamps"] == {
        "weight_measured_at": measured.isoformat(),
        "body_fat_measured_at": measured.isoformat(),
    }


def test_weigh_in_local_date_does_not_invent_an_observation_timestamp():
    local_date = int(datetime.combine(TODAY, time(23), UTC).timestamp() * 1000)
    raw = [{"date": local_date, "weight": 74, "bodyFat": 18.5, "muscleMass": 32600}]
    report = normalize_health("weight", raw, TODAY, TODAY, ZONE)[TODAY.isoformat()]
    assert report["values"]["muscle_mass_kg"] == 32.6
    assert report["timestamps"] == {}


def test_body_composition_refreshes_legacy_weight_cache_without_losing_saved_weight(tmp_path):
    source, report = setup(tmp_path)
    day = (TODAY - timedelta(days=2)).isoformat()
    payload = json.dumps({"values": {"weight_kg": 74.2}, "timestamps": {}, "series": {}})
    with open_store(tmp_path, write=True) as store, store.db:
        store.save_health([(ZONE.key, day, "weight", NOW.timestamp(), payload)])

    source.missing.add("weight")
    history = report.get_health_history(day, day)
    assert history["days"][0]["values"]["weight_kg"] == 74.2
    assert history["days"][0]["datasets"]["weight"]["status"] == "stale"
    assert history["statistics"]["muscle_mass_kg"]["sample_count"] == 0
    source.missing.clear()
    report.get_health_history(day, day)
    history = report.get_health_history(day, day)
    assert history["days"][0]["values"]["muscle_mass_kg"] == 32.6
    assert [dataset for dataset, _, _ in source.calls].count("weight") == 2


def test_upgrade_discards_cached_weight_misses_and_keeps_saved_measurements(tmp_path):
    day, before = TODAY.isoformat(), (TODAY - timedelta(days=1)).isoformat()
    payload = json.dumps({"values": {"weight_kg": 74.2}, "timestamps": {}, "series": {}})
    previous_version = 8  # First health-cache schema before the cached weight cleanup.
    with closing(sqlite3.connect(tmp_path / "analyzer.sqlite3")) as db, db:
        db.executescript("\n".join(MIGRATIONS[:previous_version]))
        db.execute(f"PRAGMA user_version={previous_version}")
        db.executemany(
            "INSERT INTO health_cache VALUES (?,?,?,?,?)",
            [
                (ZONE.key, day, "weight", NOW.timestamp(), None),
                (ZONE.key, day, "hrv", NOW.timestamp(), None),
                (ZONE.key, before, "weight", NOW.timestamp(), payload),
            ],
        )
    with open_store(tmp_path, write=True) as store:
        assert {
            (row["dataset"], row["payload"]) for row in store.cached_health(ZONE.key, before, day)
        } == {
            ("hrv", None),
            ("weight", payload),
        }
