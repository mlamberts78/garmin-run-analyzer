from __future__ import annotations

import base64
import io
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from time import time
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from conftest import START

from garmin_run_analyzer.config import AppError, Config
from garmin_run_analyzer.garmin import Garmin, activity_hierarchy, retry_after


def jwt(expiry: float) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def response(status: int, body: str | bytes, **headers: str) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result.raw = io.BytesIO(body.encode() if isinstance(body, str) else body)
    result.headers.update(headers)
    return result


def fake_garmin(path: Path, monkeypatch: pytest.MonkeyPatch, replies: list[requests.Response]):
    source = Garmin(Config(data=path, secrets=path), lambda _: None)
    requests_made = []

    def dispatch(request, **options):
        assert options["verify"] and options["stream"]
        requests_made.append(request)
        return replies.pop(0)

    monkeypatch.setattr(source.session.get_adapter("https://"), "send", dispatch)
    return source, requests_made


def test_token_expiry_and_401_retries_once(synthetic_key, monkeypatch):
    expired = jwt(time() - 10)
    first = jwt(time() + 12_000)
    second = jwt(time() + 20_000)
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, expired),
            response(200, first),
            response(401, "secret-body"),
            response(200, second),
            response(200, "[]"),
            response(401, "bad"),
            response(200, second),
            response(401, "bad-again"),
        ],
    )
    with pytest.raises(AppError, match="garmin_token_expired"):
        source.check(START.date())
    source.check(START.date())
    with pytest.raises(AppError, match="garmin_http_401"):
        source.check(START.date())
    assert [req.method for req in calls] == [
        "POST",
        "POST",
        "GET",
        "POST",
        "GET",
        "GET",
        "POST",
        "GET",
    ]
    assert calls[1].headers["Authorization"] == "ApiKey synthetic-key"
    assert calls[4].headers["Authorization"] == f"Bearer {second}"


def test_proactive_refresh_403_and_safe_logging(synthetic_key, monkeypatch, caplog):
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 100)),
            response(200, "[]"),
            response(200, jwt(time() + 8000)),
            response(403, "private-activity-title"),
        ],
    )
    source.check(START.date())
    with pytest.raises(AppError, match="garmin_http_403"):
        source.check(START.date())
    assert [req.method for req in calls] == ["POST", "GET", "POST", "GET"]
    assert "private-activity-title" not in caplog.text and "synthetic-key" not in caplog.text


def test_retry_5xx_and_429_cooldown(synthetic_key, monkeypatch):
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9999)),
            response(503, "bad"),
            response(500, "bad"),
            response(200, "[]"),
            response(429, "no", **{"Retry-After": "47"}),
        ],
    )
    source.check(START.date())
    with pytest.raises(AppError) as error:
        source.check(START.date())
    assert error.value.status == 429 and error.value.retry_after == 47
    with pytest.raises(AppError, match="garmin_http_429"):
        source.check(START.date())
    assert len(calls) == 5
    assert retry_after("Sun, 25 Oct 2026 01:15:45 GMT", START) == 45


HIERARCHY = [
    {"key": "running", "parent": None},
    {"key": "trail_running", "parent": "running"},
    {"key": "track_running", "parent": "running"},
    {"key": "treadmill_running", "parent": "running"},
    {"key": "virtual_run", "parent": "treadmill_running"},
    {"key": "road_running", "parent": "running"},
    {"key": "walking", "parent": None},
    {"key": "rowing", "parent": None},
    {"key": "indoor_rowing", "parent": "rowing"},
    {"key": "cycling", "parent": None},
]


def activity(i, kind):
    return {
        "activityId": i,
        "activityType": {"typeKey": kind},
        "startTimeGMT": "2026-10-25 01:15:00",
        "averageRunningCadenceInStepsPerMinute": 171.5,
        "ownerFullName": "mock private name",
    }


def test_paginated_hierarchy_and_documented_shapes(synthetic_key, monkeypatch):
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9999)),
            response(200, json.dumps(HIERARCHY)),
            response(
                200,
                json.dumps(
                    [
                        activity(4, "track_running"),
                        activity(40, "walking"),
                        activity(1, "road_running"),
                    ]
                ),
            ),
            response(
                200,
                json.dumps(
                    [
                        activity(2, "treadmill_running"),
                        activity(3, "trail_running"),
                        activity(41, "rowing"),
                        activity(42, "cycling"),
                        activity(5, "virtual_run"),
                        {**activity(43, "indoor_rowing"), "avgStrokeCadence": 27, "distance": 2000},
                    ]
                ),
            ),
            response(200, "[]"),
            response(200, '{"activityId":1,"summaryDTO":{"averageRunCadence":172}}'),
            response(
                200,
                '{"activityId":43,"summaryDTO":{"averagePower":130,"averageStrokeCadence":28,"averageRunCadence":172}}',
            ),
        ],
    )
    runs = source.list_activities(START - timedelta(days=1), START + timedelta(days=1))
    assert [run.kind for run in runs] == [
        "road_running",
        "treadmill_running",
        "trail_running",
        "track_running",
        "virtual_run",
        "walking",
        "rowing",
        "cycling",
        "indoor_rowing",
    ]
    assert runs[0].metrics == {"cadence_spm": 171.5}
    assert runs[-3].metrics == {}
    assert runs[-1].metrics == {"distance_m": 2000, "stroke_rate_spm": 27}
    assert [parse_qs(urlsplit(call.url).query)["start"] for call in calls[2:5]] == [
        ["0"],
        ["3"],
        ["9"],
    ]
    assert source.details(1) == {"cadence_spm": 172}
    assert source.details(43, activity_kind="indoor_rowing") == {
        "power_w": 130,
        "stroke_rate_spm": 28,
    }


@pytest.mark.parametrize(
    ("page", "code"),
    [
        ("{}", "invalid_activity_page"),
        ("[false]", "invalid_activity_entry"),
        ('[{"activityId":false}]', "invalid_activity_id"),
        (json.dumps([activity(1, "unknown")]), "unknown_activity_type"),
        (
            json.dumps([activity(1, "running"), activity(1, "running")]),
            "unstable_activity_pagination",
        ),
    ],
)
def test_bad_activity_page(synthetic_key, monkeypatch, page, code):
    source, _ = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9999)),
            response(200, json.dumps(HIERARCHY)),
            response(200, page),
            response(200, json.dumps(HIERARCHY)),
        ],
    )
    with pytest.raises(AppError, match=code):
        source.list_activities(START, START)


def test_invalid_hierarchy():
    with pytest.raises(AppError, match="invalid_activity_hierarchy"):
        activity_hierarchy([*HIERARCHY, {"key": "circle", "parent": "circle"}])


def test_invalid_hierarchy_does_not_poison_sdk_cache(synthetic_key, monkeypatch):
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9999)),
            response(200, "{}"),
            response(200, json.dumps(HIERARCHY)),
            response(200, "[]"),
        ],
    )
    with pytest.raises(AppError, match="invalid_activity_types"):
        source.list_activities(START, START)
    assert source.list_activities(START, START) == []
    assert len(calls) == 4


def test_download_limit_and_redirect(synthetic_key, monkeypatch):
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9999)),
            response(200, b"x" * 1025),
            response(302, "private", Location="https://example.invalid/"),
        ],
    )
    source.session.config = replace(source.config, max_download=1024)
    with pytest.raises(AppError, match="garmin_response_too_large"):
        source.download(1)
    with pytest.raises(AppError, match="garmin_http_302"):
        source.check(START.date())
    assert len(calls) == 3
