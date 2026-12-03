from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

import pytest
from conftest import START, synthetic_fit

from garmin_run_analyzer import cli
from garmin_run_analyzer.cli import main
from garmin_run_analyzer.config import AppError, Config
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.health_data import HISTORY_DATASETS
from garmin_run_analyzer.sports import activity_sport
from garmin_run_analyzer.store import MIGRATIONS, open_store
from garmin_run_analyzer.training import workout_steps, zone_settings
from garmin_run_analyzer.util import (
    ARCHIVE_REQUEST,
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    SYNC_CLAIM,
    SYNC_REQUEST,
    health_request_path,
    history_request_path,
    process_lock,
    run_retry_path,
    training_request_path,
    utcnow,
    zone_request_path,
)
from garmin_run_analyzer.worker import ARCHIVE_STEP_SECONDS, Worker


class Source:
    def __init__(self):
        self.runs = []
        self.error = None
        self.bad_file = None
        self.downloads = []
        self.requested = []
        self.details_count = 0
        self.workout_requests = []
        self.missing = set()

    def list_activities(self, start, end):
        self.requested.append((start, end))
        if self.error:
            raise self.error
        return sorted(
            (run for run in self.runs if start <= run.start <= end), key=lambda r: (r.start, r.id)
        )

    def details(self, activity_id, *, activity_kind=None):
        self.details_count += 1
        details = {"heart_rate_bpm": 140}
        if activity_kind is None:
            details["cadence_spm"] = 173
        return details

    def run_details(self, activity_id):
        return self.details(activity_id), {
            "activity_lthr": self.activity_lactate_threshold(activity_id),
            "race": False,
        }

    def activity_lactate_threshold(self, activity_id):
        return None

    def heart_rate_zones(self):
        return {}, {}

    def workouts(self, activity_id):
        self.workout_requests.append(activity_id)
        return []

    def download(self, activity_id):
        self.downloads.append(activity_id)
        if self.bad_file == "missing" or activity_id in self.missing:
            raise AppError("garmin_http_404", status=404)
        if self.bad_file == "corrupt":
            return b"not a fit file"
        activity = next(run for run in self.runs if run.id == activity_id)
        sport = activity_sport(activity.kind, isinstance(activity, Run))
        return synthetic_fit(activity.start, sport=sport)


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


def test_synthetic_ingest_repoll_and_restart(tmp_path):
    cfg = Config(data=tmp_path, secrets=tmp_path)
    clock, src = Clock(START), Source()
    historic = Run(1, "running", START - timedelta(days=1), {"distance_m": 5000})
    src.runs = [historic]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, lambda _: None, clock)
        assert worker.bootstrap(42) == 1
        assert src.downloads == []
        clock.now += timedelta(hours=1)
        src.runs += [
            Run(2, "running", START + timedelta(minutes=3), {}),
            Run(3, "treadmill_running", START + timedelta(minutes=10), {}),
        ]
        assert worker.once()
        assert src.downloads == [2, 3, 1]  # New runs first, then the historical summary.
        previous_watermark = store.meta("watermark")
        assert worker.bootstrap(42) == 0 and previous_watermark == store.meta("watermark")
    with open_store(tmp_path, write=True) as store:
        clock.now += timedelta(hours=1)
        worker = Worker(cfg, store, src, lambda _: None, clock)
        src.runs.append(Run(4, "track_running", START - timedelta(days=2), {}))
        assert worker.once()  # A newly uploaded older run falls inside the overlap.
        assert src.downloads == [2, 3, 1, 4]
        latest = json.loads((tmp_path / "exports" / "3.json").read_text())
        assert latest["history"]["windows"][0]["run_count"] == 2


def test_history_refresh_corrects_virtual_type_and_keeps_run_volume_separate(tmp_path):
    cfg = Config(data=tmp_path)
    clock, source = Clock(START), Source()
    earlier = START - timedelta(days=3)
    source.runs = [Run(1, "running", earlier, {"distance_m": 5000})]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, lambda _: None, clock)
        assert worker.bootstrap(42) == 1
        original = json.loads(store.run_payload(1))
        source.runs = [
            Run(1, "virtual_run", earlier, {"distance_m": 5000}),
            Activity(2, "indoor_rowing", earlier + timedelta(hours=1), {"distance_m": 2000}),
        ]
        assert worker.bootstrap(42) == 1
        refreshed = json.loads(store.run_payload(1))
        assert refreshed == {**original, "activity_type": "virtual_run"}
        assert json.loads((store.exports / "1.json").read_text()) == refreshed
        assert store.run_payload(2) is None
        assert store.activity_summary(2)["kind"] == "indoor_rowing"
        assert worker.bootstrap(42) == 0
        assert source.downloads == []

        clock.now += timedelta(hours=1)
        source.runs += [
            Activity(3, "walking", START + timedelta(minutes=5), {"timer_s": 900}),
            Run(4, "treadmill_running", START + timedelta(minutes=15), {}),
        ]
        assert worker.once()
        assert source.downloads == [4, 3, 1, 2]  # New activities before historical summaries.
        assert [row["id"] for row in store.recent_activities(10, 0, include_other=True)] == [
            4,
            3,
            2,
            1,
        ]
        assert [row["id"] for row in store.recent_activities(10, 0)] == [4, 1]
        assert json.loads(store.run_payload(4))["history"]["windows"][0]["run_count"] == 1


def test_activity_summary_upgrades_to_full_or_partial_through_detail_requests(tmp_path):
    config = Config(data=tmp_path, grace=0)
    clock = Clock(START + timedelta(hours=1))
    source = Source()
    source.runs = [
        Activity(1, "walking", START, {"distance_m": 300}),
        Activity(2, "indoor_rowing", START, {"stroke_rate_spm": 27}),
    ]
    source.missing = {2}
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, source, lambda _: None, clock)
        assert worker.bootstrap(42) == 2
        assert store.activity_summary(1)["payload"] is None
        run_retry_path(tmp_path, 1).touch()
        worker.process_dashboard_requests()
        full = json.loads(store.activity_summary(1)["payload"])
        assert not full["partial"] and len(full["time_series"]["bins"]) == 2
        assert full["metrics"]["distance_m"] == 300
        assert all(
            key not in json.dumps(full) for key in ("position_lat", "cadence_spm", "step_length_m")
        )
        # The automatic backfill enriches the remaining summary in the same step.
        assert source.downloads == [1, 2]
        rowing = store.activity_summary(2)
        partial = json.loads(rowing["payload"])
        assert partial["partial"] and "fit_unavailable" in partial["warnings"]
        assert partial["metrics"]["stroke_rate_spm"] == 27
        assert rowing["import_error"] == "garmin_http_404"
        assert rowing["details_retry_at"] is None
        assert source.downloads == [1, 2]


