from __future__ import annotations

import json
from datetime import timedelta

from conftest import START, synthetic_fit

from garmin_run_analyzer import cli
from garmin_run_analyzer.config import Config
from garmin_run_analyzer.garmin import Run
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.util import process_lock


def test_cli_doctor_status_and_preview(synthetic_key, monkeypatch, capsys):
    path = synthetic_key.parent
    monkeypatch.setenv("GRA_DATA_DIR", str(path))
    monkeypatch.setenv("GRA_SECRETS_DIR", str(path))
    monkeypatch.setattr(cli, "utcnow", lambda: START + timedelta(hours=1))
    seen = []

    class Garmin:
        def __init__(self, *_):
            self.session = self

        def check(self, day):
            seen.append(day)

        def list_activities(self, start, end):
            return [Run(42, "running", START, {})]

        def details(self, activity_id):
            return {}

        def download(self, activity_id):
            return synthetic_fit()

        def close(self):
            pass

    monkeypatch.setattr("garmin_run_analyzer.garmin.Garmin", Garmin)
    assert cli.main(["doctor"]) == 0
    assert json.loads(capsys.readouterr().out)["garmin"] == "offline" and not seen
    assert cli.main(["doctor", "--online"]) == 0
    assert json.loads(capsys.readouterr().out)["garmin"] == "ok" and len(seen) == 1
    assert cli.main(["preview", "--latest"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["activity_id"] == 42 and not captured.err
    assert not (path / "analyzer.sqlite3").exists()
    assert cli.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["initialized"] is False
    previous = Run(41, "running", START - timedelta(days=2), {"distance_m": 5000})
    with open_store(path, write=True) as store, store.db:
        store.discover(previous, START.timestamp())
    assert cli.main(["preview", "--latest"]) == 0
    assert json.loads(capsys.readouterr().out)["history"]["windows"][0]["run_count"] == 1


def test_compose_credentials_and_file_fallback(synthetic_key, monkeypatch, capsys):
    path = synthetic_key.parent
    monkeypatch.setenv("GRA_DATA_DIR", str(path))
    monkeypatch.setenv("GRA_SECRETS_DIR", str(path))
    config = Config.load()
    assert config.secret("garmin_api_key") == "synthetic-key"
    monkeypatch.setenv("GARMIN_API_KEY", "inline-garmin-key")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "inline-dashboard-password")
    assert config.secret("garmin_api_key") == "inline-garmin-key"
    assert config.secret("dashboard_password") == "inline-dashboard-password"
    assert cli.main(["doctor"]) == 0
    assert "inline-" not in capsys.readouterr().out
    monkeypatch.setenv("GARMIN_API_KEY", "invalid\ncredential")
    assert cli.main(["doctor"]) == 1
    assert capsys.readouterr().err.strip() == "invalid_garmin_api_key"


def test_weight_diagnostic_discloses_counts_and_field_presence_only(
    synthetic_key, monkeypatch, capsys
):
    path = synthetic_key.parent
    monkeypatch.setenv("GRA_DATA_DIR", str(path))
    monkeypatch.setattr(cli, "utcnow", lambda: START)

    class Garmin:
        def __init__(self, *_):
            self.session = self

        def weigh_ins(self, start, end, *, checks):
            assert start == end == START.date()
            checks.append({"endpoint": "range_all", "rows": 1, "usable_days": 1})
            return {start.isoformat(): {"values": {"weight_kg": 72.65}, "private": "do not print"}}

        def close(self):
            pass

    monkeypatch.setattr("garmin_run_analyzer.garmin.Garmin", Garmin)
    assert cli.main(["diagnose-weight", "--date", START.date().isoformat()]) == 0
    captured = capsys.readouterr()
    assert "72.65" not in captured.out and "do not print" not in captured.out
    assert json.loads(captured.out)["fields"] == {
        "weight_kg": True,
        "body_fat_pct": False,
        "muscle_mass_kg": False,
    }
    assert not (path / "analyzer.sqlite3").exists()


def test_health_distinguishes_worker_failure_upstream_and_stale(tmp_path):
    cfg = Config(data=tmp_path)
    value = {
        "initialized": True,
        "last_successful_poll": START.isoformat(),
        "last_listing_error": None,
    }
    path = tmp_path / "heartbeat.json"
    assert cli.health(cfg, value) == "worker_stalled_or_stopped"
    with process_lock(tmp_path / ".watch.lock"):
        cli.heartbeat(path, "working")
        assert cli.health(cfg, value) == "stale_listing"
        assert (
            cli.health(cfg, {**value, "last_listing_error": "garmin_http_403"})
            == "upstream_degraded"
        )
        assert (
            cli.health(cfg, {**value, "last_successful_poll": cli.utcnow().isoformat()})
            == "healthy"
        )
        cli.heartbeat(path, "cycle_error")
        assert cli.health(cfg, value) == "worker_cycle_failed"
        path.write_text(json.dumps({"at": START.timestamp(), "phase": "working", "pid": 1}))
        assert (
            cli.health(cfg, {**value, "last_successful_poll": cli.utcnow().isoformat()})
            == "worker_stalled_or_stopped"
        )
    assert cli.health(cfg, value) == "worker_stalled_or_stopped"
