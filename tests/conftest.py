from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from garmin_fit_sdk import Encoder

START = datetime(2026, 10, 25, 1, 15, tzinfo=UTC)


def synthetic_fit(
    start: datetime = START,
    *,
    seconds: int = 120,
    pauses: bool = False,
    sport: str = "running",
    workout_laps: bool = False,
    summary_fields: dict | None = None,
    record_fields: dict | None = None,
) -> bytes:
    encoder = Encoder()
    encoder.on_mesg(
        0,
        {
            "type": "activity",
            "manufacturer": "garmin",
            "serial_number": 8675309,
            "time_created": start,
        },
    )
    encoder.on_mesg(21, {"timestamp": start, "event": "timer", "event_type": "start"})
    for n in range(0, seconds + 1, 2):
        when = start + timedelta(seconds=n)
        if pauses and n in (20, 40):
            encoder.on_mesg(
                21,
                {
                    "timestamp": when,
                    "event": "timer",
                    "event_type": "stop_all" if n == 20 else "start",
                },
            )
        readings = {
            "timestamp": when,
            "position_lat": 592000000,
            "position_long": 52000000,
            "enhanced_speed": 3.0,
            "cadence": 85,
            "fractional_cadence": 0.5,
            "power": 220,
            "step_length": 1060,
            "vertical_oscillation": 82.5,
            "stance_time": 250,
        }
        if not pauses or n != 50:
            readings["heart_rate"] = 140 if n < seconds / 2 else 150
        readings.update(record_fields or {})
        encoder.on_mesg(20, readings)
    finish = start + timedelta(seconds=seconds)
    encoder.on_mesg(21, {"timestamp": finish, "event": "timer", "event_type": "stop_all"})
    summary = {
        "timestamp": finish,
        "start_time": start,
        "sport": sport,
        "total_distance": seconds * 3,
        "total_elapsed_time": seconds,
        "total_timer_time": seconds - (20 if pauses else 0),
        "avg_speed": 3,
        "avg_cadence": 85,
        "avg_fractional_cadence": 0.5,
        "total_ascent": 2,
        "total_descent": 2,
        "avg_step_length": 1060,
    }
    summary.update(summary_fields or {})
    if workout_laps:
        split = seconds // 2
        for lap, index in enumerate((0, 0)):
            lap_start = start + timedelta(seconds=lap * split)
            encoder.on_mesg(
                19,
                {
                    "timestamp": lap_start + timedelta(seconds=split),
                    "start_time": lap_start,
                    "total_elapsed_time": split,
                    "total_timer_time": split,
                    "total_distance": 180,
                    "avg_heart_rate": 150,
                    "avg_power": 230,
                    "wkt_step_index": index,
                    **{
                        key: summary_fields[key]
                        for key in ("avg_cadence", "avg_fractional_cadence", "avg_speed")
                        if summary_fields and key in summary_fields
                    },
                },
            )
    encoder.on_mesg(19, summary)
    encoder.on_mesg(18, summary)
    encoder.on_mesg(34, {"timestamp": finish, "num_sessions": 1})
    return bytes(encoder.close())


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def blocked(*args, **kwargs):
        pytest.fail("A test attempted a network connection")

    monkeypatch.setattr("socket.socket.connect", blocked)
    monkeypatch.setattr("socket.create_connection", blocked)
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    for key in ("GARMIN_API_KEY",):
        monkeypatch.delenv(key, raising=False)
    yield


@pytest.fixture
def synthetic_key(tmp_path: Path) -> Path:
    path = tmp_path / "garmin_api_key"
    path.write_text("synthetic-key", encoding="utf-8")
    path.chmod(0o600)
    return path