def test_training_analysis_reuses_zones_and_matches_fit_laps_to_workout_steps(tmp_path):
    config = Config(data=tmp_path)
    clock = Clock(START + timedelta(hours=1))

    class TrainingSource(Source):
        zone_calls = 0
        workout_calls = 0
        fallback_lthr = None

        def heart_rate_zones(self):
            self.zone_calls += 1
            return zone_settings(
                [
                    {
                        "sport": "RUNNING",
                        "lactateThresholdHeartRateUsed": 160,
                        "maxHeartRateUsed": 181,
                        "restingHeartRateUsed": 52,
                        **{
                            f"zone{i}Floor": floor
                            for i, floor in enumerate((90, 110, 130, 145, 165), 1)
                        },
                    }
                ]
            )

        def activity_lactate_threshold(self, activity_id):
            return self.fallback_lthr

        def workouts(self, activity_id):
            self.workout_calls += 1
            return workout_steps(
                [
                    {
                        "sport": "RUNNING",
                        "steps": [
                            {
                                "stepIndex": 0,
                                "durationType": "TIME",
                                "durationValue": 60,
                                "targetType": "SPEED",
                                "targetValue": 0,
                                "targetValueLow": 2.8,
                                "targetValueHigh": 3.2,
                                "notes": "discard this private note",
                            },
                            {
                                "stepIndex": 1,
                                "durationType": "REPEAT_UNTIL_STEPS_CMPLT",
                                "durationValue": 0,
                                "targetValue": 2,
                            },
                        ],
                    }
                ]
            )

        def download(self, activity_id):
            return synthetic_fit(START, workout_laps=True)

        def details(self, activity_id, *, activity_kind=None):
            return {"activity_training_load": 82.4}

    source = TrainingSource()
    source.runs = [Run(7, "running", START, {"distance_m": 360})]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, source, lambda _: None, clock)
        assert worker.bootstrap(42) == 1
        marker = training_request_path(tmp_path, 7)
        marker.touch()
        worker.process_dashboard_requests()
        report = store.training_analysis(7)
        assert not marker.exists() and report["errors"] == {}
        assert report["zones"]["seconds"] == [0, 0, 0, 60, 60, 0]
        assert report["friel"] == {
            "lthr_bpm": 160,
            "effective": clock.now.astimezone(ZoneInfo("Europe/Amsterdam")).isoformat(),
            "confidence": "estimated",
            "max_bpm": 181,
            "resting_bpm": 52,
            "source": "garmin_profile",
            "floors": [136, 144, 152, 160, 165, 170],
            "seconds": [0, 60, 60, 0, 0, 0, 0],
            "timer_s": 120,
        }
        assert [lap["step"] for lap in report["matched_laps"]] == [0, 0]
        assert report["matched_laps"][0]["pace_s_per_km"] == 333.33
        assert "private note" not in json.dumps(report)
        assert "friel" not in json.loads(store.run_payload(7))
        assert (
            json.loads(store.run_payload(7))["metrics"]["activity_training_load"]["value"] == 82.4
        )
        marker.touch()
        worker.process_dashboard_requests()
        assert source.zone_calls == 1
        assert source.workout_calls == 3  # Request, automatic summary import, repeated request.
        zones = zone_request_path(tmp_path, 7)
        zones.touch()
        worker.process_dashboard_requests()
        assert not zones.exists() and source.zone_calls == 1 and source.workout_calls == 3
        rechecked = store.training_analysis(7)
        assert (
            rechecked["workouts"] == report["workouts"]
            and rechecked["matched_laps"] == report["matched_laps"]
        )
        source.fallback_lthr = 165
        snapshot = json.loads(store.meta("heart_rate_zones_snapshot"))
        del snapshot["running_reference"]["lthr_bpm"]
        with store.db:
            store.set_meta("heart_rate_zones_snapshot", json.dumps(snapshot))
        zones.touch()
        worker.process_dashboard_requests()
        fallback = store.training_analysis(7)["friel"]
        assert fallback["lthr_bpm"] == 165 and fallback["source"] == "garmin_activity"
        assert fallback["seconds"] == [60, 0, 60, 0, 0, 0, 0]


def test_normal_import_saves_zone_time_without_another_fit_download(tmp_path):
    class RunSource(Source):
        def activity_lactate_threshold(self, activity_id):
            return 160

    source = RunSource()
    clock = Clock(START)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(Config(data=tmp_path), store, source, lambda _: None, clock)
        assert worker.bootstrap(42) == 0
        source.runs = [Run(7, "running", START + timedelta(minutes=1), {})]
        clock.now += timedelta(hours=1)
        assert worker.once()
        report = store.training_analysis(7)
        assert (
            report["friel"]["effective"]
            == source.runs[0].start.astimezone(ZoneInfo("Europe/Amsterdam")).isoformat()
        )
        assert sum(report["friel"]["seconds"]) > 0
        assert source.downloads == [7]
        marker = zone_request_path(tmp_path, 7)
        marker.touch()
        worker.process_training_request()
        assert not marker.exists() and source.downloads == [7]
        assert store.training_analysis(7)["friel"] == report["friel"]
        assert "activity_lthr" not in json.loads(store.run_payload(7))


def test_failed_listing_watermark_gap_and_bootstrap_gate(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GRA_DATA_DIR", str(tmp_path))
    assert main(["once"]) == 1
    assert "bootstrap_required" in capsys.readouterr().err
    assert not (tmp_path / "analyzer.sqlite3").exists()
    clock, src = Clock(START), Source()
    cfg = Config(data=tmp_path)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, lambda _: None, clock)
        worker.bootstrap(42)
        old = store.meta("watermark")
        clock.now += timedelta(days=120)
        src.error = AppError("unstable_activity_pagination")
        assert not worker.once()
        assert store.meta("watermark") == old
        assert store.status(clock.now.timestamp())["lookback_gap"]
        assert src.requested[-1][0] == clock.now - timedelta(days=cfg.lookback)
        src.error = None
        assert worker.once()
        assert store.meta("watermark") != old


