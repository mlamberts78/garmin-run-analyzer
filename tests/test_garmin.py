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
from garmin_run_analyzer.garmin import Activity, Garmin, Run, activity_hierarchy, retry_after
from garmin_run_analyzer.normalize import fit_metrics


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


def test_garmin_training_reference_reads_documented_running_threshold(synthetic_key, monkeypatch):
    profile = {
        "zone1Floor": 90,
        "zone2Floor": 110,
        "zone3Floor": 130,
        "zone4Floor": 145,
        "zone5Floor": 165,
    }
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 12000)),
            response(
                200,
                json.dumps(
                    [
                        {
                            **profile,
                            "sport": "RUNNING",
                            "lactateThresholdHeartRateUsed": 160,
                            "maxHeartRateUsed": 181,
                            "restingHeartRateUsed": 52,
                        },
                        {**profile, "sport": "CYCLING", "lactateThresholdHeartRateUsed": 155},
                    ]
                ),
            ),
            response(200, '{"activityId":7,"summaryDTO":{"lactateThresholdHeartRate":163.5}}'),
            response(
                200,
                json.dumps(
                    {
                        "activityId": 7,
                        "eventTypeDTO": {"typeKey": "race", "privateLabel": "discard"},
                        "summaryDTO": {
                            "lactateThresholdHeartRate": 163.5,
                            "lactateThresholdSpeed": 4.1,
                            "directFunctionalThresholdPower": 340,
                            "privateMetric": 30,
                        },
                    }
                ),
            ),
        ],
    )
    profiles, reference = source.heart_rate_zones()
    assert profiles["RUNNING"] == [90, 110, 130, 145, 165]
    assert reference == {"lthr_bpm": 160, "max_bpm": 181, "resting_bpm": 52}
    assert source.activity_lactate_threshold(7) == 163.5
    metrics, context = source.run_details(7)
    assert not metrics
    assert context == {
        "activity_lthr": 163.5,
        "race": True,
        "threshold_speed_mps": 4.1,
        "threshold_power_w": 340,
    }
    assert urlsplit(calls[-1].url).path == "/activity-service/activity/7"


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


def test_health_uses_installed_sdk_wrappers_and_shared_auth_with_allowlisted_fields(
    synthetic_key, monkeypatch, caplog
):
    day = START.date()
    iso = day.isoformat()
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9000)),
            response(401, "ignored-secret-response"),
            response(200, jwt(time() + 10000)),
            response(
                200,
                json.dumps(
                    {
                        "data": [
                            {
                                "calendarDate": iso,
                                "source": "GARMIN",
                                "displayName": "omitted-name",
                                "movement": {"steps": {"value": 0}},
                                "stress": {"avgLevel": -1},
                            }
                        ]
                    }
                ),
            ),
            response(
                200,
                json.dumps(
                    {
                        "hrvSummaries": [
                            {
                                "calendarDate": iso,
                                "status": "NONE",
                                "lastNightAvg": 49,
                                "baseline": {"balancedLow": 35, "balancedUpper": 69},
                            }
                        ]
                    }
                ),
            ),
            response(
                200, json.dumps({"calendarDate": iso, "sleepScores": {"overall": {"value": 81}}})
            ),
            response(200, json.dumps([{"rowing": {"calendarDate": iso, "vo2MaxValue": 52}}])),
            response(
                200,
                json.dumps(
                    {
                        "dailyWeightSummaries": [
                            {
                                "summaryDate": iso,
                                "latestWeight": {
                                    "weight": 74300,
                                    "bodyFat": 18.5,
                                    "muscleMass": 32700,
                                    "bmi": 22,
                                },
                            }
                        ]
                    }
                ),
            ),
            response(200, json.dumps({"calendarDate": {"localDate": iso}, "restingHeartRate": 46})),
            response(200, json.dumps([{"date": iso, "charged": 55}])),
            response(200, json.dumps({"calendarDate": iso, "averageSpO2": 99})),
        ],
    )
    expected = {
        "daily_summary": {"steps": 0},
        "hrv": {
            "hrv_nightly_average": 49,
            "hrv_baseline_balanced_low": 35,
            "hrv_baseline_balanced_high": 69,
        },
        "sleep": {"sleep_score": 81},
        "vo2_max": {"vo2_max_rowing": 52},
        "weight": {"weight_kg": 74.3, "body_fat_pct": 18.5, "muscle_mass_kg": 32.7},
        "heart_rate": {"resting_heart_rate": 46},
        "body_battery": {"body_battery_report_charged": 55},
        "pulse_ox": {"spo2_report_average": 99},
    }
    assert {
        dataset: source.health(dataset, day, day)[iso]["values"] for dataset in expected
    } == expected
    assert [urlsplit(call.url).path for call in calls if call.method == "GET"] == [
        "/usersummary-service/v2/dailysummaries",
        "/usersummary-service/v2/dailysummaries",
        f"/hrv-service/hrv/daily/{iso}/{iso}",
        "/sleep-service/sleep/dailySleepSummariesByDate",
        f"/metrics-service/metrics/maxmet/daily/{iso}/{iso}",
        f"/weight-service/weight/range/{iso}/{iso}",
        "/wellness-service/wellness/dailyHeartRate",
        "/wellness-service/wellness/bodyBattery/reports/daily",
        f"/wellness-service/wellness/daily/spo2acclimation/{iso}",
    ]
    assert not any(
        value in caplog.text
        for value in ("ignored-secret-response", "omitted-name", "synthetic-key")
    )


