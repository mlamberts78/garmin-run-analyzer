from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from garmin_run_analyzer.training_load import compare_run_load, load_total, load_windows


@pytest.mark.parametrize(
    ("score", "level"),
    [(10, "Low"), (90, "Typical"), (150, "High"), (180, "Very high")],
)
def test_run_rating_uses_earlier_scores_in_the_reference_window(score, level):
    started = 2_000_000_000
    history = [(started - i * 86400, float(i * 20)) for i in range(1, 9)]
    history += [(started, 600), (started + 1, 1000), (started - 91 * 86400, 0)]
    comparison = compare_run_load(score, started, history)
    assert (comparison.level, comparison.typical, comparison.count) == (level, 90, 8)


def test_run_rating_handles_a_short_baseline_equal_scores_and_zero_load():
    history = [(1, 0)] * 8
    assert compare_run_load(0, 100, history).level == "Typical"
    assert compare_run_load(0, 100, history[:-1]).level is None
    complete = load_total([0, 0])
    assert complete.points == 0 and complete.complete
    partial = load_total([None, 0])
    assert partial.points == 0 and not partial.complete
    assert load_total([None]).points is None


def test_ongoing_month_uses_local_cutoff_and_distinguishes_shorter_months():
    zone = ZoneInfo("Europe/Amsterdam")
    now = datetime(2026, 3, 31, 10, 15, tzinfo=zone)
    selected, previous = load_windows("month", date(2026, 3, 1), date(2026, 4, 1), now)
    february, january = previous[:2]
    assert selected.end == now
    assert not february.matches_elapsed and february.end == datetime(2026, 3, 1, tzinfo=zone)
    assert january.matches_elapsed and january.end == datetime(2026, 1, 31, 10, 15, tzinfo=zone)


def test_completed_week_uses_complete_prior_calendar_weeks():
    zone = ZoneInfo("Europe/Amsterdam")
    now = datetime(2026, 12, 2, 10, tzinfo=zone)
    selected, previous = load_windows("week", date(2026, 11, 23), date(2026, 11, 30), now)
    assert selected.end == datetime(2026, 11, 30, tzinfo=zone)
    assert previous[0].start == datetime(2026, 11, 16, tzinfo=zone)
    assert previous[0].end == selected.start
