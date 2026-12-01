from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest

from garmin_run_analyzer import calendar_feed
from garmin_run_analyzer.calendar_feed import CalendarFeed, fetch_calendar, parse_calendar
from garmin_run_analyzer.config import AppError, Config

URL = "https://connect.garmin.com/modern/calendar/export/synthetic-calendar-token"
ZONE = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 12, 1, 23, 30, tzinfo=UTC)
CALENDAR = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
    b"BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261202\r\nSUMMARY:Tempo\r\n"
    b" \\, steady\r\nUID:private-id\r\nATTACH:https://example.invalid\r\n"
    b"BEGIN:VALARM\r\nSUMMARY:Alarm title\r\nEND:VALARM\r\nEND:VEVENT\r\n"
    b"BEGIN:VEVENT\r\nDTSTART:20261202T231500Z\r\nSUMMARY:Next day\r\nEND:VEVENT\r\n"
    b"BEGIN:VEVENT\r\nDTSTART;TZID=America/New_York:20261202T210000\r\n"
    b"SUMMARY;LANGUAGE=en:Mobility and strength\r\nEND:VEVENT\r\n"
    b"BEGIN:VEVENT\r\nDTSTART:20261202\r\nSTATUS:CANCELLED\r\nSUMMARY:Cancelled\r\nEND:VEVENT\r\n"
    b"BEGIN:VEVENT\r\nDTSTART:20261209\r\nSUMMARY:After requested week\r\nEND:VEVENT\r\n"
    b"END:VCALENDAR\r\n"
)


def test_calendar_parses_local_dates_folded_text_and_only_event_titles():
    assert parse_calendar(CALENDAR, ZONE) == (
        (date(2026, 12, 2), "Tempo, steady"),
        (date(2026, 12, 3), "Mobility and strength"),
        (date(2026, 12, 3), "Next day"),
        (date(2026, 12, 9), "After requested week"),
    )
    with pytest.raises(AppError, match="invalid_calendar_response"):
        parse_calendar(b"<html>Login required</html>", ZONE)


def test_calendar_caches_a_window_and_labels_refresh_failures(monkeypatch):
    tick, now = 0, NOW
    requested = []

    def fetch(url):
        requested.append(url)
        if len(requested) > 1:
            raise AppError("calendar_http_503")
        return CALENDAR

    monkeypatch.setattr(calendar_feed, "fetch_calendar", fetch)
    monkeypatch.setattr(calendar_feed, "monotonic", lambda: tick)
    empty = CalendarFeed(Config(), lambda: now).upcoming()
    assert empty["status"] == "not_configured" and empty["entries"] == [] and requested == []
    feed = CalendarFeed(Config(calendar_url=URL), lambda: now)
    upcoming = feed.upcoming()
    assert upcoming["status"] == "available"
    assert upcoming["start_date"] == "2026-12-02" and upcoming["end_date"] == "2026-12-08"
    assert upcoming["fetched_at"] == NOW.isoformat() and len(upcoming["entries"]) == 3
    assert feed.upcoming(1)["entries"] == [{"date": "2026-12-02", "title": "Tempo, steady"}]
    assert requested == [URL]

    tick = calendar_feed.REFRESH_SECONDS
    now += timedelta(seconds=tick)
    stale = feed.upcoming()
    assert stale["status"] == "stale" and stale["warnings"] == ["calendar_http_503"]
    assert stale["fetched_at"] == upcoming["fetched_at"]
    assert stale["entries"] == upcoming["entries"]
    assert feed.upcoming() == stale and len(requested) == 2
    now += calendar_feed.MAX_CACHE_AGE
    tick += calendar_feed.RETRY_SECONDS
    expired = feed.upcoming()
    assert expired["status"] == "unavailable" and expired["entries"] == []


def test_calendar_url_remains_private_and_is_limited_to_garmin(monkeypatch):
    monkeypatch.setenv("GARMIN_CALENDAR_URL", URL)
    config = Config.load()
    assert config.calendar_url == URL and URL not in repr(config)

    def unexpected_connection(*_args, **_kwargs):
        pytest.fail("Invalid calendar URL reached the network")

    monkeypatch.setattr(calendar_feed, "HTTPSConnection", unexpected_connection)
    for bad_url in (URL.replace("https:", "http:"), URL + "?q=1", URL.replace(".com", ".com.evil")):
        with pytest.raises(AppError, match="invalid_calendar_url"):
            fetch_calendar(bad_url)


@pytest.mark.parametrize(
    ("status", "data", "error"),
    [
        (200, CALENDAR, None),
        (302, b"", "calendar_http_302"),
        (200, b"x" * 262145, "calendar_response_too_large"),
    ],
)
def test_calendar_http_stays_on_the_export_path_and_bounds_the_body(
    monkeypatch, status, data, error
):
    buffer = BytesIO(data)
    buffer.status = status
    calls = []

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "connect.garmin.com" and timeout == 4

        def request(self, method, path, *, headers):
            calls.append((method, path, headers))

        def getresponse(self):
            return buffer

        def close(self):
            pass

    monkeypatch.setattr(calendar_feed, "HTTPSConnection", Connection)
    if error:
        with pytest.raises(AppError, match=error):
            fetch_calendar(URL)
    else:
        assert fetch_calendar(URL) == data
    assert calls == [
        ("GET", "/modern/calendar/export/synthetic-calendar-token", {"Accept": "text/calendar"})
    ]