@pytest.mark.parametrize(("status", "body"), [(200, "[]"), (400, ""), (404, "")])
def test_weight_falls_back_to_individual_weigh_ins(synthetic_key, monkeypatch, status, body):
    day = START.date()
    iso = day.isoformat()
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9000)),
            response(status, body),
            response(
                200,
                json.dumps([{"calendarDate": iso, "weight": 74, "bodyFat": 19, "muscleMass": 32}]),
            ),
        ],
    )
    assert source.health("weight", day, day)[iso]["values"] == {
        "weight_kg": 74,
        "body_fat_pct": 19,
        "muscle_mass_kg": 32,
    }
    assert [urlsplit(call.url).path for call in calls[1:]] == [
        f"/weight-service/weight/range/{iso}/{iso}",
        f"/weight-service/weight/all/{iso}/{iso}",
    ]
    assert parse_qs(urlsplit(calls[1].url).query) == {"includeAll": ["true"]}


@pytest.mark.parametrize("diagnostics", [False, True])
def test_weight_recovers_measurements_when_full_range_is_empty_and_individual_endpoint_rejects(
    synthetic_key, monkeypatch, diagnostics
):
    day = START.date()
    iso = day.isoformat()
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9000)),
            response(200, '{"dailyWeightSummaries":[]}'),
            response(400, ""),
            response(
                200,
                json.dumps(
                    {
                        "dateWeightList": [
                            {
                                "calendarDate": iso,
                                "weight": "73.85",
                                "timestampGMT": iso + "T06:00:00Z",
                            },
                            {
                                "calendarDate": iso,
                                "bodyFat": "18.5",
                                "muscleMass": "32600",
                                "timestampGMT": iso + "T06:00:00Z",
                            },
                        ]
                    }
                ),
            ),
        ],
    )
    checks = []
    reports = (
        source.weigh_ins(day, day, checks=checks)
        if diagnostics
        else source.health("weight", day, day)
    )
    assert reports[iso]["values"] == {
        "weight_kg": 73.85,
        "body_fat_pct": 18.5,
        "muscle_mass_kg": 32.6,
    }
    assert parse_qs(urlsplit(calls[-1].url).query) == {"includeAll": ["false"]}
    if not diagnostics:
        return
    assert checks == [
        {
            "endpoint": "range_all",
            "measurements": 0,
            "rows": 0,
            "usable_days": 0,
            "shape": "dailyWeightSummaries",
            "usable_rows": 0,
            "reported_fields": {"weight_kg": 0, "body_fat_pct": 0, "muscle_mass_kg": 0},
        },
        {"endpoint": "individual", "error": "garmin_http_400"},
        {
            "endpoint": "range_latest",
            "measurements": 2,
            "rows": 2,
            "usable_days": 1,
            "shape": "dateWeightList",
            "usable_rows": 2,
            "reported_fields": {"weight_kg": 1, "body_fat_pct": 1, "muscle_mass_kg": 1},
        },
    ]


def test_weight_does_not_cache_unknown_shape_as_empty(synthetic_key, monkeypatch):
    day = START.date()
    source, _ = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9000)),
            response(200, '{"unrecognized":[]}'),
            response(200, "[]"),
            response(200, "{}"),
        ],
    )
    with pytest.raises(AppError, match="unknown_weight_response"):
        source.health("weight", day, day)


def test_weight_obeys_garmin_backoff_without_another_request(synthetic_key, monkeypatch):
    day = START.date()
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [response(200, jwt(time() + 9000)), response(429, "", **{"Retry-After": "47"})],
    )
    with pytest.raises(AppError) as error:
        source.health("weight", day, day)
    assert error.value.status == 429
    assert len(calls) == 2


