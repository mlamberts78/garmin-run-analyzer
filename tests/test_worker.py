from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic, sleep

import pytest
from conftest import START, synthetic_fit

from garmin_run_analyzer import cli
from garmin_run_analyzer.cli import main
from garmin_run_analyzer.config import AppError, Config
from garmin_run_analyzer.garmin import Run
from garmin_run_analyzer.store import MIGRATIONS, open_store
from garmin_run_analyzer.util import (
    COACHING_REQUEST_PREFIX,
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    coaching_request_path,
    process_lock,
    utcnow,
)
from garmin_run_analyzer.worker import Worker


class Source:
    def __init__(self):
        self.runs = []
        self.error = None
        self.bad_file = None
        self.downloads = []
        self.requested = []
        self.details_count = 0

    def list_runs(self, start, end):
        self.requested.append((start, end))
        if self.error:
            raise self.error
        return sorted(
            (run for run in self.runs if start <= run.start <= end), key=lambda r: (r.start, r.id)
        )

    def details(self, activity_id):
        self.details_count += 1
        return {"cadence_spm": 173, "heart_rate_bpm": 140}

    def download(self, activity_id):
        self.downloads.append(activity_id)
        if self.bad_file == "missing":
            raise AppError("garmin_http_404", status=404)
        if self.bad_file == "corrupt":
            return b"not a fit file"
        activity = next(run for run in self.runs if run.id == activity_id)
        return synthetic_fit(activity.start)


class Mail:
    def __init__(self):
        self.calls = []
        self.fail = False

    def send(self, subject, body, message_id):
        self.calls.append((subject, body, message_id))
        if self.fail:
            raise AppError("smtp_delivery_uncertain")


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


def test_synthetic_ingest_repoll_restart_and_local_to_smtp(tmp_path):
    cfg = Config(data=tmp_path, secrets=tmp_path)
    clock, src, mail = Clock(START), Source(), Mail()
    historic = Run(1, "running", START - timedelta(days=1), {"distance_m": 5000})
    src.runs = [historic]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
        assert worker.bootstrap(42) == 1
        assert src.downloads == [] and mail.calls == []
        clock.now += timedelta(hours=1)
        src.runs += [
            Run(2, "running", START + timedelta(minutes=3), {}),
            Run(3, "treadmill_running", START + timedelta(minutes=10), {}),
        ]
        assert worker.once()
        assert src.downloads == [2, 3]
        previous_watermark = store.meta("watermark")
        assert worker.bootstrap(42) == 0 and previous_watermark == store.meta("watermark")
        assert store.status(clock.now.timestamp())["delivery"]["pending"] == 0
    with open_store(tmp_path, write=True) as store:
        clock.now += timedelta(hours=1)
        worker = Worker(replace(cfg, mode="smtp"), store, src, mail, lambda _: None, clock)
        src.runs.append(Run(4, "track_running", START - timedelta(days=2), {}))
        assert worker.once()  # A newly uploaded older run falls inside the overlap.
        assert src.downloads == [2, 3, 4]
        assert [call[0] for call in mail.calls] == ["GARMIN-RUN 4"]
        assert store.queue_latest(clock.now.timestamp()) == (3, True)
        assert store.queue_latest(clock.now.timestamp()) == (3, False)
        assert worker.once()
        assert store.queue_latest(clock.now.timestamp()) == (3, False)
        assert [call[0] for call in mail.calls] == ["GARMIN-RUN 4", "GARMIN-RUN 3"]
        latest = json.loads((tmp_path / "exports" / "3.json").read_text())
        assert latest["history"]["windows"][0]["run_count"] == 2