def test_compose_watch_bootstraps_only_empty_state(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GRA_DATA_DIR", str(tmp_path))
    source = Source()
    source.runs = [Run(41, "running", utcnow() - timedelta(hours=2), {"distance_m": 5000})]

    @contextmanager
    def client(*_):
        yield source

    def stop_after_cycle(self, seconds):
        if seconds:
            raise cli.Stopped()

    monkeypatch.setattr(cli, "garmin_client", client)
    monkeypatch.setattr(cli.Stop, "wait", stop_after_cycle)
    assert main(["watch"]) == 1
    assert capsys.readouterr().err.strip() == "bootstrap_required"
    source.error = AppError("garmin_http_403", status=403)
    assert main(["watch", "--bootstrap-if-needed"]) == 0
    with open_store(tmp_path) as store:
        state = store.status(utcnow().timestamp())
        assert not state["initialized"]
        assert state["recent_errors"][0]["code"] == "garmin_http_403"

    source.error = None
    assert main(["watch", "--bootstrap-if-needed"]) == 0
    assert json.loads(capsys.readouterr().out) == {"bootstrap_added": 1}
    assert main(["watch", "--bootstrap-if-needed"]) == 0
    assert capsys.readouterr().out == ""
    with open_store(tmp_path) as store:
        state = store.status(utcnow().timestamp())
        assert state["initialized"] and state["counts"]["stored"] == 1
    assert source.downloads == [41]  # The first scheduled cycle enriches the summary.


def test_watch_processes_dashboard_requests_during_poll_sleep(tmp_path, monkeypatch):
    cfg = Config(data=tmp_path, poll=900, batch=2)
    clock, source = Clock(START), Source()
    source.runs = [Run(i, "running", START - timedelta(days=4 - i), {}) for i in (1, 2, 3)]
    with open_store(tmp_path, write=True) as store:
        Worker(cfg, store, source, lambda _: None, clock).bootstrap(42)
    clock.now += timedelta(minutes=1)

    @contextmanager
    def client(*_):
        yield source

    waits = []

    def wait(_, seconds):
        if seconds <= 0:
            return
        waits.append(seconds)
        clock.now += timedelta(seconds=seconds)
        if len(waits) == 1:
            (tmp_path / ENRICHMENT_REQUEST).touch()
            history_request_path(tmp_path, 90).touch()
        else:
            raise cli.Stopped()

    monkeypatch.setattr(cli, "garmin_client", client)
    monkeypatch.setattr(cli, "Worker", lambda *args: Worker(*args, clock=clock))
    monkeypatch.setattr(cli, "monotonic", lambda: (clock.now - START).total_seconds())
    monkeypatch.setattr(cli.Stop, "wait", wait)
    with pytest.raises(cli.Stopped):
        cli.watch(cfg, cli.Stop())

    assert waits == [cli.REQUEST_CHECK_SECONDS, cli.REQUEST_CHECK_SECONDS]
    assert len(source.requested) == 3  # Bootstrap, scheduled listing, and manual history.
    assert source.downloads == [3, 2, 1]
    status = cli.read_status(cfg)
    assert status["requests"] == {"details": False, "history": [], "sync": False}
    assert status["counts"]["awaiting_details"] == 0


@pytest.mark.parametrize(
    "pause",
    [
        AppError("garmin_http_429", status=429, retry_after=3),
        AppError("health_refresh_time_budget"),
    ],
)
def test_watch_resumes_health_sync_without_waiting_for_next_poll(tmp_path, monkeypatch, pause):
    cfg = Config(data=tmp_path, poll=900)
    clock, source = Clock(START), Source()
    with open_store(tmp_path, write=True) as store:
        Worker(cfg, store, source, lambda _: None, clock).bootstrap(42)
    calls = []

    class HealthSource:
        def health(self, dataset, start, end):
            calls.append(dataset)
            if len(calls) == 2:
                raise pause
            return {}

    @contextmanager
    def client(*_):
        yield source

    @contextmanager
    def health_client(*_):
        yield HealthSource()

    marker = health_request_path(tmp_path, START.date(), 7)
    marker.touch()
    seen_waiting = False

    def wait(_, seconds):
        nonlocal seen_waiting
        if seconds <= 0:
            return
        if not marker.exists():
            raise cli.Stopped()
        assert clock.now < START + timedelta(seconds=10), "Health request did not resume"
        with open_store(tmp_path) as store:
            progress = json.loads(store.meta("health_sync_result"))
        assert progress["state"] == "waiting" and progress["retry_at"] > clock.now.timestamp()
        seen_waiting = True
        clock.now += timedelta(seconds=seconds)

    monkeypatch.setattr(cli, "garmin_client", client)
    monkeypatch.setattr(
        cli, "Worker", lambda *args: Worker(*args, clock=clock, health_source=health_client)
    )
    monkeypatch.setattr(cli, "utcnow", clock)
    monkeypatch.setattr(cli, "monotonic", lambda: (clock.now - START).total_seconds())
    monkeypatch.setattr(cli.Stop, "wait", wait)
    with pytest.raises(cli.Stopped):
        cli.watch(cfg, cli.Stop())

    assert seen_waiting and not marker.exists()
    assert calls[:3] == ["weight", "daily_summary", "daily_summary"] and calls.count("weight") == 1
    assert len(source.requested) == 2  # Bootstrap and the first scheduled listing.
    with open_store(tmp_path) as store:
        assert json.loads(store.meta("health_sync_result"))["state"] == "complete"


def test_three_year_archive_resumes_and_retries_only_unchecked_data(tmp_path):
    cfg = Config(data=tmp_path)
    clock, source = Clock(START), Source()
    older = START - timedelta(days=800)
    recent = START - timedelta(days=10)
    source.runs = [
        Run(7, "running", older, {"aerobic_training_effect": 3.2}),
        Activity(8, "walking", older, {"anaerobic_training_effect": 0.0}),
        Run(9, "running", recent, {"anaerobic_training_effect": 2.3}),
    ]
    activity_calls = source.requested
    calls = []
    blocked = True
    rate_limited = False

    class HealthSource:
        def health(self, dataset, start, end):
            nonlocal rate_limited
            calls.append((dataset, start, end))
            if not rate_limited:
                rate_limited = True
                raise AppError("garmin_http_429", status=429, retry_after=10)
            if blocked and dataset == "sleep" and start <= older.date() <= end:
                raise AppError("garmin_http_400", status=400)
            if dataset == "daily_summary" and start <= older.date() <= end:
                return {
                    older.date().isoformat(): {
                        "values": {"steps": 5000},
                        "timestamps": {},
                        "series": {},
                    }
                }
            return {}

    @contextmanager
    def health_client(*_):
        yield HealthSource()

    def step():
        with open_store(tmp_path, write=True) as store:
            worker = Worker(cfg, store, source, lambda _: None, clock, health_source=health_client)
            worker.process_archive()
            return json.loads(store.meta("archive_result"))

    with open_store(tmp_path, write=True) as store:
        Worker(cfg, store, source, lambda _: None, clock).bootstrap(42)
        source.runs[-1] = Run(
            9, "running", recent, {"aerobic_training_effect": 3.8, "anaerobic_training_effect": 1.0}
        )
        with store.db:
            store.save_health(
                [(cfg.timezone, START.date().isoformat(), "daily_summary", START.timestamp(), None)]
            )
    marker = tmp_path / ARCHIVE_REQUEST
    marker.touch()
    assert any(path == marker for path, _ in cli.dashboard_requests(tmp_path))
    waiting = step()
    assert waiting["state"] == "waiting" and waiting["retry_at"] == START.timestamp() + 10
    assert waiting["start"] == "2023-10-25" and waiting["end"] == "2026-10-25"
    assert step() == waiting and len(calls) == 1
    clock.now += timedelta(seconds=10)
    for _ in range(40):
        progress = step()
        if not marker.exists():
            break
        clock.now += timedelta(seconds=ARCHIVE_STEP_SECONDS)
    assert progress["state"] == "partial" and not marker.exists()
    assert progress["activities_added"] == 2 and progress["activities_until"] == progress["start"]
    assert progress["health"]["daily_summary"] == {"saved": 1, "empty": 1096, "unchecked": 0}
    assert progress["health"]["sleep"]["unchecked"] == 30
    assert progress["health_errors"] == {"sleep": "garmin_http_400"}
    assert all(
        (end - start).days < 30 and (dataset != "daily_summary" or end < START.date())
        for dataset, start, end in calls
    )
    _, *archive_activity_calls = activity_calls
    assert archive_activity_calls[0][1] == START
    assert archive_activity_calls[-1][0].date() == date(2023, 10, 25)
    assert all(
        next_end == previous_start
        for (previous_start, _), (_, next_end) in pairwise(archive_activity_calls)
    )
    count = len(activity_calls)
    blocked = False
    calls.clear()
    marker.touch()
    for _ in range(40):
        progress = step()
        if not marker.exists():
            break
        clock.now += timedelta(seconds=ARCHIVE_STEP_SECONDS)
    assert progress["state"] == "complete" and not marker.exists()
    assert [dataset for dataset, _, _ in calls] == ["sleep"]
    assert len(activity_calls) == count
    assert set(progress["health"]) == set(HISTORY_DATASETS)
    with open_store(tmp_path) as store:
        assert store.meta("watermark") == str(START.timestamp())
        assert (
            json.loads(store.run_payload(7))["metrics"]["aerobic_training_effect"]["value"] == 3.2
        )
        assert json.loads(store.activity_summary(8)["metrics"])["anaerobic_training_effect"] == 0.0
        run = json.loads(store.run_payload(9))
        assert run["metrics"]["aerobic_training_effect"] == {"value": 3.8, "source": "garmin_rest"}
        assert run["metrics"]["anaerobic_training_effect"]["value"] == 2.3
    marker.touch()
    assert step() == progress and not marker.exists()


def test_default_retention_preserves_old_archive_entries(tmp_path, monkeypatch):
    monkeypatch.delenv("RETENTION_DAYS", raising=False)
    cfg = Config.load()
    assert cfg.retain == 0
    clock, source = Clock(START), Source()
    source.runs = [Run(2, "running", START - timedelta(days=10), {})]
    cfg = Config(data=tmp_path)
    with open_store(tmp_path, write=True) as store:
        Worker(cfg, store, source, lambda _: None, clock).bootstrap(42)
        clock.now += timedelta(days=3650)
        assert Worker(cfg, store, source, lambda _: None, clock).once()
        assert store.run_payload(2)
        clock.now += timedelta(days=181)
        assert Worker(
            Config(data=tmp_path, retain=180), store, source, lambda _: None, clock
        ).once()
        assert store.run_payload(2) is None


def test_watch_processes_archive_blocks_between_regular_polls(tmp_path, monkeypatch):
    cfg = Config(data=tmp_path, poll=900)
    clock, source = Clock(START), Source()
    with open_store(tmp_path, write=True) as store:
        Worker(cfg, store, source, lambda _: None, clock).bootstrap(42)
    (tmp_path / ARCHIVE_REQUEST).touch()

    class HealthSource:
        def health(self, dataset, start, end):
            return {}

    @contextmanager
    def client(*_):
        yield source

    @contextmanager
    def health_client(*_):
        yield HealthSource()

    def wait(_, seconds):
        if seconds <= 0:
            return
        if len(source.requested) >= 4:
            raise cli.Stopped()
        assert clock.now < START + timedelta(seconds=10), "Archive waited for the scheduled poll"
        clock.now += timedelta(seconds=seconds)

    monkeypatch.setattr(cli, "garmin_client", client)
    monkeypatch.setattr(
        cli, "Worker", lambda *args: Worker(*args, clock=clock, health_source=health_client)
    )
    monkeypatch.setattr(cli, "utcnow", clock)
    monkeypatch.setattr(cli, "monotonic", lambda: (clock.now - START).total_seconds())
    monkeypatch.setattr(cli.Stop, "wait", wait)
    with pytest.raises(cli.Stopped):
        cli.watch(cfg, cli.Stop())

    _, _, first, second = source.requested
    assert first[0] == second[1] and clock.now < START + timedelta(seconds=10)


@pytest.mark.parametrize("failure", ["missing", "corrupt"])
def test_partial_fit_grace_and_immutable_details(tmp_path, failure):
    cfg = Config(data=tmp_path, grace=120)
    src, clock = Source(), Clock(START)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, lambda _: None, clock)
        worker.bootstrap(42)
        clock.now += timedelta(minutes=3)
        src.runs = [Run(1, "running", clock.now, {"distance_m": 2000})]
        src.bad_file = failure
        assert not worker.once()
        assert not (tmp_path / "exports" / "1.json").exists()
        clock.now += timedelta(seconds=60)
        assert not worker.once()
        clock.now += timedelta(seconds=60)
        assert not worker.once()
        assert src.details_count == 1
        record = json.loads((tmp_path / "exports" / "1.json").read_text())
        assert record["partial"] is True and "fit_unavailable" in record["warnings"]
        assert worker.once() and src.downloads == [1, 1, 1]


