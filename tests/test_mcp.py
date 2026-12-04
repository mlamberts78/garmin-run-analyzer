from __future__ import annotations

import json
import socket
import sqlite3
from asyncio import new_event_loop
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event

import anyio
import httpx
from conftest import START, synthetic_fit
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from garmin_run_analyzer.config import AppError, Config
from garmin_run_analyzer.garmin import Activity, Run
from garmin_run_analyzer.health import calendar_days
from garmin_run_analyzer.mcp_server import TOKEN_HEADER, RunReports, create_mcp_app
from garmin_run_analyzer.store import MIGRATIONS, Store, open_store
from garmin_run_analyzer.tunnel_status import last_mcp_report, probe_tunnel
from garmin_run_analyzer.util import process_lock
from garmin_run_analyzer.worker import Worker

NOW = START + timedelta(hours=1)
TOKEN = "synthetic-access-token-for-the-mcp-tests"
SOCKET_CONNECT = socket.socket.connect


class FakeGarmin:
    def __init__(self):
        self.runs = [Run(123, "running", START, {"distance_m": 450})]
        self.listings = []
        self.downloads = []
        self.error = None
        self.fit_error = None

    def list_activities(self, start, end):
        self.listings.append((start, end))
        if self.error:
            raise self.error
        return [run for run in self.runs if start <= run.start <= end]

    def details(self, activity_id):
        return {"cadence_spm": 173}

    def download(self, activity_id):
        self.downloads.append(activity_id)
        if self.fit_error:
            raise self.fit_error
        return synthetic_fit(next(run.start for run in self.runs if run.id == activity_id))

    def health(self, dataset, start, end):
        return (
            {
                day.isoformat(): {
                    "values": {"hrv_nightly_average": 48},
                    "timestamps": {},
                    "series": {},
                }
                for day in calendar_days(start, end)
            }
            if dataset == "hrv"
            else {}
        )

    @contextmanager
    def connect(self, config, wait):
        yield self


def bootstrap(config, source):
    with open_store(config.data, write=True) as store:
        Worker(config, store, source, lambda _: None, lambda: NOW).bootstrap(42)
    source.listings.clear()


def test_mcp_reads_new_run_before_poll_and_reuses_saved_report(tmp_path):
    config = Config(data=tmp_path)
    source = FakeGarmin()
    bootstrap(config, source)
    source.runs.append(Run(456, "road_running", START + timedelta(minutes=20), {}))
    reports = RunReports(config, source.connect, lambda: NOW)

    latest = reports.get_latest_run()
    assert source.listings == [(NOW - timedelta(days=7), NOW)]
    assert latest["source"] == "live" and latest["garmin_checked_at"] == NOW.isoformat()
    assert latest["report"]["activity_id"] == 456 and latest["report"]["partial"] is False
    assert reports.get_run(456) == {"source": "live_snapshot", "report": latest["report"]}
    assert [run["activity_id"] for run in reports.list_recent_runs(5)["runs"]] == [123]
    with open_store(tmp_path, write=True) as store, store.db:
        assert store.meta("watermark") == str(NOW.timestamp())
        assert store.run_payload(456) is None
        assert store.db.execute("SELECT count(*) FROM activities").fetchone()[0] == 1
        store.discover(source.runs[-1], NOW.timestamp())
        store.finish(456, NOW.timestamp(), latest["report"])
        store.save_training_analysis(
            456,
            NOW.timestamp(),
            {
                "heart_rate_time": {"145": 97},
                "activity_lthr": 160,
                "threshold_speed_mps": 4.1,
                "threshold_power_w": 320,
                "race": True,
            },
        )
    with open_store(tmp_path, write=True) as store:
        store.export_pending()
    assert (
        RunReports(config, source.connect, lambda: NOW).get_latest_run()["report"]
        == latest["report"]
    )
    saved = RunReports(config, source.connect, lambda: NOW).get_run(456)["report"]
    assert saved == latest["report"]
    assert "heart_rate_time" not in saved and "threshold_power_w" not in saved
    source.runs[-1] = Run(456, "virtual_run", source.runs[-1].start, {})
    refreshed_reports = RunReports(config, source.connect, lambda: NOW)
    corrected = refreshed_reports.get_latest_run()["report"]
    assert corrected["activity_type"] == "virtual_run"
    assert refreshed_reports.get_run(456)["report"] == corrected
    with open_store(tmp_path) as store:
        assert json.loads(store.run_payload(456))["activity_type"] == "road_running"
    assert source.downloads == [456]


