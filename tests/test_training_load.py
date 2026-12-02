from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from garmin_run_analyzer.training_load import (
    compare_activity_load,
    compare_recovery,
    load_advice,
    load_level,
    load_total,
    load_windows,
)


@pytest.mark.parametrize(
    ("score", "level"),
    [(10, "Low"), (90, "Typical"), (130, "High"), (180, "Very high")],
)
def test_activity_rating_uses_earlier_scores_in_the_reference_window(score, level):
    started = 2_000_000_000
    history = [(started - i * 86400, float(i * 20)) for i in range(1, 9)]
    history += [(started, 600), (started + 1, 1000), (started - 91 * 86400, 0)]
    comparison = compare_activity_load(score, started, history)
    assert (comparison.level, comparison.typical, comparison.count) == (level, 90, 8)


def test_activity_rating_handles_a_short_baseline_equal_scores_and_zero_load():
    history = [(1, 0)] * 8
    assert compare_activity_load(0, 100, history).level == "Typical"
    assert compare_activity_load(5, 100, history).level is None
    assert compare_activity_load(0, 100, history[:-1]).level is None
    complete = load_total([0, 0])
    assert complete.points == 0 and complete.complete
    partial = load_total([None, 0])
    assert partial.points == 0 and not partial.complete
    assert load_total([None]).points is None


def test_load_ratings_follow_the_displayed_difference_from_typical_load():
    assert load_level(187.4, 132.5) == "High"
    assert load_level(8.5, 154.0) == "Low"
    assert load_level(227.3, 154.0) == "High"
    assert load_level(75, 100) == "Typical"
    assert load_level(125, 100) == "High"
    assert load_level(124.96, 100) == "High"
    assert load_level(160, 100) == "Very high"


@pytest.mark.parametrize(
    ("level", "flags", "checked", "expected"),
    [
        ("Typical", 0, 0, "unknown"),
        ("Typical", 0, 2, "steady"),
        ("Low", 0, 2, "light"),
        ("Typical", 1, 3, "monitor"),
        ("High", 0, 3, "monitor"),
        ("High", 2, 3, "prioritize"),
        ("Very high", 1, 1, "prioritize"),
        (None, 0, 3, "unknown"),
        (None, 2, 3, "monitor"),
    ],
)
def test_load_advice_requires_recovery_context_and_sufficient_coverage(
    level, flags, checked, expected
):
    assert load_advice(level, flags, checked) == expected


def test_recovery_comparisons_require_current_and_prior_measurements():
    assert compare_recovery(None, [55] * 7) is None
    assert compare_recovery(60, [55] * 6) is None
    comparison = compare_recovery(60, [54, 55, 55, 55, 56, 57, 82])
    assert comparison is not None
    assert (comparison.value, comparison.typical, comparison.samples) == (60, 55, 7)


def test_ongoing_month_uses_local_cutoff_and_distinguishes_shorter_months():
    zone = ZoneInfo("Europe/Amsterdam")
    now = datetime(2026, 3, 31, 10, 15, tzinfo=zone)
    selected, previous = load_windows(
        "month", date(2026, 3, 1), date(2026, 4, 1), now, date(2026, 1, 1)
    )
    february, january = previous[:2]
    assert selected.end == now
    assert not february.matches_elapsed and february.end == datetime(2026, 3, 1, tzinfo=zone)
    assert january.matches_elapsed and january.end == datetime(2026, 1, 31, 10, 15, tzinfo=zone)


def test_completed_week_uses_complete_prior_calendar_weeks():
    zone = ZoneInfo("Europe/Amsterdam")
    now = datetime(2026, 12, 2, 10, tzinfo=zone)
    selected, previous = load_windows(
        "week", date(2026, 11, 23), date(2026, 11, 30), now, date(2026, 9, 17)
    )
    assert selected.end == datetime(2026, 11, 30, tzinfo=zone)
    assert previous[0].start == datetime(2026, 11, 16, tzinfo=zone)
    assert previous[0].end == selected.start
    assert len(previous) == 10 and previous[-1].start.date() == date(2026, 9, 14)