def test_failed_enrichment_keeps_summary_during_retry_grace(tmp_path):
    cfg = Config(data=tmp_path, grace=60)
    clock, source = Clock(START), Source()
    source.runs = [Run(1, "running", START - timedelta(days=1), {"distance_m": 5000})]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, lambda _: None, clock)
        worker.bootstrap(42)
        original = store.run_payload(1)
        source.bad_file = "missing"
        assert store.queue_enrichment(clock.now.timestamp()) == 1
        assert not worker.once()
        assert store.run_payload(1) == original
        clock.now += timedelta(minutes=2)
        assert not worker.once()
        result = json.loads(store.run_payload(1))
        assert result["partial"] and "fit_unavailable" in result["warnings"]
        assert result["metrics"]["distance_m"]["value"] == 5000


def test_enrichment_request_survives_failed_queue_write(tmp_path, monkeypatch):
    cfg = Config(data=tmp_path)
    clock, source = Clock(START), Source()
    source.runs = [Run(1, "running", START - timedelta(days=1), {})]
    request = tmp_path / ENRICHMENT_REQUEST
    claim = tmp_path / ENRICHMENT_CLAIM

    def interrupted(_):
        raise OSError("synthetic queue interruption")

    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, lambda _: None, clock)
        worker.bootstrap(42)
        request.touch()
        with monkeypatch.context() as patch:
            patch.setattr(store, "queue_enrichment", interrupted)
            with pytest.raises(OSError, match="synthetic queue interruption"):
                worker.once()
        assert claim.is_file() and not request.exists()
        assert store.enrichable_count() == 1

    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, lambda _: None, clock)
        assert worker.once()
        assert not claim.exists() and not request.exists()
        assert source.downloads == [1]
        assert not json.loads(store.run_payload(1))["partial"]