def test_live_partial_report_and_cached_fallback_keep_activity_identity(tmp_path):
    config = Config(data=tmp_path)
    source = FakeGarmin()
    bootstrap(config, source)
    source.runs.append(Run(456, "running", START + timedelta(minutes=20), {}))
    source.fit_error = AppError("garmin_http_404", status=404)
    result = RunReports(config, source.connect, lambda: NOW).get_latest_run()
    assert result["source"] == "live" and result["report"]["activity_id"] == 456
    assert result["report"]["partial"] and "fit_unavailable" in result["report"]["warnings"]
    assert "garmin_http_404" in result["warnings"]

    source.error = AppError("garmin_connection_error")
    result = RunReports(config, source.connect, lambda: NOW).get_latest_run()
    assert result["source"] == "cached" and result["report"]["activity_id"] == 123
    assert result["garmin_checked_at"] is None and result["warnings"] == ["garmin_connection_error"]
    with process_lock(tmp_path / ".worker.lock"):
        result = RunReports(config, source.connect, lambda: NOW).get_latest_run()
    assert result["source"] == "cached" and result["warnings"] == ["worker_lock_busy"]


def test_mcp_and_worker_share_garmin_backoff(tmp_path):
    config = Config(data=tmp_path)
    source = FakeGarmin()
    bootstrap(config, source)
    source.error = AppError("garmin_http_429", status=429, retry_after=125)
    result = RunReports(config, source.connect, lambda: NOW).get_latest_run()
    assert result["retry_after_seconds"] == 125
    assert result["warnings"] == ["garmin_http_429"]
    result = RunReports(config, source.connect, lambda: NOW).get_latest_run()
    assert result["warnings"] == ["garmin_backoff"] and len(source.listings) == 1
    source.error = None
    with open_store(tmp_path, write=True) as store:
        worker = Worker(config, store, source, lambda _: None, lambda: NOW)
        assert not worker.poll(NOW)
        assert not worker.imports(NOW.timestamp())
        assert len(source.listings) == 1 and source.downloads == []
        assert worker.poll(NOW + timedelta(seconds=126))
        assert store.garmin_retry_at() == 0


def test_concurrent_latest_calls_share_the_live_result(tmp_path, monkeypatch):
    source = FakeGarmin()
    reports = RunReports(Config(data=tmp_path), source.connect, lambda: NOW)
    entered, proceed = Event(), Event()
    list_activities = source.list_activities

    def delayed_listing(start, end):
        entered.set()
        assert proceed.wait(5)
        return list_activities(start, end)

    monkeypatch.setattr(source, "list_activities", delayed_listing)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reports.get_latest_run)
        assert entered.wait(5)
        second = pool.submit(reports.get_latest_run)
        proceed.set()
        assert first.result(timeout=10) == second.result(timeout=10)
    assert len(source.listings) == 1 and source.downloads == [123]


def test_activity_analysis_migrates_existing_database_and_persists_across_restarts(tmp_path):
    with sqlite3.connect(tmp_path / "analyzer.sqlite3") as db:
        for version, migration in enumerate(MIGRATIONS[:12], 1):
            db.executescript(migration)
            db.execute(f"PRAGMA user_version={version}")
        old_store = Store(db, tmp_path / "exports")
        old_store.discover(Run(123, "running", START, {"distance_m": 5000}), NOW.timestamp())
        old_store.set_meta("initialized", str(NOW.timestamp()))
    db.close()
    config = Config(data=tmp_path)
    reports = RunReports(config, clock=lambda: NOW)
    first = reports.save_activity_analysis(123, "## Steady run")
    assert first == {
        "status": "saved",
        "activity_id": 123,
        "source": "ChatGPT",
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
    }

    later = NOW + timedelta(hours=1)
    restarted = RunReports(config, clock=lambda: later)
    assert restarted.get_activity_analysis(123) == first | {
        "status": "available",
        "markdown": "## Steady run",
    }
    updated = restarted.save_activity_analysis(123, "**Updated** analysis.")
    assert updated["created_at"] == NOW.isoformat()
    assert updated["updated_at"] == later.isoformat()
    with open_store(tmp_path) as store:
        assert store.db.execute("SELECT COUNT(*) FROM activity_analyses").fetchone()[0] == 1
        assert store.meta("initialized") == str(NOW.timestamp())
        assert store.run_state(123)["kind"] == "running"
    assert restarted.get_activity_analysis(123)["markdown"] == "**Updated** analysis."


