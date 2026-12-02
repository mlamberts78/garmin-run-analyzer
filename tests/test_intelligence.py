from datetime import UTC, date, datetime, timedelta

import pytest

from garmin_run_analyzer.config import AppError, AthleteProfile
from garmin_run_analyzer.fit import FitRun
from garmin_run_analyzer.intelligence import (
    Classification,
    aerobic_sample,
    assess_distribution,
    classify,
    comparable,
    distribution,
    personal_trend,
    weekly_volume,
)
from garmin_run_analyzer.training import (
    friel_floors,
    heart_rate_time,
    select_threshold,
    zone_seconds,
)


def report(seconds, *, confidence="recorded"):
    return {"seconds": seconds, "confidence": confidence}


def test_friel_running_boundaries_and_missing_reference():
    floors = friel_floors(160, {})
    assert floors == [136, 144, 152, 160, 165, 170]
    assert zone_seconds({135: 1, 136: 2, 144: 3, 152: 4, 160: 5, 165: 6, 170: 7}, floors) == [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
    ]
    assert not friel_floors(160, {"max_bpm": 158})


def test_dated_lactate_threshold_prioritizes_activity_and_respects_override_date():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    old = now - timedelta(days=100)
    profile = AthleteProfile(threshold_bpm=162, threshold_from=now.date())
    snapshot = {"fetched": now.timestamp(), "running_reference": {"lthr_bpm": 169}}
    earlier = {"lthr_bpm": 155, "effective": (old - timedelta(days=4)).isoformat()}
    assert select_threshold(old, profile, None, snapshot, None) is None
    borrowed = select_threshold(old, profile, None, snapshot, earlier)
    assert (borrowed["lthr_bpm"], borrowed["source"], borrowed["confidence"]) == (
        155,
        "garmin_history",
        "estimated",
    )
    recorded = select_threshold(old, profile, 158, snapshot, earlier)
    assert (recorded["lthr_bpm"], recorded["source"], recorded["effective"]) == (
        158,
        "garmin_activity",
        old.isoformat(),
    )
    assert select_threshold(now, profile, 159, snapshot, None)["source"] == "manual"
    assert (
        select_threshold(now, AthleteProfile(), None, snapshot, None)["confidence"] == "estimated"
    )


def test_profile_requires_effective_date_for_override(monkeypatch):
    monkeypatch.setenv("GRA_LTHR_BPM", "164")
    with pytest.raises(AppError, match="invalid_lactate_threshold_override"):
        AthleteProfile.load()
    monkeypatch.setenv("GRA_LTHR_FROM", "2026-10-25")
    assert AthleteProfile.load().threshold_from == date(2026, 10, 25)


def test_heart_rate_time_excludes_pauses_missing_samples_and_recording_gaps():
    fit = FitRun(
        0,
        {"elapsed_s": 45, "timer_s": 35},
        [],
        [
            (time, {"heart_rate_bpm": bpm} if bpm else {})
            for time, bpm in (
                (0, 130),
                (3, 130),
                (6, 140),
                (6, 142),
                (8, 143),
                (12, 147),
                (15, 145),
                (20, 150),
                (33, 155),
                (37, None),
                (40, 147),
                (45, 145),
            )
        ],
        [(0, True), (7, False), (14, True)],
        False,
    )
    assert heart_rate_time(fit) == {130: 6, 142: 1, 145: 5, 147: 5}


def test_distribution_weights_time_and_preserves_incomplete_coverage():
    data = distribution(
        [
            (report([60, 120, 10, 5, 1, 2, 2]), 240),
            (report([60, 0, 0, 0, 0, 0, 0]), 60),
            (None, 300),
        ]
    )
    assert data.seconds == (120, 120, 10, 5, 5)
    assert data.included == 2 and data.activities == 3
    assert data.eligible_s == 600 and data.analyzed_s == 300 and data.valid_s == 260
    assert data.coverage == pytest.approx(100 * 260 / 600)
    assert data.easy_pct == pytest.approx(100 * 240 / 260)
    assert distribution([(None, None)]).coverage is None
    assert distribution([(report([0] * 7), 120)]).easy_pct is None