def test_export_replay_after_write_failure(tmp_path, monkeypatch):
    cfg = Config(data=tmp_path)
    clock, src = Clock(START), Source()
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, lambda _: None, clock)
        worker.bootstrap(42)
        clock.now += timedelta(minutes=5)
        src.runs = [Run(9, "running", clock.now, {})]

        def interrupted(*_):
            raise OSError("synthetic export interruption")

        with monkeypatch.context() as patch:
            patch.setattr("garmin_run_analyzer.store.atomic_write", interrupted)
            with pytest.raises(OSError, match="synthetic export interruption"):
                worker.once()
        status = store.status(clock.now.timestamp())
        assert status["counts"]["awaiting_export"] == 1
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, lambda _: None, clock)


def test_fit_arrives_during_grace_period(tmp_path):
    cfg = Config(data=tmp_path, grace=3600)
    src, clock = Source(), Clock(START)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, lambda _: None, clock)
        worker.bootstrap(42)
        clock.now += timedelta(minutes=3)
        src.runs = [Run(1, "running", clock.now, {})]
        src.bad_file = "missing"
        assert not worker.once()
        src.bad_file = None
        clock.now += timedelta(minutes=2)
        assert worker.once()
        payload = json.loads((tmp_path / "exports" / "1.json").read_text())
        assert not payload["partial"] and src.details_count == 1


def test_historical_import_replays_and_keeps_newer_runs_for_normal_poll(tmp_path):
    config = Config(data=tmp_path)
    clock, source = Clock(START), Source()
    old_run = Run(1, "running", START - timedelta(days=75), {"distance_m": 5000})
    new_run = Run(2, "running", START + timedelta(minutes=1), {})
    source.runs = [old_run, new_run]
    request = history_request_path(tmp_path, 90)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, source, lambda _: None, clock)
        worker.bootstrap(42)
        clock.now += timedelta(minutes=10)
        request.touch()
        source.error = AppError("garmin_http_429", status=429, retry_after=60)
        worker.process_dashboard_requests()
        assert request.exists() and store.meta("watermark") == str(START.timestamp())
        assert (
            store.status(clock.now.timestamp())["history_request_result"]["error"]
            == "garmin_http_429"
        )
        source.error = None
        clock.now += timedelta(minutes=2)
        worker.process_dashboard_requests()
        assert not request.exists() and store.run_payload(2) is None
        # The added summary is enriched automatically after the history import.
        assert source.downloads == [1]
        assert "bootstrap_summary" not in json.loads(store.run_payload(1))["warnings"]
        assert store.status(clock.now.timestamp())["history_request_result"]["added"] == 1
        assert (
            worker.once()
            and "bootstrap_summary" not in json.loads(store.run_payload(2))["warnings"]
        )
        store.prune(clock.now.timestamp() + 10)
        request.touch()
        worker.process_dashboard_requests()
        assert store.run_payload(1) is not None