def test_coaching_updates_migrate_and_replace_only_the_matching_period(tmp_path):
    with sqlite3.connect(tmp_path / "analyzer.sqlite3") as db:
        for version, migration in enumerate(MIGRATIONS[:13], 1):
            db.executescript(migration)
            db.execute(f"PRAGMA user_version={version}")
        db.row_factory = sqlite3.Row
        Store(db, tmp_path / "exports").save_activity_analysis(
            123, "Saved activity", NOW.timestamp()
        )
    db.close()
    config = Config(data=tmp_path)
    reports = RunReports(config, clock=lambda: NOW)
    week = reports.save_coaching_update("week", "2026-11-05", "Initial weekly update")
    assert week["period_start"] == "2026-11-02"
    month = reports.save_coaching_update("month", "2026-11-05", "Monthly update")
    assert month["period_start"] == "2026-11-01"
    reports.save_coaching_update("week", "2026-11-01", "Previous weekly update")

    restarted = RunReports(config, clock=lambda: NOW + timedelta(hours=1))
    revised = restarted.save_coaching_update("week", "2026-11-08", "Revised weekly update")
    assert revised == week | {"updated_at": (NOW + timedelta(hours=1)).isoformat()}
    updates = restarted.get_coaching_updates(limit=10)["updates"]
    assert len(updates) == 3
    assert updates[0]["markdown"] == "Revised weekly update"
    assert [row["markdown"] for row in updates[1:]] == ["Monthly update", "Previous weekly update"]
    assert restarted.get_coaching_updates(period="week", day="2026-11-01")["updates"] == [
        updates[2]
    ]
    assert restarted.get_coaching_updates(period="month", day="2026-11-30")["updates"] == [
        updates[1]
    ]
    with open_store(tmp_path) as store:
        assert store.activity_analysis(123)["markdown"] == "Saved activity"
        assert store.db.execute("SELECT COUNT(*) FROM workout_requests").fetchone()[0] == 0


def test_saved_chatgpt_analysis_expires_with_its_activity(tmp_path):
    config = Config(data=tmp_path)
    source = FakeGarmin()
    source.runs.append(Activity(234, "walking", START, {}))
    bootstrap(config, source)
    reports = RunReports(config, clock=lambda: NOW)
    for ident in (123, 234):
        assert reports.save_activity_analysis(ident, "Synthetic analysis")["status"] == "saved"
    with open_store(tmp_path, write=True) as store:
        store.prune(NOW.timestamp() + 1)
        assert store.activity_analysis_ids({123, 234}) == set()


