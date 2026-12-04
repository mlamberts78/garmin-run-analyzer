from __future__ import annotations

import io
import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from errno import EACCES
from html import unescape
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from conftest import START, synthetic_fit

from garmin_run_analyzer.cli import dashboard_requests, read_status
from garmin_run_analyzer.config import Config, WorkoutConfig
from garmin_run_analyzer.dashboard import Dashboard, Handler, timeline
from garmin_run_analyzer.fit import decode
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.health_data import DATASETS
from garmin_run_analyzer.mcp_server import RunReports
from garmin_run_analyzer.payload import build_activity
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.tunnel_status import LAST_REPORT_FILE, STATUS_FILE
from garmin_run_analyzer.util import (
    ARCHIVE_REQUEST,
    ENRICHMENT_REQUEST,
    SYNC_REQUEST,
    health_request_path,
    history_request_path,
    process_lock,
    run_retry_path,
    training_request_path,
    utcnow,
    zone_request_path,
)
from garmin_run_analyzer.worker import Worker

CLOUDFLARE_HOST = "garmin.example.com"
CLOUDFLARE_HEADERS = (
    ("CF-Connecting-IP", "203.0.113.42"),
    ("X-Forwarded-For", "203.0.113.42"),
    ("X-Forwarded-Proto", "https"),
)


class Request:
    def __init__(self, raw: bytes):
        self.input = io.BytesIO(raw)
        self.output = bytearray()

    def settimeout(self, _: int):
        pass

    def makefile(self, _mode: str, _buffering: int):
        return self.input

    def sendall(self, data: bytes):
        self.output.extend(data)


def request(
    server,
    path,
    *,
    host="127.0.0.1:2000",
    body=None,
    origin=None,
    peer="127.0.0.1",
    request_headers=(),
):
    method = "POST" if body is not None else "GET"
    lines = [f"{method} {path} HTTP/1.0", f"Host: {host}"]
    lines.extend(f"{key}: {value}" for key, value in request_headers)
    if body is not None:
        body = urlencode(body)
        lines.extend(
            [
                f"Origin: {origin or 'http://' + host}",
                "Content-Type: application/x-www-form-urlencoded",
                f"Content-Length: {len(body)}",
            ]
        )
    sock = Request(("\r\n".join(lines) + "\r\n\r\n" + (body or "")).encode())
    Handler(sock, (peer, 12345), server)
    headers, content = sock.output.decode().split("\r\n\r\n", 1)
    return int(headers.split()[1]), headers, content


def configure(tmp_path, monkeypatch, *, calendar_url="", workouts=False):
    monkeypatch.setattr(Dashboard, "server_bind", lambda _: None)
    monkeypatch.setattr(Dashboard, "server_activate", lambda _: None)
    config = Config(
        data=tmp_path,
        secrets=tmp_path,
        calendar_url=calendar_url,
        workouts=WorkoutConfig(enabled=workouts),
    )
    return Dashboard(("127.0.0.1", 0), config, lambda: {**read_status(config), "worker": "healthy"})


def test_login_free_dashboard_accepts_lan_and_cloudflare_access(tmp_path, monkeypatch):
    with configure(tmp_path, monkeypatch) as server:
        assert not (tmp_path / "dashboard_password").exists()
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(START.timestamp()))
        assert request(server, "/", host="192.168.2.3:2000", peer="192.168.2.40")[0] == 200
        assert request(server, "/", host="rocky.lan:2000", peer="::ffff:192.168.2.40")[0] == 200
        proxy = {
            "host": CLOUDFLARE_HOST,
            "peer": "172.18.0.2",
            "request_headers": CLOUDFLARE_HEADERS,
        }
        code, headers, _ = request(server, "/", **proxy)
        assert code == 200 and "WWW-Authenticate" not in headers
        assert request(server, "/dashboard.js", **proxy)[0] == 200
        external = proxy | {"peer": "198.51.100.10"}
        assert request(server, "/", **external)[0] == 403
        form = {"csrf": server.csrf}
        assert (
            request(
                server,
                "/sync",
                host=CLOUDFLARE_HOST,
                request_headers=(*CLOUDFLARE_HEADERS, ("X-Forwarded-Host", "outside.invalid")),
                origin="https://outside.invalid",
                body=form,
            )[0]
            == 403
        )
        assert request(server, "/sync", body={"csrf": "bad"})[0] == 403
        assert (
            request(server, "/sync", body=form, origin=f"https://{CLOUDFLARE_HOST}", **external)[0]
            == 403
        )
        assert (
            request(server, "/sync", body=form, origin=f"https://{CLOUDFLARE_HOST}", **proxy)[0]
            == 303
        )


def test_training_planner_requires_local_access_and_exact_website_approval(tmp_path, monkeypatch):
    from test_workouts import DAY, setup, threshold

    manager, fake = setup(tmp_path)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts = manager
        assert request(server, "/planner", peer="8.8.8.8")[0] == 403
        assert request(server, "/planner?period=month")[0] == 200
        calendar = request(server, "/planner?period=month&date=2026-12-15")[2]
        today = manager.today().isoformat()
        assert '<a href="/planner" aria-current=page>Agenda</a>' in calendar
        assert '<a href="/summary">Training</a>' in calendar
        assert calendar.count('class="planner-day planner-today') == 1
        assert f'<time datetime="{today}" aria-current="date">' in calendar
        assert '<span class="today-badge">Vandaag</span>' in calendar
        assert 'href="/planner?period=month">Vandaag</a>' in calendar
        other_month = request(server, "/planner?period=month&date=2027-02-15")[2]
        assert "planner-today" not in other_month and "today-badge" not in other_month
        assert "data-workout-builder" in request(server, "/planner/builder")[2]
        assert "/planner" in request(server, "/summary")[2]
        valid = {"csrf": server.csrf, "workout": threshold(DAY).model_dump_json()}
        assert (
            request(server, "/planner/preview", body=valid, origin="https://outside.invalid")[0]
            == 403
        )
        assert request(server, "/planner/preview", body=valid | {"csrf": "invalid"})[0] == 403
        assert request(server, "/planner/preview", body=valid | {"workout": "{}"})[0] == 400
        code, headers, _ = request(server, "/planner/preview", body=valid)
        assert code == 303
        path = re.search(r"Location: (\S+)", headers)[1]
        identifier = path.rsplit("=", 1)[-1]
        assert "49:00" in request(server, path)[2]
        assert "wacht op goedkeuring".lower() in request(server, path)[2].lower()
        assert (
            request(server, "/planner/publish", body={"id": identifier, "csrf": server.csrf})[0]
            == 400
        )
        assert not fake.calls
        assert (
            request(
                server,
                "/planner/approve",
                body={"id": identifier, "csrf": server.csrf, "confirm": "approve"},
            )[0]
            == 303
        )
        assert not fake.calls
        assert (
            request(server, "/planner/publish", body={"id": identifier, "csrf": server.csrf})[0]
            == 303
        )
        assert "Gepland in Garmin" in request(server, "/planner")[2]
        assert request(server, "/planner/workout?id=100")[0] == 200
        assert fake.calls == ["create", "schedule"]


def test_activity_detail_renders_safe_markdown_and_removes_only_the_analysis(tmp_path, monkeypatch):
    markdown = """### Training review

The pacing stayed **steady** and *controlled*.

- Easy start
- Even finish

| Metric | Value |
| ------ | ----- |
| Pace | 6:00 |

<script>unsafe()</script>

<img src=x onerror=unsafe()>

[unsafe link](javascript:unsafe()) ![remote image](https://example.invalid/photo)
"""
    sample = json.loads(Path("docs/examples/run.json").read_text())
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(Run(100, "running", START, {}), START.timestamp())
                store.finish(100, START.timestamp(), sample | {"activity_id": 100})
                for ident in range(101, 118):
                    started = START + timedelta(minutes=ident - 100)
                    store.discover_activity(
                        Activity(ident, "walking", started, {}), START.timestamp()
                    )
            store.export_pending()
        reports = RunReports(server.config, clock=lambda: START)
        for ident in (100, 101):
            reports.save_activity_analysis(ident, markdown)
        calendar = request(server, "/planner?date=2026-10-25")[2]
        assert 'href="/runs/100#chatgpt-analysis"' in calendar
        assert 'href="/activities/101#chatgpt-analysis"' in calendar
        assert "Training review" not in calendar
        assert "ChatGPT-analyse" not in request(server, "/activities/102")[2]
        listing = request(server, "/activities?size=30")[2]
        assert 'class="analysis-link" href="/runs/100#chatgpt-analysis"' in listing
        assert 'class="analysis-link" href="/activities/101#chatgpt-analysis"' in listing
        assert "/activities/102#chatgpt-analysis" not in listing

        for detail, ident in (("/runs/100", 100), ("/activities/101", 101)):
            _, _, page = request(server, detail)
            heading = page.split("<h1>", 1)[1].split("</div>", 1)[0]
            assert '<a href="#chatgpt-analysis">ChatGPT-analyse lezen</a>' in heading
            assert "opgeslagen 25 oktober 2026, 02:15 CET" in heading
            assert page.index('id="chatgpt-analysis"') < page.index('id="training-analysis"')
            analysis = page.split('id="chatgpt-analysis"', 1)[1].split("</section>", 1)[0]
            assert "<h3>Training review</h3>" in analysis
            assert (
                "<p>The pacing stayed <strong>steady</strong> and <em>controlled</em>." in analysis
            )
            assert "<li>Easy start</li>" in analysis and "<td>6:00</td>" in analysis
            assert f'<time datetime="{START.isoformat()}">' in analysis
            assert "<script>" not in analysis and "&lt;script&gt;" in analysis
            assert "<img" not in analysis and "href=" not in analysis
            url = f"{detail}/chatgpt-analysis/remove"
            assert request(server, url, body={"csrf": "invalid"})[0] == 403
            status, headers, _ = request(server, url, body={"csrf": server.csrf})
            assert status == 303 and f"Location: {detail}" in headers
            assert reports.get_activity_analysis(ident)["status"] == "not_saved"
            assert "ChatGPT-analyse" not in request(server, detail)[2]
            assert f"{detail}#chatgpt-analysis" not in request(server, "/activities?size=30")[2]
        assert "#chatgpt-analysis" not in request(server, "/planner?date=2026-10-25")[2]