@pytest.mark.parametrize(
    ("bins", "expected"),
    [
        ([30, 50, 8, 8, 4, 0, 0], "balanced"),
        ([60, 36, 0, 4, 0, 0, 0], "mostly_easy"),
        ([20, 40, 25, 10, 5, 0, 0], "more_easy"),
        ([20, 40, 8, 17, 15, 0, 0], "higher"),
    ],
)
def test_distribution_conclusions_respect_phase_partial_period_and_sample_size(bins, expected):
    complete = distribution([(report(bins), 100)] * 2)
    assert assess_distribution(complete, AthleteProfile(), partial=False, race=False) == expected
    assert (
        assess_distribution(complete, AthleteProfile(), partial=True, race=False) == "provisional"
    )
    assert (
        assess_distribution(complete, AthleteProfile(phase="taper"), partial=False, race=False)
        == "phase"
    )
    assert assess_distribution(complete, AthleteProfile(), partial=False, race=True) == "phase"
    sparse = distribution([(report(bins), 100), (None, 250)])
    assert (
        assess_distribution(sparse, AthleteProfile(), partial=False, race=False) == "insufficient"
    )
    estimated = distribution([(report(bins, confidence="estimated"), 100)] * 2)
    assert (
        assess_distribution(estimated, AthleteProfile(), partial=False, race=False) == "estimated"
    )


def test_classification_requires_evidence_and_efficiency_requires_steady_run():
    metrics = {
        "timer_s": 5800,
        "distance_m": 16000,
        "speed_mps": 2.8,
        "heart_rate_bpm": 134,
        "elevation_gain_m": 70,
    }
    assert classify("running", metrics, None).kind == "unknown"
    assert classify("running", metrics, {"race": True}) == Classification("race", "recorded")
    assert (
        classify("running", metrics, {"friel": report([2000, 3500, 200, 100, 0, 0, 0])}).kind
        == "long"
    )
    assert (
        classify(
            "running",
            metrics,
            {"workouts": [{"steps": [{"intensity": "INTERVAL", "duration_type": "TIME"}]}]},
        ).kind
        == "interval"
    )
    assert not comparable(metrics, metrics, "running", "virtual_running")
    assert not comparable(metrics, {**metrics, "elevation_gain_m": 300}, "running", "running")
    assert comparable(metrics, {**metrics, "heart_rate_bpm": 137}, "running", "running")
    halves = {"pace_s_per_km": 350, "heart_rate_bpm": 138}
    trend = {"first_half": halves, "second_half": halves, "speed_hr_decoupling_pct": 1.4}
    assert aerobic_sample(trend, Classification("easy")) == pytest.approx((350, 138, 1.4))
    assert aerobic_sample(trend, Classification("interval")) is None
    assert aerobic_sample({**trend, "speed_hr_decoupling_pct": None}, Classification()) is None


def test_recovery_uses_observations_strictly_prior_to_latest_measurement():
    end = date(2026, 12, 1)
    values = {end - timedelta(days=offset): 50 + offset for offset in range(1, 11)}
    values.update({end: 42, end + timedelta(days=1): 100})
    reading = personal_trend(values, end)
    assert reading.latest == 42 and reading.baseline == 55.5 and reading.count == 10
    assert personal_trend({end: 0}, end).baseline is None


def test_weekly_volume_uses_prior_complete_weeks_and_excludes_missing_distances():
    monday = date(2026, 11, 30)
    history = [
        (monday - timedelta(days=1), 30000),
        (monday - timedelta(days=8), 40000),
        (monday - timedelta(days=15), 50000),
        (monday - timedelta(days=22), 60000),
        (monday - timedelta(days=29), 10000),
        (monday - timedelta(days=30), None),
        (monday - timedelta(days=49), 90000),
        (monday, 100000),
    ]
    volume = weekly_volume(monday, history, AthleteProfile())
    assert (volume.low_m, volume.high_m, volume.used_weeks) == (37500, 52500, 4)
    short = weekly_volume(monday, history[:2], AthleteProfile())
    assert short.low_m is None and short.high_m is None and short.used_weeks == 2