def test_manual_sync_waits_for_backoff_and_retry_updates_one_run(tmp_path):
    config = Config(data=tmp_path, batch=1, grace=0)
    clock, source = Clock(START), Source()
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, source, lambda _: None, clock)
        worker.bootstrap(42)
        clock.now += timedelta(minutes=1)
        run = Run(55, "running", clock.now, {})
        source.runs = [run]
        source.error = AppError("garmin_http_429", status=429, retry_after=60)
        (tmp_path / SYNC_REQUEST).touch()
        worker.process_dashboard_requests()
        assert (tmp_path / SYNC_CLAIM).exists()
        assert (
            store.status(clock.now.timestamp())["sync_request_result"]["error"] == "garmin_http_429"
        )
        source.error = None
        prior = len(source.requested)
        worker.process_dashboard_requests()
        assert len(source.requested) == prior
        clock.now += timedelta(minutes=2)
        source.bad_file = "missing"
        worker.process_dashboard_requests()
        assert not (tmp_path / SYNC_CLAIM).exists()
        assert store.status(clock.now.timestamp())["sync_request_result"]["error"] is None
        state = store.run_state(run.id)
        assert state["partial"] and state["import_stage"] == "fit"
        assert state["import_error"] == "garmin_http_404"
        source.bad_file = None
        older = Run(1, "running", START - timedelta(days=1), {})
        source.runs.append(older)
        with store.db:
            store.discover(older, clock.now.timestamp())
        path = run_retry_path(tmp_path, run.id)
        path.touch()
        worker.process_dashboard_requests()
        assert not path.exists() and not store.run_state(run.id)["partial"]
        assert store.run_state(run.id)["import_error"] is None
        assert source.downloads == [55, 55, 1]


def test_upgrade_removes_outbox_and_preserves_existing_report(tmp_path):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    activity_id = sample["activity_id"]
    path = tmp_path / "analyzer.sqlite3"
    db = sqlite3.connect(path)
    with db:
        db.executescript("\n".join(MIGRATIONS[:2]) + "\nPRAGMA user_version=2;")
        db.execute(
            "INSERT INTO activities(id,kind,started,discovered,auto_mail,metrics,payload,completed,exported) VALUES (?,'running',1,1,1,'{}',?,2,1)",
            (activity_id, json.dumps(sample)),
        )
        db.execute(
            "INSERT INTO outbox(activity_id,version,queued,state) VALUES (?,1,1,'pending')",
            (activity_id,),
        )
        db.execute("INSERT INTO meta VALUES ('watermark','42')")
    db.close()
    with open_store(tmp_path, write=True):
        pass
    with open_store(tmp_path) as store:
        assert json.loads(store.run_payload(activity_id)) == sample
        assert store.meta("watermark") == "42"
        assert (
            store.db.execute("SELECT name FROM sqlite_schema WHERE name='outbox'").fetchone()
            is None
        )


def test_shared_process_lock(tmp_path):
    lock = tmp_path / "worker.lock"
    with process_lock(lock), pytest.raises(AppError, match="worker_lock_busy"), process_lock(lock):
        pytest.fail("a second worker acquired the lock")
    with process_lock(lock):
        assert lock.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM handler semantics")
def test_watch_sigterm(tmp_path: Path):
    with open_store(tmp_path, write=True) as store, store.db:
        store.set_meta("initialized", str(START.timestamp()))
        store.set_meta("watermark", str(START.timestamp()))
    env = {
        **os.environ,
        "GRA_DATA_DIR": str(tmp_path),
        "GRA_SECRETS_DIR": str(tmp_path),
        "TZ": "UTC",
    }
    child = subprocess.Popen([sys.executable, "-m", "garmin_run_analyzer", "watch"], env=env)
    try:
        deadline = monotonic() + 10
        while (
            not (tmp_path / "heartbeat.json").exists()
            and monotonic() < deadline
            and child.poll() is None
        ):
            sleep(0.05)
        child.send_signal(signal.SIGTERM)
        assert child.wait(timeout=5) == 0
        assert json.loads((tmp_path / "heartbeat.json").read_text())["phase"] == "stopped"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


ZONES = [
    {
        "sport": sport,
        "lactateThresholdHeartRateUsed": 160,
        "maxHeartRateUsed": 181,
        "restingHeartRateUsed": 52,
        **{f"zone{i}Floor": floor for i, floor in enumerate((90, 110, 130, 145, 165), 1)},
    }
    for sport in ("RUNNING", "DEFAULT")
]
COACH_WORKOUT = [
    {
        "sport": "RUNNING",
        "workoutName": "Base",
        "steps": [
            {
                "stepIndex": 0,
                "intensity": "ACTIVE",
                "durationType": "TIME",
                "durationValue": 60,
                "targetType": "SPEED",
                "targetValueLow": 2.8,
                "targetValueHigh": 3.2,
            }
        ],
    }
]