def test_weight_combines_sparse_official_endpoints_without_changing_observation_times(
    synthetic_key, monkeypatch
):
    start = START.date()
    end = start + timedelta(days=2)
    first, last = start.isoformat(), end.isoformat()
    source, calls = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9000)),
            response(
                200,
                json.dumps(
                    {
                        "dailyWeightSummaries": [
                            {
                                "summaryDate": first,
                                "allWeightMetrics": [
                                    {
                                        "weight": 74.2,
                                        "muscleMass": 32600,
                                        "bodyFat": 18.5,
                                        "timestampGMT": first + "T07:00:00Z",
                                    }
                                ],
                            },
                            {"summaryDate": last, "latestWeight": {"weight": 73.8}},
                        ]
                    }
                ),
            ),
            response(
                200,
                json.dumps(
                    [{"calendarDate": first, "weight": 74, "timestampGMT": first + "T08:00:00Z"}]
                ),
            ),
        ],
    )
    readings = source.health("weight", start, end)
    assert set(readings) == {first, last}
    assert readings[first]["values"] == {
        "weight_kg": 74,
        "body_fat_pct": 18.5,
        "muscle_mass_kg": 32.6,
    }
    assert readings[first]["timestamps"]["weight_measured_at"] == first + "T08:00:00+00:00"
    assert readings[first]["timestamps"]["body_fat_measured_at"] == first + "T07:00:00+00:00"
    assert readings[last]["values"] == {"weight_kg": 73.8}
    assert len(calls) == 3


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
                        {
                            **activity(43, "indoor_rowing"),
                            "avgStrokeCadence": 27,
                            "distance": 2000,
                            "aerobicTrainingEffect": 2.9,
                            "anaerobicTrainingEffect": 0,
                        },
                    ]
                ),
            ),
            response(200, "[]"),
            response(200, '{"activityId":1,"summaryDTO":{"averageRunCadence":172}}'),
            response(
                200,
                json.dumps(
                    {
                        "activityId": 43,
                        "summaryDTO": {
                            "averagePower": 130,
                            "averageStrokeCadence": 28,
                            "averageRunCadence": 172,
                            "trainingEffect": 3.1,
                            "anaerobicTrainingEffect": 5.2,
                        },
                    }
                ),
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
    assert runs[-1].metrics == {
        "distance_m": 2000,
        "stroke_rate_spm": 27,
        "aerobic_training_effect": 2.9,
        "anaerobic_training_effect": 0.0,
    }
    assert [parse_qs(urlsplit(call.url).query)["start"] for call in calls[2:5]] == [
        ["0"],
        ["3"],
        ["9"],
    ]
    assert source.details(1) == {"cadence_spm": 172}
    assert source.details(43, activity_kind="indoor_rowing") == {
        "power_w": 130,
        "stroke_rate_spm": 28,
        "aerobic_training_effect": 3.1,
    }
    assert fit_metrics(
        {"total_training_effect": 4.0, "total_anaerobic_training_effect": 1.5},
        summary=True,
        running=False,
    ) == {"aerobic_training_effect": 4.0, "anaerobic_training_effect": 1.5}


@pytest.mark.parametrize(
    ("page", "code"),
    [
        ("{}", "invalid_activity_page"),
        ("[false]", "invalid_activity_entry"),
        ('[{"activityId":false}]', "invalid_activity_id"),
        (json.dumps([activity(1, "invalid type key")]), "unknown_activity_type"),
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


def test_sport_hierarchy_and_unknown_activity_types_keep_the_original_identifiers(
    synthetic_key, monkeypatch
):
    hierarchy = [
        *HIERARCHY,
        {"key": "virtual_ride", "parent": None},
        {"key": "gravel_cycling", "parent": "cycling"},
        {"key": "synthetic_bike_variant", "parent": "gravel_cycling"},
        {"key": "synthetic_run_variant", "parent": "running"},
        {"key": "indoor_cycling", "parent": "cycling"},
        {"key": "e_bike_mountain", "parent": "cycling"},
    ]
    kinds = (
        "virtual_ride",
        "gravel_cycling",
        "synthetic_bike_variant",
        "indoor_cycling",
        "e_bike_mountain",
        "synthetic_run_variant",
        "synthetic_unknown",
    )
    items = [
        activity(index, kind) | {"averageBikingCadenceInRevPerMinute": 92, "maxSpeed": 25}
        for index, kind in enumerate(kinds, 1)
    ]
    source, _ = fake_garmin(
        synthetic_key.parent,
        monkeypatch,
        [
            response(200, jwt(time() + 9999)),
            response(200, json.dumps(hierarchy)),
            response(200, json.dumps(items)),
            response(200, json.dumps(hierarchy)),
            response(200, "[]"),
        ],
    )
    results = source.list_activities(START, START)
    assert tuple(row.kind for row in results) == kinds
    for row in results[:5]:
        assert isinstance(row, Activity) and row.sport == "cycling"
        assert row.metrics == {"cycling_cadence_rpm": 92, "max_speed_mps": 25}
    assert isinstance(results[5], Run)
    assert isinstance(results[6], Activity) and results[6].sport == "other"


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