def test_coaching_update_cards_follow_the_selected_calendar_period(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 23, 30, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        assert 'class="panel coaching-update"' not in request(server, "/")[2]
        assert 'class="panel coaching-update"' not in request(server, "/planner")[2]

        older = RunReports(server.config, clock=lambda: now - timedelta(days=1))
        older.save_coaching_update("week", "2026-11-25", "Previous week's progress.")
        older.save_coaching_update("month", "2026-12-01", "December's training focus.")
        reports = RunReports(server.config, clock=lambda: now)
        reports.save_coaching_update(
            "week",
            "2026-12-03",
            "**Rustig** on Thursday.\n\n<script>unsafe()</script>\n\n![image](https://example.invalid/x)",
        )

        status, _, overview = request(server, "/?lang=en")
        assert status == 200 and "<h2>Coach Update</h2>" in overview
        assert (
            "<strong>Week 49</strong>" in overview and "30 November – 6 December 2026" in overview
        )
        assert "Updated" in overview and ">3 December 2026, 00:30 CET</time>" in overview
        assert (
            '<a href="/planner?period=week&amp;date=2026-11-30">Full update in calendar</a>'
            in overview
        )
        assert "<strong>Rustig</strong> on Thursday." in overview
        assert "&lt;script&gt;unsafe()&lt;/script&gt;" in overview
        assert "<script>unsafe()" not in overview and "<img" not in overview
        assert "Previous week's progress." not in overview

        week = request(server, "/planner?period=week&date=2026-11-30")[2]
        assert week.index("<h2>Coachupdate</h2>") < week.index('class="planner-calendar"')
        assert "December's training focus." not in week
        assert 'href="/planner?date=2026-11-29&amp;period=week"' in week
        previous = request(server, "/planner?date=2026-11-29&period=week")[2]
        assert "Previous week's progress." in previous and "on Thursday" not in previous
        month = request(server, "/planner?period=month&date=2026-12-03")[2]
        assert "December's training focus." in month and "on Thursday" not in month
        following = request(server, "/planner?period=week&date=2026-12-07")[2]
        assert following.count('class="panel coaching-update"') == 1
        assert '<span class="pill">Maandupdate</span>' in following
        assert "December's training focus." in following
        assert "<strong>December 2026</strong>" in following
        later = request(server, "/planner?period=week&date=2027-01-04")[2]
        assert 'class="panel coaching-update"' not in later


def test_training_shows_upcoming_calendar_entries_on_the_local_network(tmp_path, monkeypatch):
    now = datetime(2026, 12, 1, 13, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    calls = []

    def fetch(url):
        calls.append(url)
        return (
            b"BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:20261202\n"
            b"SUMMARY:<em>Threshold</em>\nDESCRIPTION:Private notes\nEND:VEVENT\nEND:VCALENDAR"
        )

    monkeypatch.setattr("garmin_run_analyzer.calendar_feed.fetch_calendar", fetch)
    url = "https://connect.garmin.com/modern/calendar/export/synthetic-calendar-token"
    with configure(tmp_path, monkeypatch, calendar_url=url) as server:
        assert request(server, "/summary", peer="8.8.8.8")[0] == 403
        assert "Geplande Garmin-trainingen" not in request(server, "/summary?date=2026-11-20")[2]
        assert calls == []
        code, _, page = request(server, "/summary")
        assert code == 200 and "Geplande Garmin-trainingen" in page
        assert "woensdag 2 december 2026</td><td>&lt;em&gt;Threshold&lt;/em&gt;" in page
        assert url not in page and "Private notes" not in page
        assert request(server, "/summary")[0] == 200 and calls == [url]


def test_athlete_sections_and_extended_periods_remain_useful_without_data(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 14, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        landing = request(server, "/")[2]
        assert "<h1>Dashboard</h1>" in landing
        assert "te weinig recente metingen" in landing
        assert "In balans met je doel" not in landing
        assert request(server, "/?period=previous-month")[0] == 200
        assert request(server, "/?period=rolling28")[0] == 200
        for path in ("/activities", "/performance", "/health?view=sleep&days=365", "/status"):
            assert request(server, path, peer="8.8.8.8")[0] == 403
            assert request(server, path)[0] == 200
        performance = request(server, "/performance")[2]
        assert "Trend: onvoldoende gegevens voor een betrouwbare trend" in performance
        assert "Nog geen vergelijkbare aerobe lopen in deze periode." in performance
        assert request(server, "/performance?days=1096&surface=indoor")[0] == 200
        assert request(server, "/health?view=recovery&days=180")[0] == 200
        assert request(server, "/summary?period=custom&from=2026-10-25&date=2026-11-25")[0] == 200
        assert request(server, "/summary?period=custom&from=2023-10-25&date=2026-11-25")[0] == 400


def test_period_pages_share_choices_and_navigate_by_the_selected_range(tmp_path, monkeypatch):
    now = datetime(2026, 12, 4, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    choices = (
        "Dag",
        "Week",
        "Maand",
        "Jaar",
        "Laatste 7 dagen",
        "Laatste 30 dagen",
        "Laatste 90 dagen",
    )
    keys = ("day", "week", "month", "year", "rolling7", "rolling30", "rolling90")
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        server.workouts.clock = lambda: now
        for path in ("/", "/summary", "/health", "/performance", "/planner", "/compare"):
            for key, label in zip(keys, choices, strict=True):
                status, _, page = request(server, f"{path}?date=2026-11-30&period={key}")
                assert status == 200, (path, key)
                picker = page.split('class="panel period-picker"', 1)[1].split("</section>", 1)[0]
                tabs = picker.split('aria-label="Periode">', 1)[1].split("</nav>", 1)[0]
                assert tuple(re.findall(r">([^<>]+)</a>", tabs)) == choices
                assert f'aria-current="page">{label}</a>' in tabs
                assert ">Vorige</a>" in picker and ">Vandaag</a>" in picker
                assert ">Volgende</a>" in picker or "disabled>Volgende</button>" in picker

        sleep = request(server, "/health?date=2026-11-30&period=rolling30&view=sleep")[2]
        assert 'date=2026-10-31&amp;period=rolling30&amp;view=sleep">Vorige' in sleep
        assert 'date=2026-12-04&amp;period=rolling30&amp;view=sleep">Volgende' in sleep
        assert 'name="view" value="sleep"' in sleep
        assert "1 november – 30 november 2026" in sleep
        latest = request(server, "/health?period=rolling30&date=2026-12-04&lang=en")[2]
        assert 'aria-current="page">Last 30 days</a>' in latest
        assert "disabled>Next</button>" in latest
        future = request(server, "/planner?period=day&date=2026-12-04")[2]
        assert 'date=2026-12-05&amp;period=day">Volgende' in future
        historical = request(server, "/performance?period=month&date=2026-02-13&surface=indoor")[2]
        assert 'date=2026-03-01&amp;period=month&amp;surface=indoor">Volgende' in historical
        assert '<option value="indoor" selected>Indoor en virtueel</option>' in historical


def test_weekly_distance_range_uses_only_preceding_running_weeks(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 14, tzinfo=UTC)
    monday = datetime(2026, 11, 30, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            for activity_id, offset, metres in (
                (1, 0, 53000),
                (2, 1, 30000),
                (3, 8, 40000),
                (4, 15, 50000),
                (5, 22, 60000),
                (6, 56, 175000),
            ):
                store.discover(
                    Run(
                        activity_id,
                        "running",
                        monday - timedelta(days=offset),
                        {"distance_m": metres},
                    ),
                    now.timestamp(),
                )
            store.discover_activity(
                Activity(7, "walking", monday - timedelta(days=1), {"distance_m": 100000}),
                now.timestamp(),
            )
        for path in ("/", "/summary"):
            status, _, page = request(server, path)
            assert status == 200 and "37,5–52,5 km" in page
            assert "uit 4 eerdere loopweken" in page
            assert "Boven je gebruikelijke weekvolume" in page
        previous = request(server, "/?period=previous-week")[2]
        assert "45,0–55,0 km" in previous


def test_dashboard_run_details_and_download(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    with configure(tmp_path, monkeypatch) as server:
        assert request(server, "/", peer="8.8.8.8")[0] == 403
        assert request(server, "/", host="invalid/host")[0] == 400
        assert request(server, "/", host="marc-rocky:2000", peer="8.8.8.8")[0] == 403
        assert request(server, "/", host="192.168.1.20:2000")[0] == 200
        assert "Eerste import vereist" in request(server, "/status")[2]
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(run, START.timestamp())
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending()
        status, headers, overview = request(server, "/")
        assert status == 200 and "Cache-Control: no-store" in headers
        assert '<html lang="nl">' in overview and "Gegevens van Garmin." in overview
        assert f"/runs/{run.id}" in overview and "Laatste activiteit" in overview
        assert "Geschiedenis importeren en analysevoortgang" in request(server, "/activities")[2]
        assert "Werkt normaal" in request(server, "/status")[2]
        detail = request(server, f"/runs/{run.id}")[2]
        assert "Metingen" in detail and "Meetreeks" in detail and "Afstand" in detail
        assert "Tijdlijn hardlooptraining" in detail and 'data-track="1"' in detail
        assert 'href="#activity-timeline">Naar grafieken' in detail
        assert 'data-label="Cadans" data-unit="spm"' in detail
        assert "Loopdynamiek (3 grafieken)" in detail
        assert (
            "chart-tooltip" in detail
            and "&quot;timezone&quot;:&quot;Europe/Amsterdam&quot;" in detail
        )
        assert request(server, "/dashboard.js")[0] == 200
        assert request(server, "/dashboard.js", peer="8.8.8.8")[0] == 403
        status, headers, data = request(server, f"/runs/{run.id}.json")
        assert status == 200 and "attachment" in headers and json.loads(data) == sample
        assert request(server, "/runs/9999999999999999999")[0] == 404
        assert request(server, "/runs/999")[0] == 404
        assert request(server, "/dashboard.css")[0] == 200


def test_dashboard_remembers_language_and_preserves_filters(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 10, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        path = "/health?period=week&date=2026-12-03"
        status, headers, page = request(server, path + "&lang=en")
        assert status == 200
        assert "Content-Language: en" in headers
        assert "Set-Cookie: gra_language=en;" in headers
        assert '<html lang="en">' in page
        assert "<h1>Health and recovery</h1>" in page
        assert "Week of 30 November – 6 December 2026" in page
        assert "Choose period and date" in page
        assert '<select class="language-switch" aria-label="Language">' in page
        assert 'value="/health?period=week&amp;date=2026-12-03&amp;lang=nl"' in page
        assert 'lang="en" aria-label="English" selected>ENG</option>' in page

        english = (("Cookie", "gra_language=en"),)
        for route, heading in (
            ("/planner", "Calendar"),
            ("/activities", "Activities"),
            ("/summary", "Training"),
            ("/performance", "Performance"),
            ("/status", "Status and imports"),
        ):
            status, headers, page = request(server, route, request_headers=english)
            assert status == 200
            assert f"<h1>{heading}</h1>" in page
            assert '<html lang="en">' in page and "Set-Cookie:" not in headers

        summary = request(server, "/summary", request_headers=english)[2]
        assert "Week of 30 November – 6 December 2026 · Current period" in summary
        year_end = request(server, "/health?period=week&date=2025-12-31")[2]
        assert "Week van 29 december 2025 – 4 januari 2026" in year_end

        status, _, page = request(server, "/missing", request_headers=english)
        assert status == 404 and "<h1>Page not found</h1>" in page
        _, headers, page = request(server, path + "&lang=nl", request_headers=english)
        assert '<html lang="nl">' in page and "Set-Cookie: gra_language=nl;" in headers
        assert 'lang="nl" aria-label="Nederlands" selected>NLD</option>' in page
        _, headers, page = request(server, path + "&lang=invalid")
        assert '<html lang="nl">' in page and "Set-Cookie:" not in headers


def test_english_activity_localizes_measurements_and_preserves_saved_data(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(run, START.timestamp())
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending()
        RunReports(server.config, clock=lambda: START).save_activity_analysis(
            run.id, "### Gezondheid"
        )
        status, _, page = request(server, f"/runs/{run.id}?lang=en")
        assert status == 200
        assert "<h2>Measurements</h2>" in page
        assert 'data-label="Cadence" data-unit="spm"' in page
        assert "Running dynamics (3 charts)" in page
        assert "0.36 km" in page
        assert "<h3>Gezondheid</h3>" in page
        status, _, payload = request(server, f"/runs/{run.id}.json?lang=en")
        assert status == 200 and json.loads(payload) == sample


def test_dashboard_removes_prompt_editor(tmp_path, monkeypatch):
    with configure(tmp_path, monkeypatch) as server:
        assert "Coaching prompt" not in request(server, "/")[2]
        assert request(server, "/prompt")[0] == 404
        assert request(server, "/prompt", body={"csrf": server.csrf})[0] == 404


def test_timeline_only_plots_running_dynamics_with_repeat_measurements():
    payload = {
        "laps": [],
        "time_series": {
            "bin_s": 60,
            "bins": [
                {"offset_s": 0, "values": {"step_length_m": 1.04, "vertical_ratio_pct": 7.8}},
                {"offset_s": 60, "values": {"heart_rate_bpm": 138}},
                {"offset_s": 120, "values": {"vertical_ratio_pct": 8.6}},
            ],
        },
    }
    chart = timeline(payload, START.isoformat(), ZoneInfo("Europe/Amsterdam"))
    assert "Loopdynamiek (1 grafiek)" in chart
    assert 'data-label="Verticale ratio" data-unit="%" data-decimals="1"' in chart
    assert 'data-label="Paslengte"' not in chart
    data = json.loads(unescape(re.search(r'data-timeline="([^"]+)', chart)[1]))
    assert [point[9] for point in data["points"]] == [7.8, None, 8.6]
    assert timeline(payload, START.isoformat(), ZoneInfo("Europe/Amsterdam"), sport="cycling") == ""


def test_dashboard_queues_summary_details_without_hiding_run(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    sample["partial"] = True
    sample["warnings"].append("bootstrap_summary")
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(run, START.timestamp())
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending()
        _, headers, page = request(server, "/activities")
        assert "Referrer-Policy: same-origin" in headers
        assert "Alleen samenvatting" in page
        status_page = request(server, "/status")[2]
        assert "Ontbrekende trainingsanalyses worden automatisch aangevuld" in status_page
        assert "<td>1</td><td>0</td><td>1</td><td>0</td>" in status_page
        assert 'action="/enrich"' not in status_page  # Enrichment runs automatically.
        form = {"csrf": server.csrf}
        assert request(server, "/enrich", peer="8.8.8.8", body=form)[0] == 403
        assert request(server, "/enrich", body=form, origin="null")[0] == 403
        assert request(server, "/enrich", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/enrich", body={"csrf": "incorrect"})[0] == 403
        with process_lock(tmp_path / ".worker.lock"):
            code, headers, _ = request(server, "/enrich", body=form)
        assert code == 303 and "Location: /status?details=queued" in headers
        assert "Details in wachtrij" in request(server, "/status?details=queued")[2]
        assert "Details van oudere activiteiten aangevraagd" in request(server, "/status")[2]
        assert json.loads(request(server, f"/runs/{run.id}.json")[2]) == sample
        assert "Location: /status?details=queued" in request(server, "/enrich", body=form)[1]
        assert (tmp_path / ENRICHMENT_REQUEST).is_file()
        with open_store(tmp_path) as store:
            assert store.enrichable_count() == 1
        (tmp_path / ENRICHMENT_REQUEST).unlink()
        with open_store(tmp_path, write=True) as store:
            store.queue_enrichment(START.timestamp())
            with store.db:
                store.set_meta("listing_error", "garmin_http_429")
                retry = utcnow() + timedelta(hours=1)
                store.db.execute("UPDATE activities SET next_attempt=?", (retry.timestamp(),))
        assert (
            "Oudere hardloopactiviteiten die wachten op details: 1" in request(server, "/status")[2]
        )
        page = request(server, f"/runs/{run.id}")[2]
        assert "Oudere details staan in de wachtrij" in page and "Volgende poging na" in page
        assert "garmin_http_429" in page


def test_dashboard_exposes_safe_error_code_for_failed_request(tmp_path, monkeypatch, caplog):
    def fail(*_):
        raise PermissionError(EACCES, "private error text", "/private/path")

    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True):
            pass
        monkeypatch.setattr("garmin_run_analyzer.dashboard.atomic_write", fail)
        status, _, page = request(server, "/enrich", body={"csrf": server.csrf})
        assert status == 503 and "EACCES" in page and "EACCES" in caplog.text
        assert all(
            secret not in page + caplog.text for secret in ("private error text", "/private/path")
        )


def test_dashboard_history_and_filters_with_tunnel_status(tmp_path, monkeypatch):
    (tmp_path / STATUS_FILE).write_text(
        json.dumps({"state": "ready", "checked_at": utcnow().isoformat()})
    )
    sample = json.loads(Path("docs/examples/run.json").read_text())
    run = Run(sample["activity_id"], sample["activity_type"], START, {})
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                store.discover(run, START.timestamp())
                store.finish(run.id, START.timestamp(), sample)
            store.export_pending()
        _, _, page = request(server, "/?quality=full&size=60")
        assert "MCP-tunnel" not in page
        status = request(server, "/status")[2]
        assert "MCP-tunnel" in status and "Gereed" in status and "Geschiedenis importeren" in status
        assert 'name="size"' in page and 'value="60" selected' in page
        assert f"/runs/{run.id}" in page
        assert "Geen activiteiten op deze pagina" in request(server, "/?quality=summary")[2]
        assert request(server, "/?quality=invalid")[0] == 404
        form = {"csrf": server.csrf, "days": "365"}
        marker = history_request_path(tmp_path, 365)
        assert request(server, "/history", body=form, peer="8.8.8.8")[0] == 403
        assert request(server, "/history", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/history", body={**form, "days": "366"})[0] == 400
        assert not marker.exists()
        code, headers, _ = request(server, "/history", body=form)
        assert code == 303 and "Location: /status?history=queued" in headers
        assert (
            marker.is_file()
            and "Een import van 365 dagen staat in de wachtrij" in request(server, "/status")[2]
        )
        assert request(server, f"/runs/{run.id}/coach", body={"csrf": server.csrf})[0] == 404
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta(
                "history_request_result",
                json.dumps({"at": START.isoformat(), "days": 365, "added": 1, "error": None}),
            )
        marker.unlink()
        assert "1 activiteit toegevoegd uit 365 dagen" in request(server, "/status")[2]
        (tmp_path / STATUS_FILE).write_text(
            json.dumps(
                {"state": "ready", "checked_at": (utcnow() - timedelta(minutes=2)).isoformat()}
            )
        )
        assert "Status verlopen" in request(server, "/status")[2]


def test_dashboard_labels_run_types_and_shows_other_activities(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    start = utcnow() - timedelta(hours=1)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(start.timestamp()))
                for activity_id, kind in enumerate(
                    ("running", "treadmill_running", "virtual_run"), 1
                ):
                    run = Run(activity_id, kind, start, {})
                    store.discover(run, start.timestamp())
                    store.finish(
                        activity_id,
                        start.timestamp(),
                        {**sample, "activity_id": activity_id, "activity_type": kind},
                    )
                rowing = Activity(
                    4, "indoor_rowing", start, {"distance_m": 2000, "stroke_rate_spm": 27}
                )
                store.discover_activity(rowing, start.timestamp())
                store.discover_activity(Activity(5, "walking", start, {}), start.timestamp())
            store.export_pending()
        _, _, page = request(server, "/activities")
        assert '/runs/1">Hardlopen</a>' in page
        assert '/runs/2">Hardlopen op de loopband</a>' in page
        assert '/runs/3">Virtueel hardlopen</a>' in page
        assert "<h1>Virtueel hardlopen</h1>" in request(server, "/runs/3")[2]
        assert "Recente activiteiten" in page
        assert '/activities/4">Binnen roeien</a>' in page
        assert '/activities/5">Wandelen</a>' in page
        detail = request(server, "/activities/4")[2]
        assert "27 spm" in detail and "Activiteitsdetails ophalen" in detail
        assert request(server, "/activities/4", peer="8.8.8.8")[0] == 403
        code, headers, _ = request(server, "/activities/4/retry", body={"csrf": server.csrf})
        assert code == 303 and "Location: /activities/4" in headers
        assert run_retry_path(tmp_path, 4).is_file()
        assert "Nieuwe poging aangevraagd" in request(server, "/activities/4")[2]
        assert "Geen metingen beschikbaar" in request(server, "/activities/5")[2]
        assert "/runs/4" not in page
        assert "/activities/4" not in request(server, "/?quality=full")[2]
        with open_store(tmp_path, write=True) as store, store.db:
            fit = decode(synthetic_fit(start, sport="rowing"), running=False)
            report = build_activity(rowing, {"heart_rate_bpm": 150}, fit, 60, [])
            store.finish_activity(4, report, (None, None))
        run_retry_path(tmp_path, 4).unlink()
        detail = request(server, "/activities/4")[2]
        assert (
            "Volledig rapport" in detail and "Tijdlijn activiteit" in detail and "27 spm" in detail
        )
        assert "/activities/4" in request(server, "/?quality=full")[2]


def test_health_dashboard_queues_private_sync_and_reads_shared_health_cache(tmp_path, monkeypatch):
    now = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)

    class SyntheticGarmin:
        def __init__(self):
            self.calls = []

        @contextmanager
        def connect(self, _config, _wait):
            yield self

        def health(self, dataset, _start, end):
            self.calls.append(dataset)
            values = {
                "daily_summary": {"steps": 0, "body_battery_latest": 67},
                "hrv": {"hrv_nightly_average": 46},
                "sleep": {"sleep_duration": 27300},
                "weight": {"weight_kg": 73.4, "body_fat_pct": 18.5, "muscle_mass_kg": 32.6},
            }.get(dataset)
            return (
                {end.isoformat(): {"values": values, "timestamps": {}, "series": {}}}
                if values
                else {}
            )

    source = SyntheticGarmin()
    with configure(tmp_path, monkeypatch) as server:
        assert request(server, "/health", peer="8.8.8.8")[0] == 403
        assert "eerste Garmin-import" in request(server, "/health")[2]
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            store.save_health(
                [
                    (
                        "Europe/Amsterdam",
                        "2026-11-18",
                        "weight",
                        now.timestamp() - 60,
                        json.dumps({"values": {"weight_kg": 74.2}, "timestamps": {}, "series": {}}),
                    ),
                    ("Europe/Amsterdam", "2026-12-01", "weight", now.timestamp() - 60, None),
                ]
            )
        code, _, empty = request(server, "/health")
        assert code == 200 and 'value="2026-12-01"' in empty
        assert "geen Garmin-metingen opgeslagen" in empty
        assert "Laatst opgeslagen weging" in empty and "74,2 kg" in empty and "2026-11-18" in empty
        weight_detail = request(server, "/health?date=2026-11-18&days=7&metric=weight_kg")[2]
        assert (
            "Gewicht door de tijd" in weight_detail and "Alle gezondheidsmetingen" in weight_detail
        )
        assert "Dagelijkse metingen" not in weight_detail
        assert "Deze weging valt vóór de gekozen periode." in empty
        assert (
            "Tot en met de gekozen datum is geen weging opgeslagen"
            in request(server, "/health?date=2026-11-17")[2]
        )
        assert request(server, "/health?date=2026-12-02")[0] == 400
        form = {"csrf": server.csrf, "date": "2026-12-01", "days": "14"}
        assert request(server, "/health/sync", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/health/sync", body={**form, "csrf": "bad"})[0] == 403
        assert request(server, "/health/sync", body={**form, "days": "91"})[0] == 400
        host = CLOUDFLARE_HOST
        assert (
            request(server, "/health/sync", body=form, host=host, origin="https://outside.invalid")[
                0
            ]
            == 403
        )
        assert (
            request(server, "/health/sync", body=form, host=host, origin=f"https://{host}:8443")[0]
            == 403
        )
        assert (
            request(
                server,
                "/health/sync",
                body={**form, "csrf": "bad"},
                host=host,
                origin=f"https://{host}",
                request_headers=CLOUDFLARE_HEADERS,
            )[0]
            == 403
        )
        code, headers, _ = request(
            server,
            "/health/sync",
            body=form,
            host=f"{host}:443",
            origin=f"https://{host}",
            request_headers=CLOUDFLARE_HEADERS,
        )
        assert code == 303 and "Location: /health?date=2026-12-01&days=14" in headers
        marker = health_request_path(tmp_path, (now + timedelta(hours=1)).date(), 14)
        assert marker.is_file() and (marker, marker.stat().st_mtime_ns) in dashboard_requests(
            tmp_path
        )
        queued = request(server, "/health")[2]
        assert (
            "Gezondheidssynchronisatie staat in de wachtrij" in queued
            and "Status gezondheidssynchronisatie" in queued
        )
        queued = request(server, "/health?date=2026-12-01&days=14")[2]
        assert "<td>Vetpercentage</td><td>14</td><td>0</td><td>0</td><td>14</td>" in queued
        assert source.calls == []
        with open_store(tmp_path, write=True) as store, process_lock(tmp_path / ".worker.lock"):
            worker = Worker(
                server.config,
                store,
                source,
                lambda _: None,
                lambda: now,
                health_source=source.connect,
            )
            worker.process_dashboard_requests()
        assert not marker.exists() and len(source.calls) == len(DATASETS)
        coverage = request(server, "/health?date=2026-12-01&days=14")[2]
        assert "Gezondheidssynchronisatie afgerond met waarschuwingen" in coverage
        assert (
            "<td>Spiermassa</td><td>14</td><td>1</td><td>12</td><td>0</td><td>0</td><td>1</td>"
            in coverage
        )
        _, headers, page = request(server, "/health")
        assert "Cache-Control: no-store" in headers and "Laatste controle" in page
        assert "46 ms" in page and "0 stappen" in page and "7 u 35 min" in page
        assert "73,4 kg" in page and "Gewicht" in page
        assert "18,5 %" in page and "32,6 kg" in page
        assert "Lichaamssamenstelling" in page
        for key, label in (("body_fat_pct", "Vetpercentage"), ("muscle_mass_kg", "Spiermassa")):
            assert f"metric={key}" in page
            metric_page = request(server, f"/health?metric={key}")[2]
            assert f"{label} door de tijd" in metric_page and "data-health-chart" in metric_page
        assert "data-health-chart" in page and "Dagelijkse metingen" in page
        assert len(source.calls) == len(
            DATASETS
        )  # Rendering reads SQLite and makes no Garmin calls.


def test_health_calendar_navigates_saved_dates_and_indexes_all_months(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 11, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            store.save_health(
                [
                    (
                        zone,
                        day,
                        "daily_summary",
                        now.timestamp(),
                        json.dumps({"values": values, "timestamps": {}, "series": {}})
                        if values is not None
                        else None,
                    )
                    for zone, day, values in (
                        ("Europe/Amsterdam", "2024-06-03", {"steps": 0, "respiration_max": 18}),
                        ("Europe/Amsterdam", "2024-07-03", None),
                        ("Europe/Amsterdam", "2026-11-29", {"steps": 1000}),
                        ("Europe/Amsterdam", "2026-11-30", {"steps": 2000, "stress_average": 10}),
                        ("Europe/Amsterdam", "2026-12-01", {"steps": 3000, "stress_average": 20}),
                        ("UTC", "2024-01-03", {"steps": 500}),
                    )
                ]
            )
        week = request(server, "/health")[2]
        assert (
            'aria-current="page">Week' in week and "Week van 30 november – 6 december 2026" in week
        )
        assert "5.000 stappen" in week and "Totaal · 2 meetdagen" in week
        assert "Gemiddelde · 2 meetdagen" in week
        assert 'period=week">Vorige' in week and 'period=week">Vandaag' in week
        assert 'select name="days"' not in week

        month = request(server, "/health?period=month&date=2026-11-03")[2]
        picker = month.split(
            '<section class="panel period-picker" aria-labelledby="period-picker-title">', 1
        )[1].split("</section>", 1)[0]
        assert "Periode en datum kiezen</h2>" in picker and 'type="date"' in picker
        assert "<details" not in picker
        assert 'aria-current="page">Maand' in month and "November 2026" in month
        assert "3.000 stappen" in month and 'date=2026-12-01&amp;period=month">Volgende' in month
        day = request(server, "/health?period=day&date=2024-06-03")[2]
        assert 'aria-current="page">Dag' in day and "0 stappen" in day
        assert "Meer opgeslagen metingen" in day and "metric=respiration_max" in day

        detail = request(server, "/health?period=month&date=2026-11-03&metric=steps")[2]
        data = json.loads(unescape(re.search(r'data-health-chart="([^"]+)', detail)[1]))
        assert data["start"] == "2026-11-01" and data["end"] == "2026-11-30"
        assert data["points"][-2:] == [1000, 2000]
        assert data["links"][-1] == "/health?date=2026-11-30&period=day&metric=steps"

        archive = request(server, "/health?period=archive")[2]
        assert '<h1 class="heading">Gezondheidsarchief</h1>' in archive and "Juni 2024" in archive
        assert "Juli 2024" not in archive and "Januari 2024" not in archive
        assert "date=2024-06-01&amp;period=month" in archive
        filtered = request(server, "/health?period=archive&metric=stress_average")[2]
        assert "Juni 2024" not in filtered and "November 2026" in filtered
        assert "period=month&amp;metric=stress_average" in filtered
        year = request(server, "/health?period=year")[2]
        assert 'aria-current="page">Jaar' in year and "6.000 stappen" in year
        assert request(server, "/health?period=month&date=2026-12-03")[0] == 400
        assert not list(tmp_path.glob(".health-request-*"))


def test_body_composition_charts_share_dates_and_keep_missing_measurements(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 11, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            store.save_health(
                [
                    (
                        server.config.timezone,
                        day,
                        dataset,
                        now.timestamp(),
                        json.dumps({"values": values, "timestamps": {}, "series": {}}),
                    )
                    for day, dataset, values in (
                        ("2024-06-03", "weight", {"body_fat_pct": 19.8}),
                        ("2025-01-03", "daily_summary", {"steps": 500}),
                        ("2026-11-18", "weight", {"weight_kg": 73.4}),
                        ("2026-11-20", "weight", {"body_fat_pct": 18.5, "muscle_mass_kg": 32.6}),
                    )
                ]
            )
        overview = request(server, "/health?date=2026-11-20&period=month")[2]
        assert (
            '<a href="/health?date=2026-11-20&amp;period=month&amp;metric=body_composition">'
            "Lichaamssamenstelling</a>" in overview
        )
        page = request(server, "/health?date=2026-11-20&period=month&metric=body_composition")[2]
        assert "<h1>Lichaamssamenstelling</h1>" in page and "data-linked-health-charts" in page
        charts = [
            json.loads(unescape(data)) for data in re.findall(r'data-health-chart="([^"]+)', page)
        ]
        assert [chart["label"] for chart in charts] == ["Gewicht", "Vetpercentage", "Spiermassa"]
        assert all(
            chart["start"] == "2026-11-01" and chart["end"] == "2026-11-30" for chart in charts
        )
        assert all(chart["links"] == charts[0]["links"] for chart in charts)
        assert (
            charts[0]["links"][19] == "/health?date=2026-11-20&period=day&metric=body_composition"
        )
        assert [chart["points"][17] for chart in charts] == [73.4, None, None]
        assert [chart["points"][19] for chart in charts] == [None, 18.5, 32.6]
        assert "Dagelijkse metingen" in page
        assert "18,5 %" in page and "32,6 kg" in page
        archive = request(server, "/health?period=archive&metric=body_composition")[2]
        assert "Juni 2024" in archive and "Januari 2025" not in archive
        assert "date=2024-06-01&amp;period=month&amp;metric=body_composition" in archive


def test_health_metric_week_and_similar_run_links_use_local_activity_types(tmp_path, monkeypatch):
    now = datetime(2026, 11, 30, 18, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    sample = json.loads(Path("docs/examples/run.json").read_text())
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(now.timestamp()))
                for activity_id, kind, when, load in (
                    (100, "road_running", now - timedelta(hours=2), 80),
                    (101, "road_running", now - timedelta(days=2), 55),
                    (102, "treadmill_running", now - timedelta(days=2), 35),
                ):
                    run = Run(activity_id, kind, when, {})
                    payload = {
                        **sample,
                        "activity_id": activity_id,
                        "activity_type": kind,
                        "start_time": when.isoformat(),
                    }
                    payload["metrics"] = {
                        **sample["metrics"],
                        "activity_training_load": {"value": load, "source": "garmin_rest"},
                    }
                    store.discover(run, now.timestamp())
                    store.finish(activity_id, now.timestamp(), payload)
                store.discover_activity(
                    Activity(
                        103, "rowing", now - timedelta(hours=1), {"activity_training_load": 37}
                    ),
                    now.timestamp(),
                )
                health = {
                    "values": {"body_battery_latest": 72},
                    "series": {
                        "body_battery": {
                            "points": [[(now - timedelta(hours=4)).isoformat(), 72]],
                            "unit": "score_0_100",
                        }
                    },
                    "timestamps": {},
                }
                store.save_health(
                    [
                        (
                            "Europe/Amsterdam",
                            "2026-11-30",
                            "body_battery",
                            now.timestamp(),
                            json.dumps(health),
                        )
                    ]
                )
            store.export_pending()
        assert "/weeks/2026-11-30" in request(server, "/summary")[2]
        assert "Weekoverzicht" not in request(server, "/")[2]
        week = request(server, "/weeks/2026-11-30")[2]
        assert (
            "Alle sporten en trainingstotalen" in week
            and "/activities/103" in week
            and "/runs/100" in week
        )
        assert (
            "80,0 punten · 1 van 1 met score" in week and "37,0 punten · 1 van 1 met score" in week
        )
        run = request(server, "/runs/100")[2]
        assert (
            "Vergelijkbare hardlooptrainingen" in run
            and "/runs/101" in run
            and "/runs/102" not in run
        )
        assert "80 punten" in run
        health = request(server, "/health?metric=body_battery_latest")[2]
        assert "Laatste Body Battery door de tijd" in health and "&quot;markers&quot;" in health
        assert "/activities/103" in health and "72 / 100" in health
        intraday = json.loads(unescape(re.findall(r'data-health-chart="([^"]+)"', health)[-1]))
        index = intraday["points"].index(72)
        assert intraday["timestamps"][index] == (now - timedelta(hours=4)).isoformat()
        assert intraday["timezone"] == "Europe/Amsterdam"
        form = {"csrf": server.csrf}
        assert (
            request(server, "/runs/100/analysis", body=form, origin="http://outside.invalid")[0]
            == 403
        )
        assert request(server, "/runs/100/analysis", body=form)[0] == 303
        marker = training_request_path(tmp_path, 100)
        assert marker.is_file() and (marker, marker.stat().st_mtime_ns) in dashboard_requests(
            tmp_path
        )
        page = request(server, "/runs/100")[2]
        assert "Analyse wordt verwerkt" in page and "Trainingsanalyse ophalen" not in page


def test_sparse_health_chart_keeps_missing_dates_and_links(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.save_health(
                [
                    (
                        "Europe/Amsterdam",
                        day,
                        "vo2_max",
                        now.timestamp(),
                        json.dumps(
                            {"values": {"vo2_max_generic": value}, "timestamps": {}, "series": {}}
                        ),
                    )
                    for day, value in (("2026-12-01", 49.6), ("2026-12-03", 49.7))
                ]
            )
        page = request(server, "/health?date=2026-12-03&days=7&metric=vo2_max_generic")[2]
        data = json.loads(unescape(re.search(r'data-health-chart="([^"]+)"', page)[1]))
        assert data["points"][-3:] == [49.6, None, 49.7]
        assert data["links"][-1] == "/health?date=2026-12-03&days=7&metric=vo2_max_generic"
        assert data["unit"] == "mL/kg/min"
        assert "Stippellijnen verbinden meetpunten over dagen zonder meting." in page
        assert 'tabindex="0"' in page and 'aria-live="polite"' in page
        performance = request(server, "/performance?date=2026-12-02&period=rolling7")[2]
        data = json.loads(unescape(re.search(r'data-health-chart="([^"]+)"', performance)[1]))
        assert data["start"] == "2026-11-26" and data["end"] == "2026-12-02"
        assert data["points"][-2:] == [49.6, None]


def test_summary_respects_calendar_periods_and_queues_only_missing_zone_time(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            for activity_id, kind, when, metrics in (
                (
                    101,
                    "walking",
                    datetime(2026, 11, 28, 12, tzinfo=UTC),
                    {"distance_m": 2000, "timer_s": 900},
                ),
                (
                    102,
                    "indoor_rowing",
                    datetime(2026, 11, 30, 12, tzinfo=UTC),
                    {
                        "timer_s": 900,
                        "activity_training_load": 37,
                        "aerobic_training_effect": 3.5,
                        "anaerobic_training_effect": 0,
                    },
                ),
                (
                    103,
                    "cycling",
                    datetime(2026, 11, 30, 23, 30, tzinfo=UTC),
                    {"distance_m": 10000, "timer_s": 1500},
                ),
            ):
                store.discover_activity(Activity(activity_id, kind, when, metrics), now.timestamp())
            for activity_id, sport, floors, seconds in (
                (101, "DEFAULT", [90, 110, 125, 150, 170], [0, 60, 120, 0, 0, 0]),
                (102, "ROWING", [95, 115, 135, 155, 175], [0, 0, 60, 120, 0, 0]),
            ):
                store.save_training_analysis(
                    activity_id,
                    now.timestamp(),
                    {
                        "zones": {
                            "sport": sport,
                            "floors": floors,
                            "seconds": seconds,
                            "timer_s": 900,
                            "fetched": now.timestamp(),
                        },
                        "checked_at": now.isoformat(),
                        "workouts": [],
                        "matched_laps": [],
                        "errors": {},
                    },
                )
            for day, hrv, steps in (
                ("2026-11-28", 40, 1000),
                ("2026-11-30", 50, 0),
                ("2026-12-01", 70, 2000),
            ):
                store.save_health(
                    [
                        (
                            "Europe/Amsterdam",
                            day,
                            "daily_summary",
                            now.timestamp(),
                            json.dumps(
                                {
                                    "values": {"hrv_nightly_average": hrv, "steps": steps},
                                    "timestamps": {},
                                    "series": {},
                                }
                            ),
                        )
                    ]
                )
        month_url = "/summary?period=month&date=2026-11-30"
        week_url = "/weeks/2026-11-30"
        month = request(server, month_url)[2]
        assert "November 2026" in month and "2 van 2 activiteiten" in month
        assert "Zone 2</td><td>3:00" in month and "90 / 110 / 125 / 150 / 170" in month
        assert (
            "/activities/101" in month
            and "/activities/102" in month
            and "/activities/103" not in month
        )
        assert "45 ms" in month and "1.000 stappen" in month and "Alle gezondheidsmetingen" in month
        assert "Aeroob trainingseffect</td><td>3,5 / 5</td><td>3,5 / 5</td><td>1 van 2" in month
        assert "Anaeroob trainingseffect</td><td>0,0 / 5</td><td>0,0 / 5</td><td>1 van 2" in month
        assert "Anaeroob trainingseffect</dt><dd>0,0 / 5" in request(server, "/activities/102")[2]
        proxy = {"host": CLOUDFLARE_HOST, "request_headers": CLOUDFLARE_HEADERS}
        week_code, _, week = request(server, week_url, **proxy)
        assert week_code == 200
        assert (
            "Week van 30 november – 6 december 2026" in week
            and "1 van 2 activiteiten" in week
            and "Zone 2</td><td>1:00" in week
        )
        assert "/activities/103" in week and "/activities/101" not in week
        assert "Friel-zones voor hardlopen" not in week
        assert "60 ms" in week and "Dagelijkse trainingstotalen" in week
        assert "Aeroob trainingseffect" in week and "Hoogste" in week
        day = request(server, "/summary?period=day&date=2026-12-01")[2]
        assert "/activities/103" in day and "/activities/102" not in day and "70 ms" in day
        assert "Aeroob trainingseffect</td><td>—</td><td>—</td><td>0 van 1" in day
        assert request(server, month_url, peer="8.8.8.8")[0] == 403
        assert request(server, "/summary?period=year")[0] == 200
        zone_form = re.search(
            r'<form method="post" action="/summary/zones">(.*?)</form>', week, re.DOTALL
        )
        assert zone_form is not None
        form = dict(
            re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', zone_form[1])
        )
        assert form == {
            "csrf": server.csrf,
            "period": "week",
            "date": "2026-11-30",
            "from": "2026-11-30",
        }
        assert (
            request(server, "/summary/zones", body=form, origin="http://outside.invalid")[0] == 403
        )
        assert (
            request(
                server, "/summary/zones", body=form, origin=f"https://{CLOUDFLARE_HOST}", **proxy
            )[0]
            == 303
        )
        queued = zone_request_path(tmp_path, 103)
        assert queued.is_file() and (queued, queued.stat().st_mtime_ns) in dashboard_requests(
            tmp_path
        )
        assert not zone_request_path(tmp_path, 102).exists()
        month_form = {"csrf": server.csrf, "period": "month", "date": "2026-11-30"}
        assert request(server, "/summary/health", body=month_form)[0] == 303
        health = health_request_path(tmp_path, datetime(2026, 11, 30).date(), 30)
        assert health.read_text() == "missing" and (
            health,
            health.stat().st_mtime_ns,
        ) in dashboard_requests(tmp_path)


def test_period_comparison_uses_local_boundaries_and_reports_coverage(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 11, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            for activity_id, started, distance_m, seconds in (
                (1, "2026-11-30T23:30:00+00:00", 6000, 1800),
                (2, "2026-11-30T09:00:00+00:00", 5000, 1500),
                (3, "2026-11-26T09:00:00+00:00", 3000, None),
                (4, "2026-12-02T14:00:00+00:00", 9000, 3600),
            ):
                metrics = {"distance_m": distance_m}
                if seconds is not None:
                    metrics["timer_s"] = seconds
                store.discover(
                    Run(activity_id, "running", datetime.fromisoformat(started), metrics),
                    now.timestamp(),
                )
            store.discover_activity(
                Activity(5, "rowing", datetime(2026, 12, 1, 11, tzinfo=UTC), {"timer_s": 900}),
                now.timestamp(),
            )
            store.save_health(
                [
                    (
                        server.config.timezone,
                        day,
                        dataset,
                        now.timestamp(),
                        json.dumps({"values": values, "series": {}, "timestamps": {}}),
                    )
                    for day, dataset, values in (
                        ("2026-11-26", "sleep", {"sleep_duration": 25200}),
                        ("2026-11-30", "sleep", {"sleep_duration": 21600, "sleep_score": 70}),
                        ("2026-12-01", "sleep", {"sleep_duration": 28800, "sleep_score": 80}),
                        ("2026-11-30", "weight", {"weight_kg": 73}),
                        ("2026-12-01", "weight", {"weight_kg": 75}),
                        ("2026-11-30", "hrv", {"hrv_nightly_average": 50}),
                        ("2026-12-01", "hrv", {"hrv_nightly_average": 60}),
                        ("2026-11-30", "daily_summary", {"stress_average": 0}),
                    )
                ]
            )

        def row_prefix(page, label):
            return page.split(f'<th scope="row">{label}</th>', 1)[1]

        week = request(server, "/compare")[2]
        assert 'aria-current="page">Week' in week and 'role="region"' in week
        assert "Lopende periode" in week and "23 november 2026" in week
        assert week.count('<th scope="col">') == 7
        assert row_prefix(week, "Hardloopsessies").startswith("<td>2</td><td>1</td><td>0</td>")
        assert row_prefix(week, "Hardloopafstand").startswith("<td>11,00 km")
        assert row_prefix(week, "Hardlooptijd").startswith("<td>55:00")
        assert row_prefix(week, "Alle activiteiten").startswith("<td>3</td>")
        assert row_prefix(week, "Totale trainingstijd").startswith("<td>1:10:00")
        assert row_prefix(week, "Slaap totaal").startswith(
            '<td>14 u 00 min<span class="muted summary-note">2/3 meetdagen</span></td><td>7 u 00 min'
        )
        assert row_prefix(week, "Gem. gewicht").startswith("<td>74 kg")
        assert row_prefix(week, "Gem. nachtelijke HRV").startswith("<td>55 ms")
        assert row_prefix(week, "Gem. stress").startswith("<td>0 / 100")
        assert row_prefix(week, "Gem. rusthartslag").startswith(
            '<td>—<span class="muted summary-note">0/3 meetdagen'
        )
        assert "/health?date=2026-11-30&amp;period=week" in week
        assert "period=week&amp;date=2026-11-23" in week
        month = request(server, "/compare?period=month&date=2026-12-02")[2]
        assert 'aria-current="page">Maand' in month and "November 2026" in month
        assert row_prefix(month, "Hardloopsessies").startswith("<td>1</td><td>2</td>")
        assert row_prefix(month, "Hardloopafstand").startswith(
            '<td>6,00 km<span class="muted summary-note">1/1 met meting</span></td><td>8,00 km'
        )
        assert row_prefix(month, "Hardlooptijd").startswith(
            '<td>30:00<span class="muted summary-note">1/1 met meting</span></td>'
            '<td>25:00<span class="muted summary-note">1/2 met meting'
        )
        assert row_prefix(month, "Slaap totaal").startswith(
            '<td>8 u 00 min<span class="muted summary-note">1/2 meetdagen</span></td><td>13 u 00 min'
        )
        past = request(server, "/compare?period=month&date=2026-11-12")[2]
        assert (
            "Lopende periode" not in past and 'date=2026-12-01&amp;period=month">Volgende' in past
        )
        assert 'href="/compare?period=week&amp;date=2026-12-02"' in request(server, "/summary")[2]
        assert 'href="/compare?period=week&amp;date=2026-12-02"' in request(server, "/health")[2]
        assert request(server, "/compare", peer="8.8.8.8")[0] == 403
        assert request(server, "/compare?period=day")[0] == 200
        assert request(server, "/compare?date=2026-12-03")[0] == 400
        assert not list(tmp_path.glob(".health-request-*"))


def test_archive_request_and_recent_health_update_are_separate_from_view(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 11, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
        form = {"csrf": server.csrf}
        status = request(server, "/status")[2]
        assert 'action="/archive"' in status and "3 jaar importeren" in status
        assert request(server, "/archive", body=form, peer="8.8.8.8")[0] == 403
        assert request(server, "/archive", body=form, origin="http://outside.invalid")[0] == 403
        code, headers, _ = request(server, "/archive", body=form)
        assert code == 303 and "Location: /status#archive" in headers
        marker = tmp_path / ARCHIVE_REQUEST
        request_id = marker.stat().st_mtime_ns
        assert "De geschiedenisimport staat in de wachtrij." in request(server, "/status")[2]
        assert request(server, "/archive", body=form)[0] == 303
        assert marker.stat().st_mtime_ns == request_id

        marker.unlink()
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta(
                "archive_result",
                json.dumps(
                    {
                        "start": "2023-12-02",
                        "end": "2026-12-02",
                        "activities_until": "2023-12-02",
                        "activities_added": 65,
                        "state": "complete",
                        "warnings": [],
                        "health": {"sleep": {"saved": 900, "empty": 197, "unchecked": 0}},
                    }
                ),
            )
        status = request(server, "/status")[2]
        assert "1.097 van 1.097 kalenderdagen gecontroleerd" in status
        assert "65 samenvattingen toegevoegd" in status and "De import is voltooid." in status
        assert 'action="/archive"' not in status
        assert request(server, "/archive", body=form)[0] == 303 and not marker.exists()

        health = request(server, "/health?date=2024-01-03&days=90")[2]
        form_html = health.split('action="/health/update"', 1)[1].split("</form>", 1)[0]
        assert "Nu bijwerken" in form_html
        assert not list(tmp_path.glob(".health-request-*"))
        code, headers, _ = request(server, "/health/update", body=form)
        assert code == 303 and "/health?date=2026-12-02&days=7" in headers
        assert health_request_path(tmp_path, now.date(), 7).is_file()
        detail = request(server, "/health?date=2024-01-03&days=90&metric=resting_heart_rate")[2]
        assert "Dagdetails ophalen" in detail
        code, headers, _ = request(
            server,
            "/health/sync",
            body={**form, "date": "2024-01-03", "days": "1", "metric": "resting_heart_rate"},
        )
        assert (
            code == 303
            and "/health?date=2024-01-03&period=day&metric=resting_heart_rate" in headers
        )


def test_training_load_shows_personal_run_rating_and_comparable_periods(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 11, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            for activity_id, (day, score) in enumerate(
                [
                    ("2026-09-28T07:00:00+00:00", 30),
                    ("2026-10-01T07:00:00+00:00", 50),
                    ("2026-11-02T07:00:00+00:00", 70),
                    ("2026-11-09T07:00:00+00:00", 60),
                    ("2026-11-10T07:00:00+00:00", 65),
                    ("2026-11-11T19:00:00+00:00", 100),
                    ("2026-11-16T07:00:00+00:00", 55),
                    ("2026-11-17T07:00:00+00:00", 85),
                    ("2026-12-02T07:00:00+00:00", 225.3),
                ],
                start=1,
            ):
                store.discover(
                    Run(
                        activity_id,
                        "running",
                        datetime.fromisoformat(day),
                        {"activity_training_load": score},
                    ),
                    now.timestamp(),
                )
            # A walk without a load score makes this earlier week ineligible for a baseline.
            store.discover_activity(
                Activity(20, "walking", datetime(2026, 11, 23, 8, tzinfo=UTC), {}),
                now.timestamp(),
            )
            store.discover_activity(
                Activity(21, "walking", datetime(2026, 11, 3, 8, tzinfo=UTC), {}),
                now.timestamp(),
            )
        week = request(server, "/summary")[2]
        assert "225,3 punten · 1 van 1 met score" in week
        assert "Vergelijking trainingsbelasting" in week and "dag 3 om 12:00" in week
        assert "125,0 punten, gebaseerd op 3 eerdere periodes" in week
        assert '<span class="load-level load-very-high">Zeer hoog</span>' in week
        assert '<span class="load-level load-low">Laag</span>' in week and "Meer periodes" in week
        assert "advice-monitor" in week and "3 van de 3 herstelsignalen" in week
        assert "93,8–156,2 punten" in week
        assert "/summary?period=week&amp;date=2026-09-28" in week
        assert "/summary?period=week&amp;date=2026-11-16" in week
        month = request(server, "/summary?period=month&date=2026-12-02")[2]
        assert (
            "60,0 punten, gebaseerd op 2 eerdere periodes" in month
            and "November 2026" in month
            and "Oktober 2026" in month
        )
        detail = request(server, "/runs/9")[2]
        assert "Zeer hoog" in detail and "8 eerdere activiteiten in 90 dagen" in detail
        assert 'href="/summary?period=week&amp;date=2026-12-02#hersteladvies"' in detail
        day = request(server, "/summary?period=day&date=2026-11-23")[2]
        assert "Er zijn geen belastingsscores voor deze periode." in day
        assert "0 van 1 met score" in day and "Scores ontbreken" in day
        assert "Belasting en herstel" not in day

        with open_store(tmp_path, write=True) as store, store.db:
            store.save_health(
                [
                    (
                        "Europe/Amsterdam",
                        (now.date() - timedelta(days=days_ago)).isoformat(),
                        dataset,
                        now.timestamp(),
                        json.dumps({"values": {metric: value}}),
                    )
                    for days_ago, dataset, metric, value in [
                        (0, "hrv", "hrv_status", "LOW"),
                        (0, "sleep", "sleep_duration", 6 * 3600),
                        *[(offset, "sleep", "sleep_duration", 7 * 3600) for offset in range(1, 8)],
                    ]
                ]
            )
        week = request(server, "/summary")[2]
        assert "advice-prioritize" in week and "Geef herstel voorrang" in week
        assert "6 u 00 min tegenover 7 u 00 min gebruikelijk (7 metingen) · Wijkt af" in week
        assert "1 van de 3 herstelsignalen" in week


def test_friel_summary_uses_running_time_and_activity_load_uses_all_sports(tmp_path, monkeypatch):
    now = datetime(2026, 12, 2, 11, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)

    def save_zones(store, activity_id, seconds, *, friel=None):
        store.save_training_analysis(
            activity_id,
            now.timestamp(),
            {
                "zones": {
                    "sport": "DEFAULT",
                    "floors": [90, 110, 125, 150, 170],
                    "seconds": seconds,
                    "timer_s": 1000,
                    "fetched": now.timestamp(),
                },
                "checked_at": now.isoformat(),
                "workouts": [],
                "matched_laps": [],
                "errors": {},
                "friel": friel,
            },
        )

    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store, store.db:
            store.set_meta("initialized", str(now.timestamp()))
            for activity_id in range(1, 9):
                store.discover_activity(
                    Activity(
                        activity_id,
                        "cycling",
                        datetime(2026, 11, 10 + activity_id, 9, tzinfo=UTC),
                        {"activity_training_load": 100},
                    ),
                    now.timestamp(),
                )
            for activity_id, kind, month, day, points in (
                (9, "walking", 11, 30, 10),
                (10, "indoor_rowing", 12, 1, 130),
                (11, "running", 12, 2, 140),
                (12, "running", 12, 2, 100),
            ):
                started = datetime(2026, month, day, 9, tzinfo=UTC)
                metrics = {"activity_training_load": points, "timer_s": 1000}
                if kind == "running":
                    store.discover(Run(activity_id, kind, started, metrics), now.timestamp())
                else:
                    store.discover_activity(
                        Activity(activity_id, kind, started, metrics), now.timestamp()
                    )
                save_zones(
                    store,
                    activity_id,
                    [100, 350, 400, 80, 40, 30],
                    friel={
                        "lthr_bpm": 160,
                        "max_bpm": 181,
                        "resting_bpm": 52,
                        "source": "garmin_profile",
                        "floors": [136, 144, 152, 160, 165, 170],
                        "seconds": [100, 700, 200, 0, 0, 0, 0],
                        "timer_s": 1000,
                    }
                    if activity_id == 11
                    else None,
                )
        week = request(server, "/summary")[2]
        assert (
            "Z2 Duur" in week
            and "<summary>Garmin-zones en historische verwerking</summary>" in week
        )
        assert "1 van 2 hardloopsessies · 50,0% dekking · Onvoldoende" in week
        assert "70,0%</strong><small>11:40" in week
        assert "10,0%</strong><small>1:40" in week
        assert "20,0%</strong><small>3:20" in week
        assert "136–143 bpm" in week and "160 bpm" in week and "Garmin-hardloopprofiel" in week
        assert "Zone 5c" in request(server, "/runs/11")[2]
        assert '10 punten <span class="load-level load-low">Laag</span>' in week
        assert '130 punten <span class="load-level load-high">Hoog</span>' in week
        assert '140 punten <span class="load-level load-unrated">Te weinig historie</span>' in week
        detail = request(server, "/activities/10")[2]
        assert 'class="load-level load-high">Hoog' in detail
        assert "9 eerdere activiteiten in 90 dagen" in detail
        assert "Te weinig historie" in request(server, "/activities/1")[2]

        month = request(server, "/summary?period=month&date=2026-12-02")[2]
        assert "70,0%</strong><small>11:40" in month and "Zonetijd ophalen" in month
        day = request(server, "/summary?period=day&date=2026-12-02")[2]
        assert "Z2 Duur" in day and "Onvoldoende gegevens voor advies" not in day
        assert not list(tmp_path.glob(".zone-request-*"))
        custom = request(server, "/summary?period=custom&date=2026-12-02&from=2026-12-01")[2]
        zone_form = re.search(
            r'<form method="post" action="/summary/zones">(.*?)</form>', custom, re.DOTALL
        )
        assert zone_form is not None
        form = dict(
            re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', zone_form[1])
        )
        code, headers, _ = request(server, "/summary/zones", body=form)
        assert (
            code == 303
            and "Location: /summary?period=custom&date=2026-12-02&from=2026-12-01#zone-time"
            in headers
        )
        assert list(tmp_path.glob(".zone-request-*")) == [zone_request_path(tmp_path, 12)]


def test_dashboard_sync_retry_and_week_boundaries(tmp_path, monkeypatch):
    now = datetime(2026, 10, 26, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    (tmp_path / LAST_REPORT_FILE).write_text(now.isoformat())
    sample = json.loads(Path("docs/examples/run.json").read_text())
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(now.timestamp()))
                for id_, start_hour, km in ((20, 22, 4), (21, 23, 6)):
                    start = datetime(2026, 10, 25, start_hour, 30, tzinfo=UTC)
                    run = Run(id_, "running", start, {})
                    store.discover(run, now.timestamp())
                    sample["metrics"]["distance_m"]["value"] = km * 1000
                    store.finish(run.id, now.timestamp(), sample)
                pending = Run(22, "running", now - timedelta(hours=2), {})
                store.discover(pending, now.timestamp())
                store.db.execute(
                    "UPDATE activities SET import_stage='fit', import_error='fit_timeout', next_attempt=? WHERE id=22",
                    ((utcnow() + timedelta(hours=1)).timestamp(),),
                )
            store.export_pending()
        home = request(server, "/")[2]
        assert "Laatste activiteit" in home and "/runs/22" in home and "Import in wachtrij" in home
        status = request(server, "/status")[2]
        assert "Laatste succesvolle MCP-rapport" in status and "26 oktober 2026" in status
        training = request(server, "/summary")[2]
        assert "26 oktober 2026 · Deze week</a></td><td>1</td><td>6,00 km" in training
        assert "19 oktober 2026</a></td><td>1</td><td>4,00 km" in training
        form = {"csrf": server.csrf}
        assert request(server, "/sync", body=form, origin="http://outside.invalid")[0] == 403
        assert request(server, "/sync", body=form)[0] == 303
        assert (
            tmp_path / SYNC_REQUEST
        ).exists() and "Garmin-synchronisatie staat in de wachtrij" in request(server, "/")[2]
        detail = request(server, "/runs/22")[2]
        assert all(
            x in detail
            for x in (
                "Fout bij FIT: fit_timeout",
                "Volgende poging na",
                "Loopimport opnieuw proberen",
            )
        )
        assert request(server, "/runs/22.json")[0] == 404
        assert request(server, "/runs/22/retry", body={"csrf": "invalid"})[0] == 403
        assert request(server, "/runs/22/retry", body=form)[0] == 303
        assert (
            run_retry_path(tmp_path, 22).exists()
            and "Nieuwe poging aangevraagd" in request(server, "/runs/22")[2]
        )


def test_activity_metrics_omit_unavailable_values_and_use_sport_units():
    from garmin_run_analyzer.web_components import activity_metrics

    run = {"distance_m": 10000, "timer_s": 3000, "heart_rate_bpm": 150}
    assert activity_metrics("running", run) == ["10,00 km", "50:00", "5:00 /km", "150 bpm"]
    ride = {"distance_m": 36000, "timer_s": 3600, "speed_mps": 10}
    assert activity_metrics("cycling", ride) == ["36,00 km", "1:00:00", "36,0 km/u"]
    assert activity_metrics("rowing", {"distance_m": 2000, "timer_s": 480}) == [
        "8:00",
        "2,00 km",
        "2:00 /500 m",
    ]
    assert activity_metrics("other", {"distance_m": 0, "timer_s": None, "heart_rate_bpm": 0}) == []
    assert activity_metrics("running", {}) == []


def test_sport_detail_charts_and_calendar_use_recorded_units(tmp_path, monkeypatch):
    with configure(tmp_path, monkeypatch, workouts=True) as server:
        started = START
        with open_store(tmp_path, write=True) as store, store.db:
            for ident, kind, sport, rate in (
                (400, "virtual_ride", "cycling", 86),
                (401, "indoor_rowing", "rowing", 29),
                (402, "hiking", "hiking", 80),
            ):
                activity = Activity(ident, kind, started, {"power_w": 210})
                record = {"cadence": rate, "fractional_cadence": 0, "enhanced_altitude": 48}
                fit = decode(
                    synthetic_fit(sport=sport, record_fields=record), running=False, sport=sport
                )
                store.discover_activity(activity, started.timestamp())
                store.finish_activity(
                    ident, build_activity(activity, {}, fit, 60, []), (None, None)
                )
        cycle = request(server, "/activities/400")[2]
        assert 'href="#activity-timeline">Naar grafieken' in cycle
        assert 'data-label="Snelheid" data-unit="km/u"' in cycle
        assert 'data-label="Cadans" data-unit="rpm"' in cycle and "86 rpm" in cycle
        assert "Loopdynamiek" not in cycle and 'data-label="Hoogte"' not in cycle
        row = request(server, "/activities/401")[2]
        assert 'data-label="Tempo" data-unit="/500 m"' in row
        assert 'data-label="Slagfrequentie" data-unit="spm"' in row and "29 spm" in row
        hike = request(server, "/activities/402")[2]
        assert 'data-label="Tempo" data-unit="/km"' in hike
        assert 'data-label="Hoogte" data-unit="m"' in hike
        assert 'data-label="Cadans"' not in hike
        calendar = request(server, "/planner?date=2026-10-25")[2]
        assert "Virtueel fietsen" in calendar and "210 W" in calendar and "km/u" in calendar
        assert "Binnen roeien" in calendar and "/500 m" in calendar


def test_activity_pages_show_automatic_analysis_status_and_status_progress(tmp_path, monkeypatch):
    sample = json.loads(Path("docs/examples/run.json").read_text())
    retry_at = utcnow() + timedelta(hours=2)
    base = {"zones": None, "workouts": [], "matched_laps": [], "checked_at": START.isoformat()}
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(START.timestamp()))
                for ident in (100, 101):
                    store.discover(Run(ident, "running", START, {}), START.timestamp())
                    store.finish(ident, START.timestamp(), sample | {"activity_id": ident})
                store.discover_activity(Activity(102, "walking", START, {}), START.timestamp())
                store.save_training_analysis(
                    100,
                    START.timestamp(),
                    base
                    | {
                        "status": "retry",
                        "attempts": 1,
                        "retry_at": retry_at.timestamp(),
                        "errors": {"workout": "garmin_http_503"},
                    },
                )
                store.save_training_analysis(
                    101,
                    START.timestamp(),
                    base | {"status": "complete", "errors": {"recording": "garmin_http_404"}},
                )
            store.export_pending()
        failed = request(server, "/runs/100")[2].split('id="training-analysis"', 1)[1]
        assert "Garmin-gegevens konden tijdelijk niet worden opgehaald" in failed
        assert "Automatische nieuwe poging na" in failed
        assert 'action="/runs/100/analysis"' in failed and "Nu opnieuw proberen" in failed
        unavailable = request(server, "/runs/101")[2].split('id="training-analysis"', 1)[1]
        assert "Niet alle gegevens zijn beschikbaar bij Garmin" in unavailable
        assert "/analysis" not in unavailable.split("</section>", 1)[0]
        pending = request(server, "/activities/102")[2].split('id="training-analysis"', 1)[1]
        assert "Analyse wacht op automatische verwerking" in pending
        assert "Trainingsanalyse ophalen" not in pending
        status = request(server, "/status")[2].split('id="garmin-imports"', 1)[1]
        assert "<td>3</td><td>1</td><td>2</td><td>1</td>" in status
        assert "Tijdelijk mislukte analyses worden opnieuw geprobeerd na" in status


def test_sport_filter_uses_history_and_shows_only_relevant_figures(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr("garmin_run_analyzer.dashboard.utcnow", lambda: now)
    sample = json.loads(Path("docs/examples/run.json").read_text())
    with configure(tmp_path, monkeypatch) as server:
        with open_store(tmp_path, write=True) as store:
            with store.db:
                store.set_meta("initialized", str(now.timestamp()))
                store.discover(Run(100, "running", now - timedelta(days=1), {}), now.timestamp())
                store.finish(100, now.timestamp(), sample | {"activity_id": 100})
                for ident, kind, days, metrics in (
                    (201, "road_biking", 2, {"distance_m": 40000, "timer_s": 4800}),
                    (202, "indoor_cycling", 1, {"distance_m": 20000, "timer_s": 3600}),
                    (203, "road_biking", 40, {"distance_m": 30000, "timer_s": 3600}),
                    (301, "strength_training", 2, {"timer_s": 2700}),
                ):
                    store.discover_activity(
                        Activity(ident, kind, now - timedelta(days=days), metrics),
                        now.timestamp(),
                    )
            store.export_pending()

        listing = request(server, "/activities")[2]
        options = re.findall(r'<option value="([a-z_]*)"[^>]*>([^<]+)</option>', listing)
        assert options[:4] == [
            ("", "Alle sporten"),
            ("cycling", "Fietsen"),
            ("running", "Hardlopen"),
            ("strength_training", "Krachttraining"),
        ]
        cycling = request(server, "/activities?sport=cycling&size=15")[2]
        assert all(f"/activities/{ident}" in cycling for ident in (201, 202, 203))
        assert "/runs/100" not in cycling and "/activities/301" not in cycling
        assert '<th scope="col">Tempo</th>' not in cycling  # Pace only applies to runs.
        assert "size=15&amp;quality=all&amp;sport=cycling" in cycling
        strength = request(server, "/activities?sport=strength_training")[2]
        assert "/activities/301" in strength and '<th scope="col">Afstand</th>' not in strength
        assert request(server, "/activities?sport=unknown")[0] == 404

        everything = request(server, "/summary?period=month&date=2026-12-03")[2]
        assert "Hardloopvolume" in everything and "Alle sporten en trainingstotalen" in everything
        assert "/summary?period=month&amp;date=2026-12-03&amp;sport=cycling" in everything
        month = request(server, "/summary?period=month&date=2026-12-03&sport=cycling")[2]
        assert "Volume fietsen" in month and "Hardloopvolume" not in month
        assert "<dt>Afstand</dt><dd>60,00 km</dd>" in month
        assert "/activities/201" in month and "/activities/202" in month
        assert "/runs/100" not in month and "/activities/301" not in month
        assert "Trainingstypen" not in month and "Alle sporten en trainingstotalen" not in month
        assert 'href="/summary?date=2026-11-30&amp;period=month&amp;sport=cycling">Vorige' in month
        assert "Afstand per week" in month and "Rustige hardlooptijd" not in month
        assert '<option value="cycling" selected>Fietsen</option>' in month
        lifting = request(server, "/summary?period=month&date=2026-12-03&sport=strength_training")[
            2
        ]
        assert "Volume krachttraining" in lifting and "<dt>Afstand</dt>" not in lifting
        assert "<dt>Tijd</dt><dd>45:00</dd>" in lifting
        runs = request(server, "/summary?period=month&date=2026-12-03&sport=running")[2]
        assert "Hardloopvolume" in runs and "/activities/201" not in runs
        assert request(server, "/summary?period=month&date=2026-12-03&sport=golf")[0] == 404
        week = request(server, "/weeks/2026-11-30?sport=cycling")[2]
        assert "Volume fietsen" in week and "/activities/202" in week