def test_failed_listing_watermark_gap_and_bootstrap_gate(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GRA_DATA_DIR", str(tmp_path))
    assert main(["once"]) == 1
    assert "bootstrap_required" in capsys.readouterr().err
    assert not (tmp_path / "analyzer.sqlite3").exists()
    clock, src, mail = Clock(START), Source(), Mail()
    cfg = Config(data=tmp_path)
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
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


def test_compose_watch_bootstraps_only_empty_state_without_queueing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GRA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DELIVERY_MODE", "smtp")
    source, mail = Source(), Mail()
    source.runs = [Run(41, "running", utcnow() - timedelta(hours=2), {"distance_m": 5000})]

    @contextmanager
    def client(*_):
        yield source

    def stop_after_cycle(self, seconds):
        if seconds:
            raise cli.Stopped()

    monkeypatch.setattr(cli, "garmin_client", client)
    monkeypatch.setattr(cli, "SMTPTransport", lambda _: mail)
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
        assert state["delivery"]["pending"] == 0
    assert mail.calls == [] and source.downloads == []


def test_watch_processes_dashboard_requests_during_poll_sleep(tmp_path, monkeypatch):
    cfg = Config(data=tmp_path, mode="smtp", poll=900, batch=2)
    clock, source, mail = Clock(START), Source(), Mail()
    source.runs = [Run(i, "running", START - timedelta(days=4 - i), {}) for i in (1, 2, 3)]
    with open_store(tmp_path, write=True) as store:
        Worker(cfg, store, source, mail, lambda _: None, clock).bootstrap(42)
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
            for activity_id in (2, 3):
                (tmp_path / f"{COACHING_REQUEST_PREFIX}{activity_id}").touch()
        else:
            raise cli.Stopped()

    monkeypatch.setattr(cli, "garmin_client", client)
    monkeypatch.setattr(cli, "SMTPTransport", lambda _: mail)
    monkeypatch.setattr(cli, "Worker", lambda *args: Worker(*args, clock=clock))
    monkeypatch.setattr(cli, "monotonic", lambda: (clock.now - START).total_seconds())
    monkeypatch.setattr(cli.Stop, "wait", wait)
    with pytest.raises(cli.Stopped):
        cli.watch(cfg, cli.Stop())

    assert waits == [cli.REQUEST_CHECK_SECONDS, cli.REQUEST_CHECK_SECONDS]
    assert len(source.requested) == 2  # Bootstrap and one scheduled listing.
    assert source.downloads == [3, 2]
    assert [entry[0] for entry in mail.calls] == ["GARMIN-RUN 2", "GARMIN-RUN 3"]
    status = cli.read_status(cfg)
    assert status["requests"] == {"details": False, "coaching": 0}
    assert status["counts"]["awaiting_details"] == 1
    assert status["delivery"]["sent"] == 2


def test_dashboard_coaching_sends_stored_report_during_garmin_outage(tmp_path):
    cfg = Config(data=tmp_path, mode="smtp")
    clock, source, mail = Clock(START), Source(), Mail()
    source.runs = [Run(1, "running", START - timedelta(days=1), {})]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, mail, lambda _: None, clock)
        worker.bootstrap(42)
        with store.db:
            store.set_meta("listing_error", "garmin_http_403")
        request = tmp_path / f"{COACHING_REQUEST_PREFIX}1"
        request.touch()
        worker.process_dashboard_requests()
        assert [call[0] for call in mail.calls] == ["GARMIN-RUN 1"]
        assert len(source.requested) == 1 and source.downloads == []
        assert not request.exists() and store.run_export(1)["state"] == "sent"


@pytest.mark.parametrize("failure", ["missing", "corrupt"])
def test_partial_fit_grace_and_immutable_details(tmp_path, failure):
    cfg = Config(data=tmp_path, grace=120)
    src, clock, mail = Source(), Clock(START), Mail()
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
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


def test_enrichment_updates_existing_exports_without_mailing(tmp_path):
    cfg = Config(data=tmp_path, mode="smtp")
    clock, source, mail = Clock(START), Source(), Mail()
    source.runs = [
        Run(1, "running", START - timedelta(days=2), {}),
        Run(2, "running", START - timedelta(days=1), {}),
    ]

    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, mail, lambda _: None, clock)
        assert worker.bootstrap(42) == 2
        with store.db:
            store.queue(1, START.timestamp())
            store.db.execute("UPDATE outbox SET state='failed' WHERE activity_id=1")
        original = store.run_payload(2)
        clock.now += timedelta(minutes=1)
        assert store.enrichable_count() == 1
        assert store.queue_enrichment(clock.now.timestamp()) == 1
        assert store.queue_enrichment(clock.now.timestamp()) == 0
        assert store.run_payload(2) == original
        with pytest.raises(AppError, match="run_import_in_progress"):
            store.queue_latest(clock.now.timestamp())

    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, mail, lambda _: None, clock)
        assert worker.once()
        result = json.loads((tmp_path / "exports/2.json").read_text())
        assert result == json.loads(store.run_payload(2))
        assert not result["partial"] and result["laps"] and result["time_series"]["bins"]
        assert source.downloads == [2] and not mail.calls
        assert "bootstrap_summary" in json.loads(store.run_payload(1))["warnings"]
        assert not store.enrichable_count()
        with store.db:
            store.db.execute("UPDATE outbox SET state='sent' WHERE activity_id=1")
        (tmp_path / ENRICHMENT_REQUEST).touch()
        worker.process_dashboard_requests()
        assert source.downloads == [2, 1] and not mail.calls
        assert not json.loads(store.run_payload(1))["partial"]