class AnalysisSource(Source):
    """Synthetic Garmin source that records every training analysis request."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.plans = {}
        self.failures = {}

    def fail(self, label, activity_id):
        if error := self.failures.get((label, activity_id)):
            raise error

    def heart_rate_zones(self):
        self.calls.append(("zones", None))
        self.fail("zones", None)
        return zone_settings(ZONES)

    def workouts(self, activity_id):
        self.calls.append(("workout", activity_id))
        self.fail("workout", activity_id)
        if activity_id not in self.plans:
            raise AppError("garmin_http_404", status=404)
        return workout_steps(self.plans[activity_id])

    def run_details(self, activity_id):
        self.calls.append(("run_details", activity_id))
        self.fail("run_details", activity_id)
        return {"activity_training_load": 64.0}, {"activity_lthr": 158, "race": False}

    def details(self, activity_id, *, activity_kind=None):
        self.calls.append(("details", activity_id))
        self.fail("details", activity_id)
        return {"activity_training_load": 21.0}

    def download(self, activity_id):
        self.calls.append(("fit", activity_id))
        self.fail("fit", activity_id)
        self.downloads.append(activity_id)
        activity = next(run for run in self.runs if run.id == activity_id)
        sport = "walking" if isinstance(activity, Activity) else "running"
        return synthetic_fit(activity.start, sport=sport, workout_laps=activity_id in self.plans)


def drain_backfill(worker, limit=20):
    for _ in range(limit):
        worker.backfill_analyses()
        if not worker.analysis_retry_at:
            return
        worker.clock.now += timedelta(seconds=ARCHIVE_STEP_SECONDS)
    pytest.fail("backfill did not finish")


def test_sport_enrichment_updates_legacy_reports_once_and_preserves_chatgpt_analyses(tmp_path):
    source, clock = Source(), Clock(START)
    ride = Activity(70, "virtual_ride", START - timedelta(days=14), {"distance_m": 8000})
    source.runs = [ride]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(Config(data=tmp_path), store, source, lambda _: None, clock)
        with store.db:
            store.discover_activity(ride, ride.start.timestamp())
            store.finish_activity(
                70,
                {
                    "metrics": {"distance_m": 8000, "calories_kcal": 300},
                    "partial": False,
                    "warnings": [],
                    "laps": [],
                    "time_series": {"bin_s": 60, "bins": []},
                },
                (None, None),
            )
            store.save_activity_analysis(70, "Synthetic saved coaching", START.timestamp())
        drain_backfill(worker)
        row = store.activity_summary(70)
        report = json.loads(row["payload"])
        assert report["metrics"]["cycling_cadence_rpm"] == 85.5
        assert report["metrics"]["calories_kcal"] == 300
        assert row["discovered"] == ride.start.timestamp()
        assert store.activity_analysis(70)["markdown"] == "Synthetic saved coaching"
        drain_backfill(worker)
        assert source.downloads == [70]


@pytest.mark.parametrize(
    ("kind", "sport", "profile"),
    [
        ("virtual_ride", "cycling", "CYCLING"),
        ("indoor_rowing", "rowing", "ROWING"),
        ("indoor_rowing", "rowing", "DEFAULT"),
    ],
)
def test_training_effects_and_heart_rate_zones_for_cycling_and_rowing(
    tmp_path, kind, sport, profile
):
    class SportSource(Source):
        def heart_rate_zones(self):
            profiles = {"DEFAULT": [90, 110, 130, 155, 175]}
            if profile != "DEFAULT":
                profiles[profile] = [95, 110, 125, 145, 165]
            return profiles, {}

        def download(self, activity_id):
            return synthetic_fit(
                self.runs[0].start,
                sport=sport,
                summary_fields={"total_training_effect": 3.2, "total_anaerobic_training_effect": 0},
            )

    source, clock = SportSource(), Clock(START)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(Config(data=tmp_path), store, source, lambda _: None, clock)
        worker.bootstrap(42)
        source.runs = [Activity(80, kind, START + timedelta(minutes=5), {})]
        clock.now += timedelta(hours=1)
        assert worker.once()
        payload = json.loads(store.activity_summary(80)["payload"])
        assert payload["metrics"]["aerobic_training_effect"] == 3.2
        assert payload["metrics"]["anaerobic_training_effect"] == 0
        analysis = store.training_analysis(80)
        assert analysis["zones"]["sport"] == profile
        assert analysis["zones"]["seconds"] == (
            [0, 0, 0, 120, 0, 0] if profile == "DEFAULT" else [0, 0, 0, 60, 60, 0]
        )
        assert "friel" not in analysis


def test_new_imports_complete_analysis_with_garmin_workouts_without_local_plan(tmp_path):
    source, clock = AnalysisSource(), Clock(START)
    run = Run(7, "running", START + timedelta(minutes=1), {})
    walk = Activity(8, "walking", START + timedelta(minutes=30), {"timer_s": 120})
    source.plans[7] = COACH_WORKOUT  # A Garmin Coach or daily suggested workout.
    with open_store(tmp_path, write=True) as store:
        worker = Worker(Config(data=tmp_path), store, source, lambda _: None, clock)
        worker.bootstrap(42)
        source.runs = [run, walk]
        clock.now += timedelta(hours=1)
        assert worker.once()
        report = store.training_analysis(7)
        assert report["status"] == "complete" and report["errors"] == {}
        assert report["workouts"][0]["name"] == "Base"
        assert [lap["step"] for lap in report["matched_laps"]] == [0, 0]
        assert report["zones"]["sport"] == "RUNNING" and sum(report["zones"]["seconds"]) == 120
        assert report["friel"]["source"] == "garmin_activity"
        assert report["friel"]["confidence"] == "recorded" and report["activity_lthr"] == 158
        assert report["elevation"] is not None and report["race"] is False
        other = store.training_analysis(8)
        assert other["status"] == "complete" and other["workouts"] == []
        assert other["zones"]["sport"] == "DEFAULT" and "friel" not in other
        assert "elevation" not in other
        # Each recording is downloaded once and complete analyses are not requested again.
        assert source.downloads == [7, 8]
        assert source.calls.count(("run_details", 7)) == 1
        assert source.calls.count(("workout", 7)) == 1
        requests = len(source.calls)
        clock.now += timedelta(hours=1)
        assert worker.once()
        drain_backfill(worker)
        assert len(source.calls) == requests
        assert store.analysis_progress() == {
            "total": 2,
            "complete": 2,
            "remaining": 0,
            "failed": 0,
            "retry_at": None,
        }


def test_backfill_completes_partial_and_missing_analyses_and_keeps_valid_data(tmp_path):
    source, clock = AnalysisSource(), Clock(START)
    partial = Run(1, "running", START - timedelta(days=3), {})
    complete = Run(2, "running", START - timedelta(days=2), {})
    walk = Activity(3, "walking", START - timedelta(days=1), {"timer_s": 120})
    summary = Run(4, "running", START - timedelta(days=4), {"distance_m": 5000})
    source.runs = [partial, complete, walk]
    source.plans[1] = COACH_WORKOUT
    config = Config(data=tmp_path)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, source, lambda _: None, clock)
        with store.db:
            for activity in source.runs:
                if isinstance(activity, Run):
                    store.discover(activity, START.timestamp())
                else:
                    store.discover_activity(activity, START.timestamp(), fetch_details=True)
        worker.imports(START.timestamp())
        with store.db:
            # Data written by an earlier release: partial zone time without workout evidence.
            legacy = store.training_analysis(1)
            for key in ("status", "workouts", "matched_laps"):
                legacy.pop(key)
            legacy["friel"]["confidence"] = "recorded"
            store.save_training_analysis(1, START.timestamp(), legacy)
            store.db.execute("DELETE FROM training_analysis WHERE activity_id=3")
            store.save_activity_analysis(1, "Saved ChatGPT review", START.timestamp())
        source.runs.append(summary)
        worker.bootstrap(42)
        source.calls.clear()
        source.downloads.clear()
        before = store.training_analysis(2)

        restarted = Worker(config, store, source, lambda _: None, clock)
        drain_backfill(restarted)

        assert store.training_analysis(2) == before  # Complete analyses are skipped.
        assert all(activity_id != 2 for _, activity_id in source.calls)
        upgraded = store.training_analysis(1)
        assert upgraded["status"] == "complete" and upgraded["workouts"][0]["name"] == "Base"
        assert upgraded["friel"] == legacy["friel"] and upgraded["zones"] == legacy["zones"]
        assert [lap["step"] for lap in upgraded["matched_laps"]] == [0, 0]
        missing = store.training_analysis(3)
        assert missing["status"] == "complete" and missing["zones"]["sport"] == "DEFAULT"
        # The summary is enriched through its import, the others reuse saved data or one FIT.
        assert sorted(source.downloads) == [1, 3, 4]
        assert "bootstrap_summary" not in json.loads(store.run_payload(4))["warnings"]
        assert store.training_analysis(4)["status"] == "complete"
        assert store.activity_analysis(1)["markdown"] == "Saved ChatGPT review"
        assert store.analysis_progress()["remaining"] == 0
        requests = len(source.calls)
        drain_backfill(restarted)
        assert len(source.calls) == requests


def test_backfill_retries_temporary_failures_and_respects_garmin_limits(tmp_path):
    source, clock = AnalysisSource(), Clock(START)
    older = Run(1, "running", START - timedelta(days=2), {})
    newer = Run(2, "running", START - timedelta(days=1), {})
    source.runs = [older, newer]
    config = Config(data=tmp_path)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, source, lambda _: None, clock)
        with store.db:
            for run in source.runs:
                store.discover(run, START.timestamp())
        worker.imports(START.timestamp())
        with store.db:
            store.db.execute("DELETE FROM training_analysis")
        source.calls.clear()

        source.failures[("workout", 2)] = AppError("garmin_http_429", status=429, retry_after=90)
        worker.backfill_analyses()
        retry = START.timestamp() + 90
        assert store.garmin_retry_at() == retry and worker.analysis_retry_at == retry
        assert store.training_analysis(2) is None and ("workout", 1) not in source.calls
        worker.backfill_analyses()
        assert worker.analysis_retry_at == retry and len(source.calls) == 1

        clock.now += timedelta(seconds=91)
        source.failures = {("workout", 2): AppError("garmin_http_503", status=503)}
        source.failures[("fit", 1)] = AppError("garmin_http_404", status=404)
        started = clock.now.timestamp()  # The newest activity is analyzed in the first step.
        drain_backfill(worker)
        failed = store.training_analysis(2)
        assert failed["status"] == "retry" and failed["attempts"] == 1
        assert failed["retry_at"] == started + 3600
        assert failed["errors"] == {"workout": "garmin_http_503"}
        unavailable = store.training_analysis(1)
        assert unavailable["status"] == "complete"
        assert unavailable["errors"] == {"recording": "garmin_http_404"}
        assert unavailable["zones"] is None and "friel" in unavailable
        assert store.analysis_progress() == {
            "total": 2,
            "complete": 1,
            "remaining": 1,
            "failed": 1,
            "retry_at": failed["retry_at"],
        }
        requests = len(source.calls)
        drain_backfill(worker)
        assert len(source.calls) == requests  # Waits for the retry time.

    clock.now += timedelta(hours=1)
    source.failures = {("workout", 2): AppError("garmin_http_500", status=500)}
    with open_store(tmp_path, write=True) as store:
        started = clock.now.timestamp()
        drain_backfill(Worker(config, store, source, lambda _: None, clock))
        again = store.training_analysis(2)
        assert again["status"] == "retry" and again["attempts"] == 2
        assert again["retry_at"] == started + 4 * 3600
        assert again["heart_rate_time"] == failed["heart_rate_time"]  # Saved data is kept.
        assert ("fit", 2) not in source.calls[requests:]  # The saved recording is reused.
        clock.now += timedelta(hours=4)
        source.failures = {}
        drain_backfill(Worker(config, store, source, lambda _: None, clock))
        recovered = store.training_analysis(2)
        assert recovered["status"] == "complete" and recovered["errors"] == {}
        assert "attempts" not in recovered and "retry_at" not in recovered
        complete = dict(recovered)
        marker = training_request_path(tmp_path, 2)
        marker.touch()
        source.failures[("workout", 2)] = AppError("garmin_http_429", status=429, retry_after=60)
        worker = Worker(config, store, source, lambda _: None, clock)
        worker.process_training_request()
        assert marker.exists() and store.training_analysis(2) == complete


def test_backfill_waits_for_new_imports_and_garmin_authentication(tmp_path):
    source, clock = AnalysisSource(), Clock(START)
    source.runs = [Run(i, "running", START - timedelta(days=10 - i), {}) for i in (1, 2, 3)]
    config = Config(data=tmp_path, batch=1)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, source, lambda _: None, clock)
        worker.bootstrap(42)
        source.runs.append(Run(9, "running", START + timedelta(minutes=5), {}))
        clock.now += timedelta(hours=1)
        assert worker.once()
        # The new run is imported first and historical summaries follow newest first.
        assert source.downloads[:2] == [9, 3]
        with store.db:
            store.set_meta("listing_error", "garmin_http_401")
        requests = len(source.calls)
        worker.backfill_analyses()
        assert len(source.calls) == requests and worker.analysis_retry_at == 0
        with store.db:
            store.db.execute("DELETE FROM meta WHERE key='listing_error'")
        source.failures[("fit", 2)] = AppError("garmin_http_401", status=401)
        worker.backfill_analyses()
        assert store.run_state(2)["completed"] is None and worker.analysis_retry_at == 0
        assert store.meta("listing_error") == "garmin_http_401"
        source.failures = {}
        with store.db:
            store.db.execute("DELETE FROM meta WHERE key='listing_error'")
        clock.now += timedelta(hours=2)
        drain_backfill(worker)
        assert sorted(source.downloads) == [1, 2, 3, 9]
        assert store.analysis_progress()["remaining"] == 0
