from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPException, HTTPSConnection
from threading import Lock
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import AppError, Config
from .util import utcnow

CALENDAR_HOST = "connect.garmin.com"
CALENDAR_URL = re.compile(
    r"https://connect\.garmin\.com(/modern/calendar/export/[A-Za-z0-9_-]{16,128})"
)
MAX_BYTES = 256 * 1024
MAX_EVENTS = 256
REFRESH_SECONDS = 300
RETRY_SECONDS = 120
MAX_CACHE_AGE = timedelta(days=1)


def fetch_calendar(url: str) -> bytes:
    match = CALENDAR_URL.fullmatch(url)
    if not match:
        raise AppError("invalid_calendar_url")
    connection = HTTPSConnection(CALENDAR_HOST, timeout=4)
    deadline = monotonic() + 4
    try:
        connection.request("GET", match[1], headers={"Accept": "text/calendar"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise AppError(f"calendar_http_{response.status}")
            data = bytearray()
            while True:
                if monotonic() >= deadline:
                    raise AppError("calendar_timeout")
                chunk = response.read1(min(8192, MAX_BYTES + 1 - len(data)))
                if not chunk:
                    return bytes(data)
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise AppError("calendar_response_too_large")
    except TimeoutError:
        raise AppError("calendar_timeout") from None
    except (OSError, HTTPException):
        raise AppError("calendar_connection_error") from None
    finally:
        connection.close()


def local_date(name: str, value: str, zone: ZoneInfo) -> date | None:
    try:
        if re.fullmatch(r"[0-9]{8}", value):
            return date.fromisoformat(value)
        if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z?", value):
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                tzid = re.search(r';TZID=("[^"]+"|[^;]+)', name, re.IGNORECASE)
                stamp = stamp.replace(tzinfo=ZoneInfo(tzid[1].strip('"')) if tzid else zone)
            return stamp.astimezone(zone).date()
    except (ValueError, ZoneInfoNotFoundError, OverflowError):
        pass
    return None


def parse_calendar(data: bytes, zone: ZoneInfo) -> tuple[tuple[date, str], ...]:
    try:
        # Unfold before decoding because a folded line can split a UTF-8 character.
        lines = re.sub(rb"\r?\n[ \t]", b"", data).decode("utf-8-sig").strip().splitlines()
    except UnicodeError:
        raise AppError("invalid_calendar_response") from None
    if not lines or lines[0].upper() != "BEGIN:VCALENDAR" or lines[-1].upper() != "END:VCALENDAR":
        raise AppError("invalid_calendar_response")

    events: list[tuple[date, str]] = []
    components: list[str] = []
    day: date | None = None
    title = ""
    cancelled = False
    count = 0
    for line in lines[1:-1]:
        property_name, _, value = line.partition(":")
        key = property_name.split(";", 1)[0].upper()
        if key == "BEGIN":
            components.append(value.upper())
            if components == ["VEVENT"]:
                count += 1
                if count > MAX_EVENTS:
                    raise AppError("calendar_response_too_large")
                day, title, cancelled = None, "", False
        elif key == "END":
            if not components or components[-1] != value.upper():
                raise AppError("invalid_calendar_response")
            if components == ["VEVENT"] and day and title and not cancelled:
                events.append((day, title))
            components.pop()
        elif components == ["VEVENT"]:
            if key == "DTSTART":
                day = local_date(property_name, value, zone)
            elif key == "SUMMARY":
                title = re.sub(
                    r"\\([nN,;\\])", lambda m: " " if m[1].lower() == "n" else m[1], value
                )
                title = "".join(char for char in title if char.isprintable()).strip()[:160]
            elif key == "STATUS":
                cancelled = value.upper() == "CANCELLED"
    if components:
        raise AppError("invalid_calendar_response")
    return tuple(sorted(events))


class CalendarFeed:
    def __init__(self, config: Config, clock: Callable[[], datetime] = utcnow):
        self.url = config.calendar_url
        self.zone = ZoneInfo(config.timezone)
        self.clock = clock
        self.lock = Lock()
        self.entries: tuple[tuple[date, str], ...] = ()
        self.fetched_at: datetime | None = None
        self.next_check = 0.0
        self.error: str | None = None

    def upcoming(self, days: int = 7) -> dict[str, Any]:
        with self.lock:
            if self.url and monotonic() >= self.next_check:
                try:
                    self.entries = parse_calendar(fetch_calendar(self.url), self.zone)
                except AppError as exc:
                    self.error = exc.code
                    self.next_check = monotonic() + RETRY_SECONDS
                else:
                    self.fetched_at = self.clock().astimezone(UTC)
                    self.error = None
                    self.next_check = monotonic() + REFRESH_SECONDS
            now = self.clock()
            today = now.astimezone(self.zone).date()
            end = today + timedelta(days=days - 1)
            fetched = self.fetched_at
            usable = fetched is not None and now - fetched <= MAX_CACHE_AGE
            status = "not_configured"
            if self.url:
                status = "unavailable"
                if usable:
                    status = "stale" if self.error else "available"
            return {
                "source": "garmin_connect_calendar",
                "status": status,
                "timezone": self.zone.key,
                "start_date": today.isoformat(),
                "end_date": end.isoformat(),
                "fetched_at": fetched.isoformat() if fetched is not None else None,
                "entries": [
                    {"date": day.isoformat(), "title": title}
                    for day, title in self.entries
                    if usable and today <= day <= end
                ],
                "warnings": [self.error] if self.error else [],
            }
