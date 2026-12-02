from __future__ import annotations

import logging
import math
import os
import random
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import partial
from time import monotonic
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import requests
import urllib3
from garmin_personal_api import GarminPersonalApiClient, PersonalApiAuthenticator
from garmin_personal_api.constants import DEFAULT_BASE_URL
from garmin_personal_api.errors import GarminPersonalApiError, HttpError

from .config import AppError, Config
from .health_data import (
    DATASETS,
    SINGLE_DATE_METHODS,
    WEIGH_IN_METRICS,
    merge_weigh_in,
    normalize_health,
    normalize_weights,
)
from .normalize import Metrics, activity_metrics, number, rest_metrics
from .training import workout_steps, zone_settings
from .util import parse_time, utcnow

PAGE_SIZE = 99
MAX_PAGES = 100
RUN_TYPES = {
    "running": "running",
    "road_running": "road_running",
    "treadmill_running": "treadmill_running",
    "track_running": "track_running",
    "indoor_track_running": "track_running",
    "trail_running": "trail_running",
    "virtual_run": "virtual_run",
}
ROWING_TYPES = {"rowing", "indoor_rowing"}
ACTIVITY_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")


@dataclass(frozen=True)
class Run:
    id: int
    kind: str
    start: datetime
    metrics: Metrics


@dataclass(frozen=True)
class Activity:
    id: int
    kind: str
    start: datetime
    metrics: Metrics


class Source(Protocol):
    def list_activities(self, start: datetime, end: datetime) -> list[Run | Activity]: ...
    def details(self, activity_id: int, *, activity_kind: str | None = None) -> Metrics: ...
    def run_details(self, activity_id: int) -> tuple[Metrics, dict[str, Any]]: ...
    def activity_lactate_threshold(self, activity_id: int) -> float | None: ...
    def download(self, activity_id: int) -> bytes: ...
    def health(self, dataset: str, start: date, end: date) -> dict[str, dict[str, Any]]: ...
    def heart_rate_zones(self) -> tuple[dict[str, list[int]], dict[str, float]]: ...
    def workouts(self, activity_id: int) -> list[dict[str, Any]]: ...


@contextmanager
def garmin_source(config: Config, wait: Callable[[float], None]) -> Iterator[Garmin]:
    source = Garmin(config, wait)
    try:
        yield source
    finally:
        source.session.close()


