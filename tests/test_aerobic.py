from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from aerobic_data import Plan, easy, intervals, season, store_run
from test_dashboard import configure, request
from test_workouts import setup

from garmin_run_analyzer.aerobic import (
    aerobic_efficiency,
    assess,
    efficiency_report,
    observe,
    period_rows,
    rolling_median,
)
from garmin_run_analyzer.config import Config
from garmin_run_analyzer.planner_review import coaching_context
from garmin_run_analyzer.store import open_store

ZONE = ZoneInfo("Europe/Amsterdam")
DAY = date(2026, 11, 2)


def start(offset: int = 0) -> datetime:
    day = DAY + timedelta(days=offset)
    return datetime(day.year, day.month, day.day, 7, tzinfo=UTC)


def observed(tmp_path, *plans: Plan):
    config = Config(data=tmp_path)
    for index, plan in enumerate(plans):
        store_run(config, 500 + index, start(index), plan)
    with open_store(tmp_path) as store:
        rows = period_rows(store, ZONE, DAY - timedelta(days=1), DAY + timedelta(days=len(plans)))
    return {row["id"]: observe(row, ZONE) for row in rows}


def test_steady_segments_keep_runs_with_short_stops_and_skip_warm_up(tmp_path):
    results = observed(
        tmp_path,
        easy(50, 3.0, 142),
        easy(50, 3.0, 142, stops=[(900, 30), (1700, 45)]),
        Plan([(600, 2.5, 125), (2400, 3.0, 142), (600, 2.5, 125)]),
        easy(100, 3.0, 142),
    )
    constant, stopped, warm_up, long = (results[500 + index] for index in range(4))
    for item, reason in (constant, stopped, warm_up, long):
        assert reason is None
        assert item.speed_mps == pytest.approx(3.0, abs=0.03)
        assert item.heart_rate_bpm == pytest.approx(142, abs=2)
        assert 900 <= item.duration_s <= 1800  # One observation, never more than 30 minutes.
    # Aerobic decoupling keeps its strict uninterrupted whole-run eligibility.
    assert constant[0].decoupling_pct is not None and long[0].decoupling_pct is not None
    assert stopped[0].decoupling_pct is None


def test_unsuitable_runs_are_excluded_with_a_reason(tmp_path):
    results = observed(
        tmp_path,
        easy(50, 3.0, 142, stops=[(minute * 60, 90) for minute in range(8, 50, 4)]),
        intervals(1),
        easy(50, 3.0, 142, heart_rate_gap=(300, 2700)),
        easy(50, 3.0, 142, climb_per_km=30),
        easy(50, 3.0, 162),
        Plan([(3000, 3.0, 142)], kind="trail_running", climb_per_km=45),
    )
    reasons = [results[500 + index][1] for index in range(6)]
    assert reasons == [
        "no_steady_segment",
        "no_steady_segment",
        "heart_rate_coverage",
        "terrain",
        "not_aerobic",
        "terrain",
    ]


def test_structured_workouts_contribute_their_aerobic_section_only(tmp_path):
    section = Plan(
        [(2100, 3.0, 140), (180, 4.4, 168), (120, 2.9, 145), (180, 4.4, 168)],
        interval_workout=True,
    )
    results = observed(tmp_path, section, intervals(2))
    item, reason = results[500]
    assert reason is None and item.speed_mps == pytest.approx(3.0, abs=0.03)
    assert results[501][1] == "no_steady_segment"


def test_surfaces_stay_separate_and_power_is_optional(tmp_path):
    config = Config(data=tmp_path)
    store_run(config, 1, start(), easy(45, 3.0, 142))
    store_run(config, 2, start(1), easy(45, 3.0, 142, kind="treadmill_running"))
    store_run(config, 3, start(2), easy(45, 3.0, 142, power=False))
    with open_store(tmp_path) as store:
        rows = period_rows(store, ZONE, DAY, DAY + timedelta(days=3))
    outdoor = aerobic_efficiency(rows, ZONE, "outdoor")
    indoor = aerobic_efficiency(rows, ZONE, "indoor")
    assert outdoor["counts"]["activities_evaluated"] == 2
    assert indoor["counts"]["activities_evaluated"] == 1
    assert outdoor["counts"]["pace"] == 2 and outdoor["counts"]["power"] == 1
    assert aerobic_efficiency(rows, ZONE, "trail")["counts"]["activities_evaluated"] == 0


def test_comparison_uses_period_medians_instead_of_the_latest_run(tmp_path):
    plans = [easy(40 + 5 * (index % 6), 3.0, 142, seed=index) for index in range(10)]
    plans.append(easy(20, 2.4, 125))  # An atypical, short and slow latest run.
    results = observed(tmp_path, *plans)
    report = efficiency_report(list(results.values()))
    assert report["comparison_basis"]["heart_rate_bpm"] == pytest.approx(142, abs=1)
    # Runs of different total length are comparable; the short latest run is not eligible.
    assert report["counts"]["pace"] == 10 and report["counts"]["heart_rate"] == 10
    assert results[510][1] == "no_steady_segment"