def test_failed_enrichment_keeps_summary_during_retry_grace(tmp_path):
    cfg = Config(data=tmp_path, grace=60)
    clock, source, mail = Clock(START), Source(), Mail()
    source.runs = [Run(1, "running", START - timedelta(days=1), {"distance_m": 5000})]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, mail, lambda _: None, clock)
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
        assert not mail.calls


def test_enrichment_request_survives_failed_queue_write(tmp_path, monkeypatch):
    cfg = Config(data=tmp_path)
    clock, source, mail = Clock(START), Source(), Mail()
    source.runs = [Run(1, "running", START - timedelta(days=1), {})]
    request = tmp_path / ENRICHMENT_REQUEST
    claim = tmp_path / ENRICHMENT_CLAIM

    def interrupted(_):
        raise OSError("synthetic queue interruption")

    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, mail, lambda _: None, clock)
        worker.bootstrap(42)
        request.touch()
        with monkeypatch.context() as patch:
            patch.setattr(store, "queue_enrichment", interrupted)
            with pytest.raises(OSError, match="synthetic queue interruption"):
                worker.once()
        assert claim.is_file() and not request.exists()
        assert store.enrichable_count() == 1

    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, source, mail, lambda _: None, clock)
        assert worker.once()
        assert not claim.exists() and not request.exists()
        assert source.downloads == [1] and not mail.calls
        assert not json.loads(store.run_payload(1))["partial"]


def test_smtp_retry_retention_and_stable_id(tmp_path):
    cfg = Config(data=tmp_path, mode="smtp", retain=1)
    clock, src, mail = Clock(START), Source(), Mail()
    with open_store(tmp_path, write=True) as store:
        Worker(cfg, store, src, mail, lambda _: None, clock).bootstrap(42)
        clock.now += timedelta(minutes=5)
        src.runs = [Run(1, "running", clock.now, {})]
        mail.fail = True
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
        assert not worker.once()
        for _ in range(7):
            clock.now += timedelta(hours=12)
            assert not worker.deliver(clock.now.timestamp())
        store.prune(clock.now.timestamp() - 86400)
        assert (tmp_path / "exports" / "1.json").exists()
        assert store.status(clock.now.timestamp())["delivery"]["failed"] == 1
        assert store.queue_latest(clock.now.timestamp()) == (1, False)
        assert len({call[2] for call in mail.calls}) == 1
        assert worker.deliver(clock.now.timestamp()) and len(mail.calls) == 8


def test_coaching_request_waits_for_details_and_replays_without_duplicating_mail(tmp_path):
    cfg = Config(data=tmp_path, mode="smtp")
    clock, src, mail = Clock(START), Source(), Mail()
    src.runs = [Run(1, "running", START - timedelta(days=1), {})]
    request = tmp_path / f"{COACHING_REQUEST_PREFIX}1"
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
        worker.bootstrap(42)
        assert store.meta("delivery_mode") == "smtp" and not mail.calls
        (tmp_path / ENRICHMENT_REQUEST).touch()
        request.touch()
        src.bad_file = "missing"
        clock.now += timedelta(minutes=1)
        assert not worker.once()
        assert request.exists() and not mail.calls
        assert store.run_export(1)["state"] is None

    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
        clock.now += timedelta(minutes=15)
        src.bad_file = None
        assert worker.once() and not request.exists()
        assert store.run_export(1)["state"] == "sent"
        request.touch()  # Replay left behind by a crash after the outbox commit.
        assert worker.once() and not request.exists()
        assert [call[0] for call in mail.calls] == ["GARMIN-RUN 1"]
        assert "bootstrap_summary" not in json.loads(mail.calls[0][1])["warnings"]


def test_local_mode_discards_unqueued_coaching_request(tmp_path):
    cfg = Config(data=tmp_path, mode="smtp")
    clock, src, mail = Clock(START), Source(), Mail()
    src.runs = [Run(1, "running", START - timedelta(days=1), {})]
    request = tmp_path / f"{COACHING_REQUEST_PREFIX}1"
    with open_store(tmp_path, write=True) as store:
        Worker(cfg, store, src, mail, lambda _: None, clock).bootstrap(42)
        request.touch()
        assert Worker(replace(cfg, mode="local"), store, src, mail, lambda _: None, clock).once()
        assert store.meta("delivery_mode") == "local" and not request.exists()
        assert Worker(cfg, store, src, mail, lambda _: None, clock).once()
        assert store.run_export(1)["state"] is None and not mail.calls