def retry_after(value: str, now: datetime) -> float:
    try:
        seconds = float(value)
        if math.isfinite(seconds):
            return max(0, seconds)
    except ValueError:
        try:
            date_value = parsedate_to_datetime(value)
            if date_value.tzinfo is None:
                date_value = date_value.replace(tzinfo=UTC)
            return max(0, (date_value - now).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass
    return 0


class BoundedSession(requests.Session):
    def __init__(self, config: Config, wait: Callable[[float], None]):
        super().__init__()
        self.trust_env = False
        self.config = config
        self.wait = wait
        self.next_request = 0.0
        self.throttle_until = 0.0

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        url = request.url
        if url is None or not url.startswith(DEFAULT_BASE_URL + "/"):
            raise AppError("invalid_garmin_origin")
        request.headers["Accept-Encoding"] = "identity"
        for attempt in range(3):
            left = self.throttle_until - monotonic()
            if left > 0:
                raise AppError("garmin_http_429", status=429, retry_after=left)
            self.wait(max(0, self.next_request - monotonic()))
            self.next_request = monotonic() + self.config.http_interval_ms / 1000
            try:
                return self._read(request, url)
            except (requests.RequestException, urllib3.exceptions.HTTPError, OSError):
                error = AppError("garmin_connection_error")
            except AppError as exc:
                if exc.status not in {408, 429} and not 500 <= exc.status < 600:
                    raise
                error = exc
            delay = max(error.retry_after, (2**attempt) + random.uniform(0, 0.5))
            if error.status == 429 and (attempt == 2 or delay > 5):
                self.throttle_until = monotonic() + delay
                raise AppError(error.code, status=429, retry_after=delay)
            if attempt == 2 or delay > 5:
                raise error from None
            self.wait(delay)
        raise AssertionError("HTTP retry loop exhausted")

    def _read(self, request: requests.PreparedRequest, url: str) -> requests.Response:
        deadline = monotonic() + 2 * self.config.timeout
        # The adapter does not follow redirects or buffer the body before our checks.
        with self.get_adapter(url).send(
            request, timeout=self.config.timeout, stream=True, verify=True, proxies={}
        ) as result:
            status = result.status_code
            if not 200 <= status < 300:
                raise AppError(
                    f"garmin_http_{status}",
                    status=status,
                    retry_after=retry_after(result.headers.get("Retry-After", ""), utcnow()),
                )
            if result.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise AppError("unexpected_garmin_content_encoding")
            limit = self.config.max_download if "/download-service/" in url else 4 * 1024**2
            if request.method == "POST":
                limit = 16 * 1024
            body = bytearray()
            while True:
                chunk = result.raw.read1(min(65536, limit - len(body) + 1))
                if monotonic() > deadline:
                    raise requests.Timeout()
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > limit:
                    raise AppError("garmin_response_too_large")
            # Public SDK wrappers consume Response.text/json/content synchronously.
            result._content = bytes(body)
            return result


class Garmin:
    def __init__(self, config: Config, wait: Callable[[float], None]):
        self.config = config
        self.session = BoundedSession(config, wait)
        self.auth = PersonalApiAuthenticator(
            timeout=config.timeout,
            session=self.session,
            bearer_token_cache_file=config.data / "token.json",
        )
        self.client = GarminPersonalApiClient("", timeout=config.timeout, session=self.session)
        self.auth.base_url = self.client.base_url = DEFAULT_BASE_URL
        self.wait = wait
        self.refresh_types = False
        logging.getLogger("garmin_personal_api").setLevel(logging.ERROR)

    def _token(self, refresh: bool) -> None:
        path = self.config.data / "token.json"
        if path.is_symlink():
            raise AppError("unsafe_token_cache_permissions")
        if path.exists():
            info = path.stat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size > 32768
                or (os.name == "posix" and info.st_mode & 0o077)
            ):
                raise AppError("unsafe_token_cache_permissions")
        token = self.auth.obtain_token(self.config.secret("garmin_api_key"), force_refresh=refresh)
        if not math.isfinite(token.expires_at) or token.expires_at <= utcnow().timestamp():
            raise AppError("garmin_token_expired")
        self.client.update_bearer_token(token.access_token)

    def call[T](self, action: Callable[[], T]) -> T:
        try:
            self._token(False)
            try:
                return action()
            except (AppError, HttpError) as exc:
                status = exc.status if isinstance(exc, AppError) else exc.status_code
                if status != 401:
                    raise
                self._token(True)
                return action()
        except HttpError as exc:
            raise AppError(f"garmin_http_{exc.status_code}", status=exc.status_code) from None
        except (GarminPersonalApiError, RecursionError, ValueError):
            raise AppError("invalid_garmin_response") from None
        except OSError:
            raise AppError("garmin_cache_io_error") from None

    def check(self, today: date) -> None:
        page = self.call(lambda: self.client.search_activities(limit=1, start_date=today))
        if not isinstance(page, list) or len(page) > 1:
            raise AppError("invalid_activity_page")

    def _hierarchy(self, *, force: bool = False) -> dict[str, str]:
        fetch = partial(self.client.get_activity_types, force_refresh=force or self.refresh_types)
        # The SDK caches HTTP success before we validate the hierarchy's shape.
        self.refresh_types = True
        result = activity_hierarchy(self.call(fetch))
        self.refresh_types = False
        return result

    def list_activities(self, start: datetime, end: datetime) -> list[Run | Activity]:
        # The server filters on the activity's local calendar date, which may differ from UTC.
        first_day = (start - timedelta(days=1)).date()
        last_day = (end + timedelta(days=1)).date()
        hierarchy = self._hierarchy()
        refreshed_hierarchy = False
        offset = 0
        seen: set[int] = set()
        found: list[Run | Activity] = []
        for _ in range(MAX_PAGES):
            self.wait(0)
            page = self.call(
                partial(
                    self.client.search_activities,
                    start=offset,
                    limit=PAGE_SIZE,
                    start_date=first_day,
                    end_date=last_day,
                )
            )
            if not isinstance(page, list) or len(page) > PAGE_SIZE:
                raise AppError("invalid_activity_page")
            if not page:
                return sorted(found, key=lambda run: (run.start, run.id))
            for item in page:
                if not isinstance(item, dict):
                    raise AppError("invalid_activity_entry")
                activity_id = item.get("activityId")
                if type(activity_id) is not int or not 0 < activity_id < 2**63:
                    raise AppError("invalid_activity_id")
                if activity_id in seen:
                    raise AppError("unstable_activity_pagination")
                seen.add(activity_id)
                descriptor = item.get("activityType")
                key = descriptor.get("typeKey") if isinstance(descriptor, dict) else None
                if isinstance(key, str) and key not in hierarchy and not refreshed_hierarchy:
                    hierarchy = self._hierarchy(force=True)
                    refreshed_hierarchy = True
                if not isinstance(key, str) or key not in hierarchy:
                    raise AppError("unknown_activity_type")
                is_run = key in RUN_TYPES or hierarchy[key] == "running"
                when = item.get("startTimeGMT")
                if when is None:
                    epoch_ms = number(item.get("beginTimestamp"), 0, 253402300799000)
                    if epoch_ms is not None:
                        when = datetime.fromtimestamp(epoch_ms / 1000, UTC).isoformat()
                try:
                    timestamp = parse_time(when)
                except AppError:
                    if is_run:
                        raise
                    logging.getLogger(__name__).warning("activity_summary_missing_start")
                    continue
                if start <= timestamp <= end:
                    if is_run:
                        found.append(
                            Run(
                                activity_id,
                                RUN_TYPES.get(key, "running"),
                                timestamp,
                                rest_metrics(item),
                            )
                        )
                    else:
                        kind = key if ACTIVITY_KEY.fullmatch(key) else "other"
                        metrics = activity_metrics(item, rowing=key in ROWING_TYPES)
                        found.append(Activity(activity_id, kind, timestamp, metrics))
            offset += len(page)
        raise AppError("activity_page_limit_reached")

    def activity_fields(self, activity_id: int) -> tuple[dict[str, Any], bool]:
        value = self.call(lambda: self.client.get_activity(activity_id))
        if (
            not isinstance(value, dict)
            or type(value.get("activityId")) is not int
            or value["activityId"] != activity_id
        ):
            raise AppError("invalid_activity_details")
        summary = value.get("summaryDTO")
        if not isinstance(summary, dict) or not summary:
            raise AppError("activity_details_unavailable")
        event = value.get("eventTypeDTO")
        return summary, isinstance(event, dict) and event.get("typeKey") == "race"

    def details(self, activity_id: int, *, activity_kind: str | None = None) -> Metrics:
        summary, _ = self.activity_fields(activity_id)
        if activity_kind is not None:
            return activity_metrics(summary, rowing=activity_kind in ROWING_TYPES, details=True)
        return rest_metrics(summary, details=True)

    def activity_lactate_threshold(self, activity_id: int) -> float | None:
        return number(self.activity_fields(activity_id)[0].get("lactateThresholdHeartRate"), 1, 255)

    def run_details(self, activity_id: int) -> tuple[Metrics, dict[str, Any]]:
        summary, race = self.activity_fields(activity_id)
        context: dict[str, Any] = {"race": race}
        for key, field, minimum, maximum in (
            ("activity_lthr", "lactateThresholdHeartRate", 60, 255),
            ("threshold_speed_mps", "lactateThresholdSpeed", 0.5, 12),
            ("threshold_power_w", "directFunctionalThresholdPower", 1, 2000),
        ):
            if (value := number(summary.get(field), minimum, maximum)) is not None:
                context[key] = value
        return rest_metrics(summary, details=True), context

    def download(self, activity_id: int) -> bytes:
        return self.call(lambda: self.client.download_activity(activity_id))

    def health(self, dataset: str, start: date, end: date) -> dict[str, dict[str, Any]]:
        if dataset == "weight":
            return self.weigh_ins(start, end)
        method = getattr(self.client, DATASETS[dataset].method)
        args = (start,) if dataset in SINGLE_DATE_METHODS else (start, end)
        raw = self.call(partial(method, *args))
        return normalize_health(dataset, raw, start, end, ZoneInfo(self.config.timezone))

    def weigh_ins(
        self, start: date, end: date, *, checks: list[dict[str, Any]] | None = None
    ) -> dict[str, dict[str, Any]]:
        zone = ZoneInfo(self.config.timezone)
        reports: dict[str, dict[str, Any]] = {}
        attempts = (
            ("range_all", partial(self.client.get_weight_measurements, start, end)),
            ("individual", partial(self.client.get, f"/weight-service/weight/all/{start}/{end}")),
            (
                "range_latest",
                partial(
                    self.client.get,
                    f"/weight-service/weight/range/{start}/{end}",
                    params={"includeAll": "false"},
                ),
            ),
        )
        accepted = False
        errors: list[AppError] = []
        for endpoint, fetch in attempts:
            if checks is None and endpoint == "range_latest" and reports:
                break
            check: dict[str, Any] = {"endpoint": endpoint}
            if checks is not None:
                checks.append(check)
            try:
                raw = self.call(fetch)
                batch = normalize_weights(
                    raw, start, end, zone, check=check if checks is not None else None
                )
            except AppError as exc:
                check["error"] = exc.code
                if exc.retry_after or (
                    exc.status not in (400, 404, 405)
                    and exc.code
                    not in {
                        "unknown_weight_response",
                        "weight_entries_missing",
                        "invalid_health_date",
                        "unusable_weight_measurement",
                    }
                ):
                    raise
                errors.append(exc)
                continue
            accepted = True
            check["usable_days"] = len(batch)
            for day, report in batch.items():
                existing = reports.setdefault(day, report)
                if existing is not report:
                    merge_weigh_in(existing, report)
            if (
                checks is None
                and len(reports) == (end - start).days + 1
                and all(WEIGH_IN_METRICS.keys() <= day["values"].keys() for day in reports.values())
            ):
                return reports
        if not reports:
            malformed = next((error for error in errors if not error.status), None)
            if malformed is not None:
                raise malformed
            if not accepted and errors:
                raise errors[0]
        return reports

    def heart_rate_zones(self) -> tuple[dict[str, list[int]], dict[str, float]]:
        return zone_settings(self.call(self.client.get_heart_rate_zones))

    def workouts(self, activity_id: int) -> list[dict[str, Any]]:
        return workout_steps(self.call(partial(self.client.get_activity_workouts, activity_id)))


def activity_hierarchy(value: object) -> dict[str, str]:
    if not isinstance(value, list) or len(value) > 2048:
        raise AppError("invalid_activity_types")
    parents: dict[str, str | None] = {}
    for item in value:
        if not isinstance(item, dict):
            raise AppError("invalid_activity_types")
        key, parent = item.get("key"), item.get("parent")
        if (
            not isinstance(key, str)
            or not key
            or key in parents
            or (parent is not None and not isinstance(parent, str))
        ):
            raise AppError("invalid_activity_types")
        parents[key] = parent
    if "running" not in parents or parents["running"] is not None:
        raise AppError("running_hierarchy_missing")
    roots = {}
    for key in parents:
        current = key
        visited = {current}
        while current != "running" and (parent := parents[current]) not in (None, ""):
            if parent in visited or parent not in parents:
                raise AppError("invalid_activity_hierarchy")
            visited.add(parent)
            current = parent
        roots[key] = current
    return roots