def series(changes: list[float], *, spacing: int = 7, base: float = 330) -> list:
    return [
        (DAY + timedelta(days=spacing * index), base + change)
        for index, change in enumerate(changes)
    ]


def test_trend_assessment_requires_spread_out_and_meaningful_changes():
    noise = [2, -3, 1, 0, -2, 3, -1, 2, -2, 1, 0, -1]
    improving = [value - index * 1.5 for index, value in enumerate(noise)]
    declining = [value + index * 1.5 for index, value in enumerate(noise)]
    assert assess(series(improving), "pace")["status"] == "improving"
    assert assess(series(declining), "pace")["status"] == "declining"
    assert assess(series(noise), "pace")["status"] == "stable"
    assert assess(series(noise[:7]), "pace")["reason"] == "too_few_observations"
    assert assess(series(improving, spacing=1), "pace")["reason"] == "too_short_time_span"
    concentrated = series(improving[:11], spacing=0) + [(DAY + timedelta(days=60), 300.0)]
    assert assess(concentrated, "pace")["reason"] == "observations_concentrated_in_time"
    power = assess(series(declining, base=200), "power")
    assert power["status"] == "higher"  # Recorded power is not judged as better or worse.
    trend = rolling_median(
        series(noise), [DAY + timedelta(days=offset) for offset in range(-5, 90)]
    )
    assert trend[0] is None and trend[-1] is None and any(value is not None for value in trend)


def test_trend_line_runs_through_sparse_observations_and_breaks_long_gaps():
    days = [date(2026, 1, 1) + timedelta(days=offset) for offset in range(365)]
    sparse = [
        (date(2026, 1, 10) + timedelta(days=13 * index), 330.0 - index) for index in range(12)
    ]
    later = [(date(2026, 8, 1) + timedelta(days=13 * index), 318.0 - index) for index in range(10)]
    line = rolling_median(sparse + later, days)
    measured = [day for day, value in zip(days, line, strict=True) if value is not None]
    assert measured[0] == sparse[0][0] and measured[-1] == later[-1][0]
    first_part = [line[days.index(sparse[0][0]) + offset] for offset in range(13 * 11 + 1)]
    assert all(value is not None for value in first_part)  # One continuous line, not fragments.
    gap = (sparse[-1][0], later[0][0])
    assert all(
        value is None for day, value in zip(days, line, strict=True) if gap[0] < day < gap[1]
    )
    assert line[days.index(sparse[0][0])] > line[days.index(later[-1][0])]


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    data = tmp_path_factory.mktemp("season")
    season(Config(data=data), date(2026, 8, 1), 120)
    return data


def test_website_and_coaching_context_share_one_analysis(history, monkeypatch, tmp_path):
    now = datetime(2026, 11, 28, 17, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with open_store(history) as store:
        rows = period_rows(store, ZONE, date(2026, 8, 31), date(2026, 11, 28))
    expected = aerobic_efficiency(rows, ZONE, "outdoor")
    assert expected["assessment"] == "improving"
    assert expected["trends"]["heart_rate"]["status"] == "improving"
    assert expected["counts"]["eligible_efficiency_activities"] >= 40
    assert expected["counts"]["pace"] > expected["counts"]["decoupling"]

    service, _ = setup(tmp_path)
    service.cfg = Config(data=history, workouts=service.cfg.workouts)
    service.clock = lambda: now
    context = coaching_context(service, "2026-11-28")["aerobic_efficiency"]
    assert context["period"] == {"start_date": "2026-08-31", "end_date": "2026-11-28"}
    outdoor = context["by_surface"]["outdoor"]
    assert outdoor["counts"] == expected["counts"] and outdoor["trends"] == expected["trends"]
    assert "series" not in outdoor and outdoor["limitations"]

    with configure(history, monkeypatch) as server:
        page = request(server, "/performance?period=rolling90&date=2026-11-28")[2]
        eligible = expected["counts"]["eligible_efficiency_activities"]
        assert f"{eligible} vergelijkbare aerobe lopen" in page
        assert "Trend: verbetert" in page and "Hartslag bij" in page
        assert f"<span>{expected['counts']['pace']} lopen</span>" in page
        assert "Niet meegeteld:" in page and '"scatter": true' not in page
        assert "&quot;scatter&quot;:true" in page
        with open_store(history) as store:
            september = aerobic_efficiency(
                period_rows(store, ZONE, date(2026, 9, 1), date(2026, 9, 30)), ZONE, "outdoor"
            )["counts"]["eligible_efficiency_activities"]
        assert 0 < september < eligible
        month = request(server, "/performance?period=month&date=2026-09-15")[2]
        assert f"{september} vergelijkbare aerobe lopen" in month
        english = request(server, "/performance?period=rolling90&date=2026-11-28&lang=en")[2]
        assert f"{eligible} comparable aerobic runs" in english and "Trend: improving" in english