def test_coaching_resend_is_distinct_from_delivery_retry_and_request_replay(tmp_path):
    cfg = Config(data=tmp_path, mode="smtp")
    clock, src, mail = Clock(START), Source(), Mail()
    src.runs = [Run(1, "running", START - timedelta(days=1), {})]
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
        worker.bootstrap(42)
        original = coaching_request_path(tmp_path, 1, None)
        original.touch()
        worker.process_dashboard_requests()
        first = mail.calls[0]
        resend = coaching_request_path(tmp_path, 1, 0)
        resend.touch()
        mail.fail = True
        worker.process_dashboard_requests()
        second = mail.calls[1]
        assert first[:2] == second[:2] and first[2] != second[2]
        assert store.run_export(1)["state"] == "pending"
        mail.fail = False
        clock.now += timedelta(minutes=2)
        assert worker.deliver(clock.now.timestamp())
        assert mail.calls[2] == second
        assert store.run_export(1)["state"] == "sent"

    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
        resend.touch()  # Replay the previous click after a crash or stale submission.
        original.touch()  # Legacy first-send markers stay idempotent.
        worker.process_dashboard_requests()
        assert len(mail.calls) == 3 and not resend.exists() and not original.exists()
        coaching_request_path(tmp_path, 1, 1).touch()
        worker.process_dashboard_requests()
        assert len(mail.calls) == 4 and len({call[2] for call in mail.calls}) == 3
        assert store.run_export(1)["generation"] == 2


def test_outbox_upgrade_preserves_previously_sent_row(tmp_path):
    path = tmp_path / "analyzer.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(MIGRATIONS[0] + "PRAGMA user_version=1;")
        db.execute(
            "INSERT INTO activities(id,kind,started,discovered,auto_mail) VALUES (1,'running',1,1,0)"
        )
        db.execute(
            "INSERT INTO outbox(activity_id,version,queued,state,sent) VALUES (1,1,1,'sent',2)"
        )
    db.close()
    with open_store(tmp_path, write=True) as store:
        row = store.db.execute("SELECT state,sent,generation FROM outbox").fetchone()
        assert tuple(row) == ("sent", 2, 0)


def test_smtp_contention_defers_without_consuming_delivery_attempt(tmp_path, monkeypatch):
    cfg = Config(data=tmp_path, mode="smtp")
    clock, src, mail = Clock(START), Source(), Mail()
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
        worker.bootstrap(42)
        clock.now += timedelta(minutes=1)
        src.runs = [Run(1, "running", clock.now, {})]

        def locked(*_):
            raise AppError("smtp_lock_busy")

        with monkeypatch.context() as patch:
            patch.setattr(mail, "send", locked)
            assert not worker.once()
        row = store.db.execute("SELECT attempts,state,error FROM outbox").fetchone()
        assert tuple(row) == (0, "pending", "smtp_lock_busy")
        assert worker.deliver(clock.now.timestamp()) and not mail.calls
        clock.now += timedelta(minutes=1)
        assert worker.deliver(clock.now.timestamp()) and len(mail.calls) == 1


def test_export_replay_and_transient_smtp_retry(tmp_path, monkeypatch):
    cfg = Config(data=tmp_path, mode="smtp")
    clock, src, mail = Clock(START), Source(), Mail()
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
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
        assert status["counts"]["awaiting_export"] == 1 and status["delivery"]["pending"] == 0
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
        mail.fail = True
        assert not worker.once() and src.downloads == [9]
        assert (tmp_path / "exports" / "9.json").is_file()
        assert worker.deliver(clock.now.timestamp()) and len(mail.calls) == 1
        clock.now += timedelta(minutes=2)
        mail.fail = False
        assert worker.deliver(clock.now.timestamp())
        assert mail.calls[0][2] == mail.calls[1][2]
        assert store.status(clock.now.timestamp())["delivery"]["sent"] == 1


def test_fit_arrives_during_grace_period(tmp_path):
    cfg = Config(data=tmp_path, grace=3600)
    src, clock, mail = Source(), Clock(START), Mail()
    with open_store(tmp_path, write=True) as store:
        worker = Worker(cfg, store, src, mail, lambda _: None, clock)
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