def test_streamable_http_requires_token_and_exposes_activity_analysis_tools(tmp_path, monkeypatch):
    calendar_url = "https://connect.garmin.com/modern/calendar/export/synthetic-calendar-token"
    config = Config(data=tmp_path, calendar_url=calendar_url)
    upcoming = (NOW + timedelta(days=1)).strftime("%Y%m%d")
    feed = (
        f"BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART;VALUE=DATE:{upcoming}\n"
        "SUMMARY:Threshold\nDESCRIPTION:Private calendar notes\nEND:VEVENT\nEND:VCALENDAR"
    ).encode()
    monkeypatch.setattr("garmin_run_analyzer.calendar_feed.fetch_calendar", lambda _: feed)
    source = FakeGarmin()
    source.runs.extend(
        [
            Activity(
                987,
                "indoor_rowing",
                START + timedelta(minutes=5),
                {"timer_s": 900, "aerobic_training_effect": 2.7, "anaerobic_training_effect": 0.0},
            ),
            Activity(988, "walking", START + timedelta(minutes=15), {"distance_m": 1000}),
        ]
    )
    bootstrap(config, source)
    app = create_mcp_app(RunReports(config, source.connect, lambda: NOW), TOKEN)

    async def exercise():
        def tunnel_reply(request):
            assert str(request.url) == "http://mcp-tunnel:8080/readyz"
            return httpx.Response(503, text="synthetic private diagnostics")

        async with httpx.AsyncClient(transport=httpx.MockTransport(tunnel_reply)) as health:
            assert await probe_tunnel(health) == "not_ready"
        transport = httpx.ASGITransport(app=app)
        url = "http://mcp:8765/mcp"
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport) as client,
        ):
            assert (await client.post(url)).status_code == 401
            assert (await client.post(url, headers={TOKEN_HEADER: "wrong"})).status_code == 401
            client.headers[TOKEN_HEADER] = TOKEN
            assert (
                await client.post(url, json={}, headers={"Origin": "http://outside.invalid"})
            ).status_code == 403
            assert (await client.post("http://other:8765/mcp", json={})).status_code == 421
            async with (
                streamable_http_client(url, http_client=client) as (read, write, _),
                ClientSession(read, write) as session,
            ):
                initialization = await session.initialize()
                assert "Label cached results" in initialization.instructions
                assert (
                    "verify the actual publication outcome before calling save_coaching_update"
                    in (initialization.instructions)
                )
                tools = (await session.list_tools()).tools
                assert {tool.name for tool in tools} == {
                    "get_latest_run",
                    "list_recent_runs",
                    "list_recent_activities",
                    "get_run",
                    "get_performance_history",
                    "save_activity_analysis",
                    "get_activity_analysis",
                    "save_coaching_update",
                    "get_coaching_updates",
                    "get_daily_health",
                    "get_health_history",
                    "get_recovery_status",
                    "get_training_context",
                    "list_planned_workouts",
                    "get_workout_management_status",
                }
                for tool in tools:
                    assert tool.annotations is not None
                    assert tool.annotations.readOnlyHint is (
                        tool.name not in {"save_activity_analysis", "save_coaching_update"}
                    )
                status = await session.call_tool("get_workout_management_status", {})
                assert status.structuredContent["enabled"] is False
                empty = await session.call_tool("get_coaching_updates", {})
                assert empty.structuredContent == {"updates": []}
                incomplete = await session.call_tool("get_coaching_updates", {"period": "week"})
                assert incomplete.structuredContent["warnings"] == ["invalid_coaching_period"]
                inputs = {"period": "week", "date": "2026-11-05", "markdown": "Easy volume first."}
                blank = await session.call_tool("save_coaching_update", inputs | {"markdown": " "})
                assert blank.structuredContent["warnings"] == ["invalid_coaching_update"]
                invalid = await session.call_tool(
                    "save_coaching_update", inputs | {"period": "day"}
                )
                assert invalid.isError
                saved = await session.call_tool("save_coaching_update", inputs)
                assert saved.structuredContent["status"] == "saved"
                assert saved.structuredContent["period_start"] == "2026-11-02"
                read_back = await session.call_tool("get_coaching_updates", {})
                assert read_back.structuredContent["updates"][0]["markdown"] == inputs["markdown"]
                missing = await session.call_tool(
                    "get_coaching_updates", {"period": "month", "date": "2026-11-05"}
                )
                assert missing.structuredContent == {"updates": []}
                assert (await session.call_tool("list_planned_workouts", {"days": 31})).isError
                plan = (
                    await session.call_tool("list_planned_workouts", {"days": 7})
                ).structuredContent
                assert plan["status"] == "available"
                assert plan["entries"] == [
                    {"date": (NOW + timedelta(days=1)).date().isoformat(), "title": "Threshold"}
                ]
                assert all(
                    value not in json.dumps(plan)
                    for value in (calendar_url, "Private calendar notes")
                )
                assert last_mcp_report(tmp_path) is None
                invalid = await session.call_tool("list_recent_runs", {"limit": 21})
                assert invalid.isError
                recent = await session.call_tool("list_recent_activities", {"limit": 3})
                assert [row["activity_id"] for row in recent.structuredContent["activities"]] == [
                    988,
                    987,
                    123,
                ]
                rowing = await session.call_tool(
                    "list_recent_activities", {"activity_type": "indoor_rowing"}
                )
                assert len(rowing.structuredContent["activities"]) == 1
                assert rowing.structuredContent["activities"][0]["activity_id"] == 987
                assert rowing.structuredContent["activities"][0]["timer_s"] == 900
                assert rowing.structuredContent["activities"][0]["aerobic_training_effect"] == 2.7
                assert rowing.structuredContent["activities"][0]["anaerobic_training_effect"] == 0.0
                assert recent.structuredContent["activities"][0]["aerobic_training_effect"] is None
                await session.call_tool("get_run", {"activity_id": 999})
                assert last_mcp_report(tmp_path) is None
                result = await session.call_tool("get_latest_run", {})
                assert not result.isError
                assert last_mcp_report(tmp_path) is not None
                assert result.structuredContent["report"]["activity_id"] == 123
                assert result.structuredContent["activity_analysis_available"] is False
                absent = await session.call_tool("get_activity_analysis", {"activity_id": 123})
                assert absent.structuredContent == {"status": "not_saved", "activity_id": 123}
                unknown = {"activity_id": 999}
                for tool, args in (
                    ("get_activity_analysis", unknown),
                    ("save_activity_analysis", unknown | {"markdown": "Unknown activity"}),
                ):
                    response = await session.call_tool(tool, args)
                    assert response.structuredContent == unknown | {"status": "activity_not_found"}
                blank = await session.call_tool(
                    "save_activity_analysis", {"activity_id": 123, "markdown": " \n "}
                )
                assert blank.structuredContent["warnings"] == ["invalid_activity_analysis"]
                for ident in (123, 988):
                    saved = await session.call_tool(
                        "save_activity_analysis",
                        {"activity_id": ident, "markdown": "## Synthetic analysis"},
                    )
                    assert saved.structuredContent["status"] == "saved"
                    fetched = await session.call_tool(
                        "get_activity_analysis", {"activity_id": ident}
                    )
                    assert fetched.structuredContent["markdown"] == "## Synthetic analysis"
                    assert fetched.structuredContent["source"] == "ChatGPT"
                result = await session.call_tool("get_run", {"activity_id": 123})
                assert result.structuredContent["source"] == "live_snapshot"
                assert result.structuredContent["activity_analysis_available"] is True
                assert "Synthetic analysis" not in json.dumps(result.structuredContent)
                assert "position_lat" not in json.dumps(result.structuredContent)
                invalid = await session.call_tool("get_daily_health", {"date": "today"})
                assert invalid.isError
                daily = await session.call_tool("get_daily_health", {})
                assert daily.structuredContent["day"]["values"]["hrv_nightly_average"] == 48
                history = await session.call_tool(
                    "get_health_history",
                    {
                        "start_date": "2026-10-19",
                        "end_date": "2026-10-25",
                    },
                )
                assert len(history.structuredContent["days"]) == 7
                recovery = await session.call_tool("get_recovery_status", {"baseline_days": 7})
                assert (
                    recovery.structuredContent["comparisons"]["hrv_nightly_average"][
                        "difference_from_baseline"
                    ]
                    == 0
                )
                context = await session.call_tool("get_training_context", {"activity_id": 988})
                assert context.structuredContent["activity"]["activity_type"] == "walking"
                assert context.structuredContent["activity"]["activity_analysis_available"] is True
                assert "Synthetic analysis" not in json.dumps(context.structuredContent)
                assert len(context.structuredContent["prior_days"]) == 7

    def loop_factory():
        # Windows asyncio opens a loopback socket pair during loop creation.
        with monkeypatch.context() as patch:
            patch.setattr(socket.socket, "connect", SOCKET_CONNECT)
            return new_event_loop()

    anyio.run(exercise, backend_options={"loop_factory": loop_factory})
