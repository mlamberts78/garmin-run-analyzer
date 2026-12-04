"""Regression tests for dashboard usability: current data, coaching updates and progress."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
from test_dashboard import configure, request
from test_planner import fake_events, indoor
from test_workouts import NOW, setup, threshold

from garmin_run_analyzer.config import AthleteProfile, Config
from garmin_run_analyzer.dashboard import activity_detail
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.mcp_server import RunReports
from garmin_run_analyzer.planner_events import refresh_events
from garmin_run_analyzer.planner_preferences import PlanningPreferences, training_profile
from garmin_run_analyzer.planner_review import review_period
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.web_components import (
    coaching_update_panel,
    markdown_preview,
    period_label,
)
from garmin_run_analyzer.workout_model import MultisportPlan, StructuredWorkout

TODAY = date(2026, 12, 2)  # NOW in local time (Wednesday, ISO week 49)


def local(day: date, hour: int = 7) -> datetime:
    return datetime.fromisoformat(f"{day.isoformat()}T{hour:02d}:00:00+01:00")


def run(name: str, day: date, metres: int, classification: str = "easy") -> StructuredWorkout:
    return StructuredWorkout.model_validate(
        {
            "name": name,
            "sport_type": "running",
            "classification": classification,
            "scheduled_date": day.isoformat(),
            "steps": [{"kind": "run", "duration": {"type": "distance", "value": metres}}],
        }
    )


def publish(service, plan: MultisportPlan) -> None:
    result = service.submit_multisport(plan)
    if result["status"] == "in_progress":
        result = service.continue_plan(result["operation_id"])
    assert result["status"] == "succeeded", result


def save_update(config, period: str, day: str, markdown: str, at: datetime) -> None:
    RunReports(config, clock=lambda: at).save_coaching_update(period, day, markdown)


# Coaching updates


def test_coaching_update_follows_the_applicable_period_not_the_latest_edit(tmp_path):
    config = Config(data=tmp_path)
    with open_store(tmp_path, write=True) as store, store.db:
        assert store.applicable_coaching_update(TODAY) == (None, "")
    save_update(config, "week", "2026-11-10", "Week 46.", NOW - timedelta(days=20))
    with open_store(tmp_path) as store:
        row, relation = store.applicable_coaching_update(TODAY)
        assert row["markdown"] == "Week 46." and relation == "previous"
    save_update(config, "month", "2026-12-01", "December focus.", NOW - timedelta(days=2))
    with open_store(tmp_path) as store:
        row, relation = store.applicable_coaching_update(TODAY)
        assert row["markdown"] == "December focus." and relation == "month"
    save_update(config, "week", "2026-12-09", "Next week planned.", NOW)
    with open_store(tmp_path) as store:
        row, relation = store.applicable_coaching_update(TODAY)
        assert row["markdown"] == "Next week planned." and relation == "upcoming"
    save_update(config, "week", "2026-12-01", "Current week.", NOW - timedelta(days=3))
    # A retrospective edit of an older week must not replace the current update.
    save_update(config, "week", "2026-11-24", "Edited review.", NOW + timedelta(hours=1))
    with open_store(tmp_path) as store:
        row, relation = store.applicable_coaching_update(TODAY)
        assert row["markdown"] == "Current week." and relation == "current"
        assert row["period_start"] == "2026-11-30"


def test_coaching_update_panel_labels_period_and_folds_long_updates(tmp_path):
    config = Config(data=tmp_path)
    long = "## Week 49\n\nShort summary.\n\n" + "\n\n".join(
        f"Paragraph {index} " + "detail " * 30 for index in range(4)
    )
    long += "\n\n<script>unsafe()</script>\n"
    save_update(config, "week", "2026-12-02", long, NOW)
    save_update(config, "month", "2026-12-02", "December.", NOW)
    with open_store(tmp_path) as store:
        week = store.coaching_update("week", date(2026, 11, 30))
        month = store.coaching_update("month", date(2026, 12, 1))
    zone = config.timezone
    from zoneinfo import ZoneInfo

    panel = coaching_update_panel(
        week, ZoneInfo(zone), calendar_link=True, relation="upcoming", compact=True
    )
    assert "<strong>Week 49</strong>" in panel and "30 november – 6 december 2026" in panel
    assert '<span class="pill">Komende week</span>' in panel
    assert "Bijgewerkt" in panel and "2 december 2026, 18:00 CET" in panel
    assert "Volledige update tonen" in panel and "Short summary." in panel
    assert "&lt;script&gt;unsafe()&lt;/script&gt;" in panel and "<script>" not in panel
    assert 'href="/planner?period=week&amp;date=2026-11-30"' in panel
    head, rest = markdown_preview(long)
    assert head.startswith("## Week 49") and head + rest == long and rest
    assert markdown_preview("Short.") == ("Short.", "")
    monthly = coaching_update_panel(month, ZoneInfo(zone), relation="month")
    assert "<strong>December 2026</strong>" in monthly and "Maandupdate" in monthly
    assert "Volledige update tonen" not in monthly


def test_events_link_to_the_applicable_coaching_assessment(tmp_path, monkeypatch):
    service, fake = setup(tmp_path)
    fake_events(fake)
    refresh_events(service)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        page = request(server, "/planner/events")[2]
        assert "Er is nog geen coachupdate met een beoordeling" in page
        save_update(service.cfg, "week", "2026-11-24", "Race goal looks realistic.", NOW)
        page = request(server, "/planner/events")[2]
        assert "Laatste beoordeling van je wedstrijddoelen" in page
        assert '<span class="pill">Eerdere update</span>' in page
        assert "<strong>Week 48</strong>" in page and "Beoordeling bekijken" in page
        assert 'href="/planner?period=week&amp;date=2026-11-23"' in page
        assert "Synthetic 10 Miles" in page and "Doel 1:15:00 · 4:40 /km" in page


# Latest activity and the Today panel


@pytest.mark.parametrize(
    ("activity", "expected", "path"),
    [
        (
            Run(71, "running", local(TODAY), {"distance_m": 10000, "timer_s": 3000}),
            ("10,00 km", "50:00", "5:00 /km"),
            "/runs/71",
        ),
        (
            Activity(
                72,
                "road_biking",
                local(TODAY),
                {
                    "distance_m": 36000,
                    "timer_s": 3600,
                    "heart_rate_bpm": 130,
                    "power_w": 190,
                    "activity_training_load": 55,
                },
            ),
            ("36,00 km", "1:00:00", "36,0 km/u", "130 bpm", "190 W", "55,0"),
            "/activities/72",
        ),
        (
            Activity(
                73,
                "indoor_rowing",
                local(TODAY),
                {"distance_m": 6000, "timer_s": 1500, "stroke_rate_spm": 26},
            ),
            ("25:00", "6,00 km", "2:05 /500 m", "26 spm"),
            "/activities/73",
        ),
    ],
)
def test_dashboard_shows_the_latest_activity_of_any_sport(
    tmp_path, monkeypatch, activity, expected, path
):
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.discover(Run(70, "running", local(TODAY - timedelta(days=2)), {}), 0)
            if isinstance(activity, Run):
                store.discover(activity, NOW.timestamp())
            else:
                store.discover_activity(activity, NOW.timestamp())
        RunReports(server.config, clock=lambda: NOW).save_activity_analysis(
            activity.id, "Saved analysis."
        )
        page = request(server, "/")[2]
        latest = page.split('class="panel athlete-latest"', 1)[1].split("</section>", 1)[0]
        assert "<h2>Laatste activiteit</h2>" in latest and f'href="{path}"' in latest
        assert f'href="{path}#chatgpt-analysis"' in latest
        assert all(value in latest for value in expected)
        assert "/runs/70" not in latest


def test_today_shows_completed_unplanned_and_remaining_workouts(tmp_path, monkeypatch):
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    service, _ = setup(tmp_path)
    service.save_preferences(PlanningPreferences(max_sessions_per_day=3))
    linked = service.submit_workout("create_schedule", run("Easy 8 km", TODAY, 8000))
    service.submit_workout("create_schedule", threshold(TODAY.isoformat()), additional=True)
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover(Run(81, "running", local(TODAY), {"distance_m": 8100, "timer_s": 2700}), 0)
        store.discover_activity(
            Activity(82, "walking", local(TODAY, 12), {"distance_m": 3000, "timer_s": 2400}), 0
        )
    service.associate(linked["occurrence_id"], 81)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        top = request(server, "/")[2].split('<div class="today-grid">', 1)[1]
        today = top.split("</section>", 1)[0]
        assert "3 trainingen vandaag" in today and "Geen workout gepland" not in today
        done = today.split("Easy 8 km", 1)[1].split("</li>", 1)[0]
        assert "Uitgevoerd" in done and "8,10 km · 45:00" in done and 'href="/runs/81"' in done
        assert "Threshold 3 × 6" in today and "Gepland in Garmin" in today
        walk = today.split('href="/activities/82">Wandelen</a>', 1)[1].split("</li>", 1)[0]
        assert "Uitgevoerd · extra activiteit" in walk and "3,00 km · 40:00" in walk
        assert today.count('href="/runs/81"') == 1


def test_today_keeps_rest_days_and_optional_workouts_visible(tmp_path, monkeypatch):
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    service, _ = setup(tmp_path)
    service.save_preferences(
        PlanningPreferences.model_validate({"mandatory_rest_days": ["wednesday"]})
    )
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover_activity(
            Activity(91, "walking", local(TODAY, 12), {"distance_m": 2000, "timer_s": 1500}), 0
        )
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        today = request(server, "/")[2].split('<div class="today-grid">', 1)[1]
        today = today.split("</section>", 1)[0]
        assert "Rustdag volgens je planning" in today and "Wandelen" in today
        assert '<p class="today-state">Rustdag</p>' not in today

    (tmp_path / "optional").mkdir()
    optional, _ = setup(tmp_path / "optional")
    optional.save_preferences(PlanningPreferences(max_sessions_per_day=3))
    plan = MultisportPlan.model_validate(
        {
            "name": "Optional day",
            "start_date": TODAY.isoformat(),
            "end_date": TODAY.isoformat(),
            "sessions": [
                {"workout": threshold(TODAY.isoformat()).model_dump(), "role": "required"},
                {
                    "workout": indoor("cycling", TODAY.isoformat()).model_dump(),
                    "role": "optional",
                    "selected": True,
                },
            ],
        }
    )
    publish(optional, plan)
    with configure(tmp_path / "optional", monkeypatch, workouts=True) as server:
        server.workouts = optional
        today = request(server, "/")[2].split('<div class="today-grid">', 1)[1]
        today = today.split("</section>", 1)[0]
        assert "Threshold 3 × 6" in today and "Indoor cycling" in today
        assert "Optioneel" in today


# Athlete preferences


def test_saved_training_preferences_override_configured_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    service, _ = setup(tmp_path)
    service.cfg = replace(service.cfg, athlete=AthleteProfile(weekly_runs=5, weekly_km=40))
    assert training_profile(service.cfg).distance_target() == (40, 40)
    assert training_profile(service.cfg).weekly_runs == 5
    service.save_preferences(
        PlanningPreferences.model_validate(
            {"running_sessions": 0, "running_distance_km": [55, 60], "easy_time_percent": [70, 80]}
        )
    )
    profile = training_profile(service.cfg)
    assert profile.weekly_runs == 0 and profile.distance_target() == (55, 60)
    assert (profile.easy_min, profile.easy_max) == (70, 80)
    assert service.status()["weekly_running_sessions"] == 0
    assert service.weekly_routine()["weekly_running_sessions"] == 0
    missing = Config(data=tmp_path / "empty", athlete=AthleteProfile(weekly_runs=3))
    assert training_profile(missing).weekly_runs == 3
    service.save_preferences(PlanningPreferences(running_sessions=4))
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        page = request(server, "/")[2]
        assert "Voorkeur 4 per week" in page and "Weekdoel" not in page


# Planned-versus-completed progress


def test_progress_separates_required_optional_and_additional_training(tmp_path, monkeypatch):
    service, _ = setup(tmp_path)
    service.save_preferences(PlanningPreferences(max_sessions_per_day=3))
    monday = date(2026, 11, 30)
    done = service.submit_workout("create_schedule", run("Easy 10 km", monday, 10000))
    service.submit_workout("create_schedule", run("Missed 6 km", monday + timedelta(days=1), 6000))
    cancelled = service.submit_workout("create_schedule", run("Dropped", TODAY, 5000))
    service.submit_workout("create_schedule", run("Long 18 km", monday + timedelta(days=6), 18000))
    plan = MultisportPlan.model_validate(
        {
            "name": "Thursday options",
            "start_date": "2026-12-03",
            "end_date": "2026-12-03",
            "sessions": [
                {
                    "workout": indoor("cycling", "2026-12-03").model_dump(),
                    "role": "alternative",
                    "alternative_group": "main",
                    "selected": True,
                },
                {
                    "workout": indoor("rowing", "2026-12-03").model_dump(),
                    "role": "alternative",
                    "alternative_group": "main",
                },
                {
                    "workout": indoor("rowing", "2026-12-03", name="Extra row").model_dump(),
                    "role": "optional",
                    "selected": True,
                },
            ],
        }
    )
    publish(service, plan)
    with open_store(tmp_path, write=True) as store, store.db:
        # Completed with a shorter distance than planned, plus an unplanned run.
        store.discover(Run(61, "running", local(monday), {"distance_m": 9200, "timer_s": 3000}), 0)
        store.discover(Run(62, "running", local(TODAY), {"distance_m": 4000, "timer_s": 1500}), 0)
        store.db.execute(
            "UPDATE workout_occurrences SET state='cancelled' WHERE id=?",
            (cancelled["occurrence_id"],),
        )
    service.associate(done["occurrence_id"], 61)
    review = review_period(service, monday, monday + timedelta(days=6))
    running = review["adherence"]["by_sport"]["running"]
    assert running["required"] == {
        "planned": 3,
        "completed": 1,
        "remaining": 1,
        "not_completed": 1,
    }
    assert running["according_to_plan"]["distance_m"]["recorded_sum"] == 9200
    assert running["additional"]["sessions"] == 1
    assert running["additional"]["distance_m"]["recorded_sum"] == 4000
    rowing = review["adherence"]["by_sport"]["rowing"]
    # The unselected alternative is neither planned nor missed; the optional row is open.
    assert rowing["required"]["planned"] == 0 and rowing["optional"] == {
        "planned": 1,
        "completed": 0,
    }
    assert review["adherence"]["by_sport"]["cycling"]["required"]["remaining"] == 1
    assert review["actual"]["by_sport"]["running"]["distance_m"]["recorded_sum"] == 13200

    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = service
        week = request(server, "/planner?date=2026-11-30&period=week")[2]
        progress = week.split('class="panel planner-progress"', 1)[1].split("</section>", 1)[0]
        assert "13,20 km / 34,00 km" in progress
        assert "<span>1 van 3 verplichte workouts</span>" in progress
        assert "<span>extra 4,00 km</span>" in progress
        assert "<span>optioneel 0 van 1</span>" in progress
        grid = week.split('<div class="planner-calendar">', 1)[1]
        extra = grid.split('href="/runs/62"', 1)[1].split("</li>", 1)[0]
        assert "Extra activiteit" in extra and "Geen gekoppelde workout" not in extra
        monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
        home = request(server, "/")[2]
        dashboard = home.split('class="panel planner-progress"', 1)[1].split("</section>", 1)[0]
        assert "<h2>Voortgang</h2>" in dashboard and "1 van 3 verplichte workouts" in dashboard
        assert home.index("Gekozen periode") < home.index('class="panel planner-progress"')
        assert (
            home.index("Actueel") < home.index("<h2>Herstel</h2>") < home.index("Gekozen periode")
        )
        english = request(server, "/?lang=en")[2]
        assert "<span>1 of 3 required workouts</span>" in english
        assert "<span>additional 4.00 km</span>" in english


# Activity details


def stored_activity(tmp_path, activity: Activity):
    with open_store(tmp_path, write=True) as store, store.db:
        store.discover_activity(activity, 0)
    with open_store(tmp_path) as store:
        return store.activity_summary(activity.id)


@pytest.mark.parametrize(
    ("kind", "metrics", "primary", "secondary"),
    [
        (
            "road_biking",
            {
                "distance_m": 40000,
                "timer_s": 4800,
                "speed_mps": 8.3,
                "heart_rate_bpm": 131,
                "cycling_cadence_rpm": 88,
                "power_w": 185,
                "normalized_power_w": 201,
                "max_power_w": 610,
                "ftp_w": 250,
                "training_stress_score": 80,
            },
            ("Gemiddelde cadans", "Genormaliseerd vermogen", "Gemiddeld vermogen"),
            ("Hoogste vermogen", "FTP bij activiteit", "Trainingsstress (TSS)"),
        ),
        (
            "indoor_rowing",
            {
                "distance_m": 6000,
                "timer_s": 1500,
                "stroke_rate_spm": 25,
                "stroke_count": 600,
                "max_heart_rate_bpm": 160,
            },
            ("Gemiddeld tempo", "Slagfrequentie"),
            ("Aantal slagen", "Hoogste hartslag"),
        ),
        (
            "yoga",
            {"timer_s": 3600, "calories_kcal": 200},
            ("Timertijd",),
            ("Calorieën",),
        ),
    ],
)
def test_activity_details_put_primary_measurements_first(
    tmp_path, kind, metrics, primary, secondary
):
    from zoneinfo import ZoneInfo

    row = stored_activity(tmp_path, Activity(55, kind, local(TODAY), metrics))
    page = activity_detail(row, ZoneInfo("Europe/Amsterdam"), "", "", [])
    top, _, more = page.partition("<summary>Meer metingen</summary>")
    assert all(f"<dt>{label}</dt>" in top for label in primary)
    assert all(f"<dt>{label}</dt>" in more for label in secondary)
    assert "Gemiddelde hartslag" not in page or "heart_rate_bpm" in metrics


# Period navigation


def test_navigation_carries_supported_periods_between_pages(tmp_path, monkeypatch):
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    with configure(tmp_path, monkeypatch) as server:
        page = request(server, "/summary?period=month&date=2026-11-15")[2]
        carried = "?period=month&amp;date=2026-11-15"
        for path in ("/", "/summary", "/performance", "/health"):
            assert f'<a href="{path}{carried}"' in page
        assert '<a href="/planner">Agenda</a>' in page
        assert carried not in request(server, "/summary")[2]
        assert carried not in request(server, "/planner/events")[2]
        health = request(server, f"/health{carried.replace('&amp;', '&')}")[0]
        performance = request(server, f"/performance{carried.replace('&amp;', '&')}")[0]
        assert health == performance == 200
        week = request(server, "/?period=week&date=2025-12-31")[2]
        assert "Week 1 · 29 december 2025 – 4 januari 2026" in week
        assert 'href="/health?period=week&amp;date=2025-12-31"' in week
    assert period_label("day", TODAY, TODAY + timedelta(days=1)) == "Woensdag 2 december 2026"
    assert period_label("month", date(2026, 12, 1), date(2027, 1, 1)) == "December 2026"


# Health overview


def test_health_overview_omits_empty_cards_and_keeps_detail_links(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: NOW)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(NOW.timestamp()))
            store.save_health(
                [
                    (
                        "Europe/Amsterdam",
                        "2026-12-01",
                        "daily_summary",
                        NOW.timestamp(),
                        json.dumps(
                            {"values": {"resting_heart_rate": 48}, "timestamps": {}, "series": {}}
                        ),
                    )
                ]
            )
        page = request(server, "/health?period=week&date=2026-12-02")[2]
        assert "<h2>Herstelmetingen</h2>" in page and "49 bpm" not in page
        assert "Geen meting in deze periode:" in page
        assert 'metric=hrv_nightly_average">Nachtelijke HRV</a>' in page
        assert "Geen metingen in deze periode voor" in page and "<h2>Slaap</h2>" not in page
        assert page.count("<h2>Herstel</h2>") == 1
