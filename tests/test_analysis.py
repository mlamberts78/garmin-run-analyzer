from __future__ import annotations

import io
import json
import subprocess
import zipfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import START, synthetic_fit

from garmin_run_analyzer.analysis import analyze, history_for
from garmin_run_analyzer.config import AppError, Config
from garmin_run_analyzer.fit import decode, parse, unpack
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.normalize import activity_metrics, fit_metrics, rest_metrics
from garmin_run_analyzer.payload import (
    bounded_report,
    build,
    build_activity,
    validate,
    validate_activity,
    validator,
)
from garmin_run_analyzer.util import compact


def zipped(*members: tuple[str, bytes]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for filename, value in members:
            archive.writestr(filename, value)
    return data.getvalue()


@pytest.mark.parametrize(
    ("sport", "metric", "rate"),
    [
        ("cycling", "cycling_cadence_rpm", 87.5),
        ("rowing", "stroke_rate_spm", 27.5),
    ],
)
def test_sport_cadence_from_fit_session_laps_and_records(sport, metric, rate):
    speed = 25.0 if sport == "cycling" else 4.0
    fields = {
        "avg_cadence": int(rate),
        "avg_fractional_cadence": 0.5,
        "avg_speed": speed,
        "enhanced_max_speed": speed + 1,
        **(
            {"normalized_power": 242, "threshold_power": 274, "total_work": 26000}
            if sport == "cycling"
            else {"total_cycles": 54, "avg_stroke_distance": 2.4}
        ),
    }
    data = synthetic_fit(
        sport=sport,
        workout_laps=True,
        summary_fields=fields,
        record_fields={"cadence": int(rate), "enhanced_speed": speed},
    )
    fit = decode(data, running=False, sport=sport)
    assert fit.summary[metric] == fit.laps[0][1][metric] == fit.records[0][1][metric] == rate
    assert fit.summary["max_speed_mps"] == speed + 1
    assert "cadence_spm" not in fit.records[0][1] and "step_length_m" not in fit.summary
    report = build_activity(Activity(123, sport, START, {}), {}, fit, 60, [])
    validate_activity(report)
    assert report["time_series"]["bins"][0]["values"][metric] == rate
    assert report["time_series"]["bins"][0]["covered_s"][metric] == 60
    if sport == "cycling":
        assert fit.summary["normalized_power_w"] == 242
        assert fit.summary["ftp_w"] == 274 and fit.summary["total_work_kj"] == 26
    else:
        assert fit.summary["stroke_count"] == 54
        assert report["derived_metrics"]["rowing_pace_s_per_500_m"] == 125
    assert metric not in fit_metrics({"power": 200}, summary=False, running=False, sport=sport)
    assert "position_lat" not in json.dumps(report)


def test_rest_sport_units_and_running_speed_limit_remain_independent():
    assert activity_metrics(
        {
            "averageBikeCadence": 91,
            "maxBikeCadence": 115,
            "functionalThresholdPower": 260,
            "normalizedPower": 244,
            "trainingStressScore": 69,
            "maxSpeed": 27,
        },
        sport="cycling",
        details=True,
    ) == {
        "cycling_cadence_rpm": 91,
        "max_cycling_cadence_rpm": 115,
        "ftp_w": 260,
        "normalized_power_w": 244,
        "training_stress_score": 69,
        "max_speed_mps": 27,
    }
    assert activity_metrics({"avgStrokeDistance": 240, "strokes": 500}, sport="rowing") == {
        "distance_per_stroke_m": 2.4,
        "stroke_count": 500,
    }
    assert activity_metrics(
        {"steps": 755, "averageRunCadence": 112}, sport="walking", details=True
    ) == {
        "steps": 755,
        "cadence_spm": 112,
    }
    assert fit_metrics({"cadence": 85, "speed": 25}, summary=False) == {"cadence_spm": 170}


def test_real_synthetic_fit_cli_worker_and_privacy():
    raw = synthetic_fit(pauses=True)
    fit = parse(zipped(("nested/activity.FIT", raw)), Config(), lambda _: None)
    assert fit.summary["cadence_spm"] == 171
    result = build(Run(1, "running", START, {}), {}, fit, Config(), warnings=[], history=[])
    assert result["start_time"] == "2026-10-25T02:15:00+01:00"
    assert result["metrics"]["timer_s"]["value"] == 100
    assert result["metrics"]["elapsed_s"]["value"] == 120
    assert result["metrics"]["moving_s"]["value"] is None
    assert result["metrics"]["step_length_m"]["value"] == 1.06
    assert result["average_pace_s_per_km"]["value"] == 333.33
    assert result["laps"][0]["source"] == "garmin_fit"
    assert result["time_series"]["coverage"]["speed_mps"]["covered_s"] == 100
    assert result["time_series"]["coverage"]["heart_rate_bpm"]["covered_s"] == 96
    serialized = compact(result)
    for value in ("position_lat", "position_long", "serial_number", "8675309", "592000000"):
        assert value not in serialized
    result["time_series"]["bins"][0]["values"]["email"] = "private@example.invalid"
    with pytest.raises(AppError, match="invalid_payload_schema"):
        validate(result)


def test_fit_pipe_drains_after_first_wait_interval(monkeypatch):
    raw = synthetic_fit(seconds=7200)
    assert len(raw) > 64 * 1024
    start = subprocess.Popen

    def delayed_parser(command, **kwargs):
        script = (
            "import runpy, time; time.sleep(0.6); "
            "runpy.run_module('garmin_run_analyzer.fit', run_name='__main__', alter_sys=True)"
        )
        return start([command[0], "-c", script, *command[3:]], **kwargs)

    monkeypatch.setattr("garmin_run_analyzer.fit.subprocess.Popen", delayed_parser)
    fit = parse(raw, Config(fit_timeout=6), lambda _: None)
    assert fit.start == START.timestamp()
    assert len(fit.records) == 3601


@pytest.mark.parametrize("cancelled", [False, True])
def test_fit_parser_reaps_child_with_blocked_input(monkeypatch, cancelled):
    start = subprocess.Popen
    children = []

    def stalled_parser(command, **kwargs):
        child = start([command[0], "-c", "import time; time.sleep(10)"], **kwargs)
        children.append(child)
        return child

    checks = 0

    def check_shutdown(_):
        nonlocal checks
        checks += 1
        if cancelled and checks == 2:
            raise AppError("test_shutdown")

    monkeypatch.setattr("garmin_run_analyzer.fit.subprocess.Popen", stalled_parser)
    expected = "test_shutdown" if cancelled else "fit_timeout"
    with pytest.raises(AppError, match=expected):
        parse(b"x" * (128 * 1024), Config(fit_timeout=2), check_shutdown)
    assert len(children) == 1 and children[0].returncode not in (None, 0)


def test_zip_limits_and_bad_integrity():
    with pytest.raises(AppError, match="fit_zip_unsafe"):
        unpack(zipped(("../attack.fit", b"x")), 100)
    with pytest.raises(AppError, match="fit_zip_limit"):
        unpack(zipped(("x.fit", b"a" * 1024)), 1023)
    with pytest.raises(AppError, match="fit_zip_limit"):
        unpack(zipped(*[(f"{i}.fit", b"z") for i in range(9)]), 1024)
    with pytest.raises(AppError, match="fit_zip_member_count"):
        unpack(zipped(("x.fit", b"x"), ("y.fit", b"y")), 100)
    raw = synthetic_fit()
    with pytest.raises(AppError, match="fit_invalid"):
        decode(raw[:-1] + bytes([raw[-1] ^ 255]))


def test_dst_summary_units_and_missing():
    rest = rest_metrics(
        {
            "avgVerticalOscillation": 8.2,
            "avgStrideLength": 106,
            "averageRunningCadenceInStepsPerMinute": 171.5,
            "maxPower": 0,
            "avgPower": -1,
            "averageHR": True,
            "elevationGain": float("inf"),
        }
    )
    assert rest == {
        "step_length_m": 1.06,
        "vertical_oscillation_mm": 82,
        "cadence_spm": 171.5,
        "max_power_w": 0,
    }
    past = build(
        Run(1, "running", START - timedelta(hours=1), rest),
        {},
        None,
        Config(),
        warnings=["fit_unavailable"],
        history=[],
    )
    assert past["start_time"] == "2026-10-25T02:15:00+02:00"
    assert past["metrics"]["power_w"] == {"value": None, "source": None}


def test_decoupling_and_exclusions():
    fit = decode(synthetic_fit(seconds=1200))
    result = analyze(fit, 60, "road_running")["trend"]
    assert result["speed_hr_decoupling_pct"] == pytest.approx(6.667, abs=0.02)
    assert result["power_hr_decoupling_pct"] == pytest.approx(6.667, abs=0.02)
    variations = [
        replace(fit, interval_workout=True),
        replace(fit, summary={**fit.summary, "elevation_gain_m": 500}),
        replace(fit, summary={**fit.summary, "timer_s": 1000}),
        replace(fit, records=fit.records[::20]),
    ]
    for data in variations:
        assert analyze(data, 60, "road_running")["trend"]["speed_hr_decoupling_pct"] is None


def test_rolling_history_comparison():
    metrics = {"distance_m": 5000, "timer_s": 1500, "speed_mps": 3.333, "heart_rate_bpm": 145}
    rows = [
        (START - timedelta(days=n), kind, {**metrics, "heart_rate_bpm": heart})
        for n, kind, heart in [
            (1, "running", 140),
            (8, "running", 160),
            (41, "trail_running", 140),
            (43, "running", 140),
        ]
    ]
    result = history_for(START, "running", metrics, rows)
    assert [window["run_count"] for window in result["windows"]] == [1, 2, 3]
    assert result["comparison"] == {
        "sample_count": 1,
        "median_pace_s_per_km": 300.03,
        "median_hr_bpm": 140,
    }


def test_report_size_and_schema_share():
    fit = decode(synthetic_fit(seconds=2400))
    payload = build(Run(1, "running", START, {}), {}, fit, Config(), warnings=[], history=[])
    reduced = bounded_report(payload, 4500)
    assert 0 < len(compact(reduced).encode("utf-8")) <= 4500
    assert reduced == bounded_report(payload, 4500)
    validate(reduced)
    assert reduced["laps"] == payload["laps"]
    assert reduced["truncation"]["time_series_bins_omitted"] > 0
    with pytest.raises(AppError, match="report_exceeds_limit"):
        bounded_report(payload, 5)
    assert validator().schema == json.loads(Path("docs/payload.schema.json").read_text())
    validate(json.loads(Path("docs/examples/run.json").read_text()))
