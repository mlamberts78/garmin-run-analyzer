from __future__ import annotations

import base64
import hmac
import itertools
import json
import logging
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from statistics import mean, median
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from .analysis import comparable_pace
from .calendar_feed import CalendarFeed
from .config import AppError, Config
from .health import Cache, calendar_days, needs_health_check, previous_date, read_health_cache
from .health_data import (
    DATASETS,
    HISTORY_DATASETS,
    UNSUPPORTED_METRICS,
    WEIGH_IN_METRICS,
    WEIGH_IN_VERSION,
    metric_definitions,
    weigh_in_time,
)
from .normalize import pace
from .store import Store, open_store
from .training import zone_sport
from .training_load import (
    MIN_RUN_SCORES,
    RUN_LOAD_DAYS,
    LoadTotal,
    LoadWindow,
    RunScore,
    compare_run_load,
    load_total,
    load_windows,
)
from .util import (
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    HEALTH_WINDOWS,
    HISTORY_WINDOWS,
    SYNC_CLAIM,
    SYNC_REQUEST,
    atomic_write,
    compact,
    health_request_path,
    history_request_path,
    operational_error_code,
    parse_time,
    run_retry_path,
    training_request_path,
    utcnow,
    zone_request_path,
)

LOG = logging.getLogger(__name__)
PAGE_SIZES = (15, 30, 60)
DATA_FILTERS = {
    "all": "All activities",
    "full": "Full",
    "summary": "Summary only",
    "partial": "Partial",
    "queued": "Details queued",
}
TUNNEL_STATES = {
    "ready": ("Ready", "good"),
    "not_ready": ("Not ready", "caution"),
    "unavailable": ("Unreachable", "caution"),
    "stale": ("Status expired", "caution"),
    "unknown": ("No check yet", ""),
}
FORM_BYTES = 1024
RUN_PATH = re.compile(r"/runs/([1-9][0-9]{0,18})(\.json)?")
ACTIVITY_PATH = re.compile(r"/activities/([1-9][0-9]{0,18})")
RETRY_PATH = re.compile(r"/(runs|activities)/([1-9][0-9]{0,18})/retry")
ANALYSIS_PATH = re.compile(r"/(runs|activities)/([1-9][0-9]{0,18})/analysis")
WEEK_PATH = re.compile(r"/weeks/([0-9]{4}-[0-9]{2}-[0-9]{2})")
SUMMARY_PERIODS = ("day", "week", "month")
ZONE_LABELS = ("Below zone 1", "Zone 1", "Zone 2", "Zone 3", "Zone 4", "Zone 5")
HOST = re.compile(r"(?:[a-z0-9.-]{1,253}|\[[0-9a-f:.]{2,45}\])(?::[0-9]{1,5})?", re.IGNORECASE)
RUN_NAMES = {
    "running": "Run",
    "road_running": "Road run",
    "trail_running": "Trail run",
    "treadmill_running": "Treadmill run",
    "track_running": "Track run",
    "virtual_run": "Virtual run",
}
WEIGH_IN_LABELS = {
    "weight_kg": "Weight",
    "body_fat_pct": "Body fat",
    "muscle_mass_kg": "Muscle mass",
}
HEALTH_SYNC_DATASETS = {
    "weight": "Weigh-ins",
    "daily_summary": "Daily wellness",
    "hrv": "HRV history",
    "sleep": "Sleep",
    "vo2_max": "VO₂max",
    "hrv_night": "Overnight HRV timing",
    "heart_rate": "Heart rate",
    "body_battery": "Body Battery",
    "pulse_ox": "SpO₂",
}
HEALTH_SECTIONS = {
    "Recovery": (
        ("hrv_nightly_average", "Nightly HRV"),
        ("hrv_7_day_average", "7-day HRV"),
        ("hrv_baseline_balanced_low", "Garmin HRV baseline low"),
        ("hrv_baseline_balanced_high", "Garmin HRV baseline high"),
        ("hrv_status", "Garmin HRV status"),
        ("resting_heart_rate", "Resting heart rate"),
        ("resting_or_min_heart_rate", "Resting or minimum heart rate"),
        ("resting_heart_rate_7_day_average", "7-day resting heart rate"),
        ("body_battery_latest", "Latest Body Battery"),
        ("stress_average", "Average stress"),
    ),
    "Sleep": (
        ("sleep_duration", "Sleep duration"),
        ("sleep_score", "Sleep score"),
        ("sleep_deep", "Deep sleep"),
        ("sleep_light", "Light sleep"),
        ("sleep_rem", "REM sleep"),
        ("sleep_awake", "Awake"),
        ("nap_duration", "Naps"),
        ("sleep_respiration_average", "Sleep respiration"),
        ("sleep_spo2_average", "Sleep SpO₂"),
    ),
    "Body composition": tuple(WEIGH_IN_LABELS.items()),
    "Daily activity and vitals": (
        ("steps", "Steps"),
        ("step_goal", "Step goal"),
        ("step_distance", "Step distance"),
        ("moderate_intensity", "Moderate intensity"),
        ("vigorous_intensity", "Vigorous intensity"),
        ("min_heart_rate", "Minimum heart rate"),
        ("max_heart_rate", "Maximum heart rate"),
        ("respiration_average", "Average respiration"),
        ("spo2_average", "Average SpO₂"),
        ("vo2_max_generic", "VO₂max"),
        ("vo2_max_cycling", "Cycling VO₂max"),
        ("vo2_max_rowing", "Rowing VO₂max"),
    ),
}
HEALTH_TRENDS = (
    ("hrv_nightly_average", "Nightly HRV", "ms", 1),
    ("resting_or_min_heart_rate", "Resting or minimum heart rate", "bpm", 1),
    ("sleep_duration", "Sleep duration", "h", 3600),
    *((key, label, WEIGH_IN_METRICS[key].unit, 1) for key, label in WEIGH_IN_LABELS.items()),
)
HEALTH_LABELS = {key: label for fields in HEALTH_SECTIONS.values() for key, label in fields}
CONDITIONS = {
    "healthy": "Healthy",
    "upstream_degraded": "Garmin connection degraded",
    "stale_listing": "Poll overdue",
    "worker_cycle_failed": "Worker cycle failed",
    "worker_stalled_or_stopped": "Worker stopped or stalled",
    "bootstrap_required": "Bootstrap required",
}


def text(value: object) -> str:
    return escape(str(value))


def duration(value: float | None) -> str:
    if value is None:
        return "—"
    hours, seconds = divmod(round(value), 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def measure(value: float | None, unit: str, decimals: int = 0) -> str:
    return "—" if value is None else f"{value:,.{decimals}f} {unit}"


def distance(value: float | None) -> str:
    return measure(value / 1000 if value is not None else None, "km", 2)


def per_km(value: float | None) -> str:
    return "—" if value is None else f"{duration(value)} /km"


def clock_time(value: str | None, zone: ZoneInfo) -> str:
    if not value:
        return "—"
    return datetime.fromisoformat(value).astimezone(zone).strftime("%d %b %Y, %H:%M %Z")


def same_dashboard_origin(host: str, origins: list[str]) -> bool:
    if len(origins) != 1:
        return False
    origin = origins[0].lower()
    host = host.lower()
    for scheme, default_port in (("http", ":80"), ("https", ":443")):
        if origin in {f"{scheme}://{host}", f"{scheme}://{host.removesuffix(default_port)}"}:
            return True
    return False


def retry_time(timestamp: float, zone: ZoneInfo) -> str:
    if timestamp <= datetime.now(UTC).timestamp():
        return ""
    return clock_time(datetime.fromtimestamp(timestamp, UTC).isoformat(), zone)


def table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    headings = "".join(f'<th scope="col">{text(label)}</th>' for label in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="table-scroll"><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>'


def layout(title: str, body: str) -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{text(title)} · Garmin Run Analyzer</title><link rel="stylesheet" href="/dashboard.css"></head>
<body><a class="skip" href="#main">Skip to content</a><header class="top"><div class="shell">
<a class="brand" href="/"><span class="mark" aria-hidden="true">G</span> Garmin Run Analyzer</a>
<nav aria-label="Main navigation"><a href="/"{' aria-current="page"' if title == "Activities" else ""}>Activities</a>
<a href="/summary"{' aria-current="page"' if title == "Training summary" else ""}>Training</a>
<a href="/health"{' aria-current="page"' if title == "Health" else ""}>Health</a>
<a href="/status"{' aria-current="page"' if title == "Status" else ""}>Status</a></nav>
</div></header>
<main id="main" class="shell">{body}</main><footer class="shell">Data provided by Garmin. Derived values calculated locally.</footer>
</body></html>"""


def system_status(config: Config, status: dict[str, Any], csrf: str, feedback: str) -> str:
    zone = ZoneInfo(config.timezone)
    summary_count = 0
    activity_summary_count = 0
    if status["initialized"]:
        with open_store(config.data) as store:
            summary_count = store.enrichable_count()
            activity_summary_count = store.activity_enrichable_count()
    condition = status["worker"] if status["initialized"] else "bootstrap_required"
    tone = "good" if condition == "healthy" else "caution"
    counts, requests = status["counts"], status["requests"]
    tunnel = status["tunnel"]
    tunnel_label, tunnel_tone = TUNNEL_STATES[tunnel["state"]]
    cards = [
        (
            "Worker",
            CONDITIONS.get(condition, "Unknown"),
            f"Last poll {clock_time(status['last_successful_poll'], zone)}",
            tone,
        ),
        (
            "Stored runs",
            counts["stored"],
            f"{counts['awaiting_import']} awaiting import · {counts['awaiting_export']} awaiting export",
            "",
        ),
        (
            "MCP tunnel",
            tunnel_label,
            f"Last check {clock_time(tunnel['checked_at'], zone)}"
            if tunnel["checked_at"]
            else "Waiting for the first tunnel check. Check the MCP service logs if this persists.",
            tunnel_tone,
        ),
    ]
    last_report = f"Last successful MCP report {clock_time(tunnel['last_report_at'], zone)}"
    if tunnel["last_report_at"] is None:
        last_report = "No MCP report requested yet."
    report_note = f'<p class="muted mcp-report">{text(last_report)}</p>'
    summary = "".join(
        f'<article class="panel"><p class="label">{text(label)}</p>'
        f'<p class="card-value {card_tone}">{text(value)}</p>'
        f'<p class="muted">{text(note)}</p>{report_note if label == "MCP tunnel" else ""}</article>'
        for label, value, note, card_tone in cards
    )
    problems = ""
    if status["lookback_gap"]:
        gap = status["lookback_gap"]
        problems += f'<p class="message">Uncovered polling interval from {text(clock_time(gap["from"], zone))} to {text(clock_time(gap["to"], zone))}.</p>'
    if status["recent_errors"]:
        errors = [
            (text(clock_time(item["at"], zone)), text(item["stage"]), text(item["code"]))
            for item in status["recent_errors"]
        ]
        problems += f'<details class="panel errors"><summary>Recent errors ({len(errors)})</summary>{table(("Time", "Stage", "Error"), errors)}</details>'
    action = ""
    if requests["details"]:
        action = '<p class="muted" role="status">Historical details requested. Waiting for the worker to start.</p>'
    elif summary_count or activity_summary_count:
        label = "Fetch activity details" if activity_summary_count else "Fetch run details"
        action = f'''<form method="post" action="/enrich">
<input type="hidden" name="csrf" value="{text(csrf)}">
<button type="submit">{label} ({summary_count + activity_summary_count})</button></form>
<p class="muted">Retrieve available laps and recording samples for historical summaries.</p>'''
    if counts["awaiting_details"]:
        action += f'<p class="muted" role="status">Historical runs awaiting details: {counts["awaiting_details"]}. Open a run for its status.</p>'
    message = f'<p class="message" role="status">{text(feedback)}</p>' if feedback else ""
    return layout(
        "Status",
        '<div class="heading"><h1>Status &amp; imports</h1><a class="button secondary" href="/status">Refresh</a></div>'
        f'{message}<section class="cards" aria-label="Analyzer status">{summary}</section>{problems}'
        f"{history_panel(status, csrf, zone, action)}",
    )


def overview(
    config: Config,
    status: dict[str, Any],
    page: int,
    csrf: str,
    feedback: str,
    *,
    page_size: int,
    data_quality: str,
) -> str:
    zone = ZoneInfo(config.timezone)
    runs = []
    latest = None
    if status["initialized"]:
        with open_store(config.data) as store:
            runs = store.recent_activities(
                page_size + 1, (page - 1) * page_size, data_quality, include_other=True
            )
            latest = store.latest_run_state()
    rows = []
    for run in runs[:page_size]:
        data = json.loads(run["metrics"])
        start = datetime.fromtimestamp(run["started"], UTC).isoformat()
        speed = pace(data.get("speed_mps")) if run["is_run"] else None
        name = activity_name(run["kind"])
        path = "runs" if run["is_run"] else "activities"
        quality = "Full"
        if run["enriching"]:
            quality = "Details queued"
        elif run["summary_only"]:
            quality = "Summary only"
        elif run["partial"]:
            quality = "Partial"
        rows.append(
            (
                f'<a class="run-link" href="/{path}/{run["id"]}">{text(name)}</a>',
                text(clock_time(start, zone)),
                distance(data.get("distance_m")),
                duration(data.get("timer_s")),
                per_km(speed),
                f'<span class="pill">{quality}</span>' if quality != "Full" else quality,
            )
        )
    recent = (
        table(("Activity", "Started", "Distance", "Timer", "Pace", "Data"), rows)
        if rows
        else '<p class="empty muted">No activities on this page.</p>'
    )
    view = f"size={page_size}&amp;quality={data_quality}"
    previous = f'<a href="/?page={page - 1}&amp;{view}">Previous</a>' if page > 1 else ""
    following = (
        f'<a href="/?page={page + 1}&amp;{view}">Next</a>'
        if len(runs) > page_size and page < 10000
        else ""
    )
    pagination = (
        f'<nav class="pagination" aria-label="Activity pages">{previous}<span>Page {page}</span>{following}</nav>'
        if previous or following
        else ""
    )
    message = f'<p class="message" role="status">{text(feedback)}</p>' if feedback else ""
    quality_options = select_options(DATA_FILTERS.items(), data_quality)
    size_options = select_options(((size, str(size)) for size in PAGE_SIZES), page_size)
    return layout(
        "Activities",
        f"""<div class="heading"><h1>Activities</h1><a class="button secondary" href="/?page={page}&amp;{view}">Refresh</a></div>
{message}{latest_panel(latest, status, csrf, zone)}
<section class="panel activity"><div class="heading"><h2>Recent activities</h2>
<form class="controls" method="get" action="/"><label>Data <select name="quality">{quality_options}</select></label>
<label>Rows <select name="size">{size_options}</select></label><button class="secondary" type="submit">Apply</button></form></div>
{recent}{pagination}<p class="muted"><a href="/status#garmin-imports">Import history or fetch details in bulk</a></p></section>""",
    )


def select_options(choices: Iterable[tuple[str | int, str]], selected: str | int) -> str:
    return "".join(
        f'<option value="{text(value)}"{" selected" if value == selected else ""}>{text(label)}</option>'
        for value, label in choices
    )


def health_window(value: str, period: str, today: date) -> tuple[date, int]:
    end = date.fromisoformat(value)
    if (
        value != end.isoformat()
        or end > today
        or period not in {str(days) for days in HEALTH_WINDOWS}
    ):
        raise ValueError("invalid_health_window")
    return end, int(period)


def health_value(value: object, unit: str) -> str:
    if isinstance(value, str):
        return text(value.capitalize())
    if not isinstance(value, int | float):
        return "—"
    if unit == "s":
        hours, minutes = divmod(round(value / 60), 60)
        return f"{hours}h {minutes:02d}m"
    if unit == "m":
        return distance(value)
    if unit == "score_0_100":
        return f"{value:.0f} / 100"
    return measure(value, unit, 0 if value == int(value) else 1)


def health_url(day: date, days: int, metric: str = "") -> str:
    return f"/health?date={day.isoformat()}&days={days}" + (f"&metric={metric}" if metric else "")


def health_chart(label: str, unit: str, data: dict[str, Any], link: str = "") -> str:
    title = f'<a href="{text(link)}">{text(label)}</a>' if link else text(label)
    chart = text(compact({"label": label, "unit": unit, **data}))
    instruction = "Use arrow keys to inspect readings."
    if data.get("links"):
        instruction += " Press Enter to open the selected date."
    return f'''<div class="chart" data-health-chart="{chart}" hidden><h3>{title} <span class="muted">{text(unit)}</span></h3>
<div class="chart-frame"><canvas tabindex="0" aria-label="{text(label)}. {instruction}"></canvas>
<output class="chart-tooltip" aria-live="polite" hidden></output></div></div>'''


def reading_gap(points: list[float | None]) -> bool:
    observed = [index for index, value in enumerate(points) if value is not None]
    return bool(observed and observed[-1] - observed[0] + 1 > len(observed))


GAP_NOTE = '<p class="muted chart-note">Dashes between points span dates without a reading.</p>'


def daily_timeline(
    day: date, zone: ZoneInfo, cache: Cache, dataset: str, sessions: list[sqlite3.Row]
) -> str:
    entry = cache.get((day, dataset))
    readings = entry[1]["series"].get(dataset) if entry and entry[1] else None
    if not readings:
        return '<p class="muted">No timestamped readings are saved for this date.</p>'
    start = datetime.combine(day, time.min, zone).timestamp()
    bins = int(
        (datetime.combine(day + timedelta(days=1), time.min, zone).timestamp() - start) // 300
    )
    points: list[float | None] = [None] * bins
    timestamps: list[str | None] = [None] * bins
    for when, value in readings["points"]:
        index = int((parse_time(when).timestamp() - start) // 300)
        if 0 <= index < bins:
            points[index] = value
            timestamps[index] = when
    if not any(point is not None for point in points):
        return '<p class="muted">No timestamped readings are saved for this date.</p>'
    markers = [
        [
            (row["started"] - start) / 300,
            f"/{'runs' if row['is_run'] else 'activities'}/{row['id']}",
        ]
        for row in sessions
    ]
    return health_chart(
        "Recorded during the day",
        "bpm" if dataset == "heart_rate" else "score / 100",
        {
            "points": points,
            "start": "00:00",
            "end": "24:00",
            "timestamps": timestamps,
            "timezone": zone.key,
            "markers": markers,
        },
    )


def health_metric_detail(
    metric: str,
    end: date,
    days: int,
    zone: ZoneInfo,
    cache: Cache,
    history: dict[date, dict[str, Any]],
    sessions: list[sqlite3.Row],
    definitions: dict[str, dict[str, str]],
) -> str:
    label = HEALTH_LABELS[metric]
    key_unit = definitions[metric]["unit"]
    divisor = 3600 if key_unit == "s" else 1
    unit = {"s": "h", "category": "", "score_0_100": "score / 100"}.get(key_unit, key_unit)
    points = [
        round(row[metric] / divisor, 2) if isinstance(row.get(metric), int | float) else None
        for row in history.values()
    ]
    chart = ""
    note = GAP_NOTE if reading_gap(points) else ""
    if any(point is not None for point in points):
        data: dict[str, Any] = {
            "points": points,
            "start": next(iter(history)).isoformat(),
            "end": end.isoformat(),
            "links": [health_url(day, days, metric) for day in history],
        }
        if metric == "hrv_nightly_average":
            data["overlays"] = [
                [row.get(key) for row in history.values()]
                for key in (
                    "hrv_7_day_average",
                    "hrv_baseline_balanced_low",
                    "hrv_baseline_balanced_high",
                )
            ]
            data["overlayLabels"] = ["7-day HRV average", "Baseline low", "Baseline high"]
            note += '<p class="muted chart-note">Gold shows the 7-day HRV average. Blue-gray lines show Garmin’s personal baseline.</p>'
        chart = health_chart(label, unit, data)
    keys = [metric]
    if metric == "resting_heart_rate":
        summary_key = "resting_or_min_heart_rate"
        keys.append(summary_key)
        summary_points = [row.get(summary_key) for row in history.values()]
        if any(value is not None for value in summary_points):
            if not note and reading_gap(summary_points):
                note = GAP_NOTE
            chart += health_chart(
                HEALTH_LABELS[summary_key],
                "bpm",
                {
                    "points": summary_points,
                    "start": next(iter(history)).isoformat(),
                    "end": end.isoformat(),
                    "links": [health_url(day, days, metric) for day in history],
                },
            )
    if metric.startswith("hrv_"):
        keys += [
            key
            for key in (
                "hrv_7_day_average",
                "hrv_baseline_balanced_low",
                "hrv_baseline_balanced_high",
            )
            if key != metric
        ]
    if metric.startswith("sleep_"):
        keys += [
            key
            for key in (
                "sleep_duration",
                "sleep_score",
                "sleep_deep",
                "sleep_light",
                "sleep_rem",
                "sleep_awake",
            )
            if key != metric
        ]
        phases = ("sleep_deep", "sleep_light", "sleep_rem", "sleep_awake")
        stages = [
            [round(row[key] / 3600, 3) for key in phases]
            if all(key in row for key in phases)
            else None
            for row in history.values()
        ]
        if any(stage is not None for stage in stages):
            chart += health_chart(
                "Sleep stages",
                "h",
                {
                    "points": [sum(stage) if stage is not None else None for stage in stages],
                    "stacks": stages,
                    "start": next(iter(history)).isoformat(),
                    "end": end.isoformat(),
                    "links": [health_url(day, days, metric) for day in history],
                },
            )
            chart += '<p class="muted">Deep in blue, light in green, REM in purple and awake in gold.</p>'
    rows = [
        (
            f'<a href="{text(health_url(day, days, metric))}">{day.isoformat()}</a>',
            *(health_value(row.get(key), definitions[key]["unit"]) for key in keys),
        )
        for day, row in reversed(history.items())
    ]
    content = table(("Date", *(HEALTH_LABELS[key] for key in keys)), rows)
    timeline = ""
    if metric.startswith("resting_") or metric in {
        "min_heart_rate",
        "max_heart_rate",
        "body_battery_latest",
    }:
        dataset = "body_battery" if metric == "body_battery_latest" else "heart_rate"
        timeline = daily_timeline(end, zone, cache, dataset, sessions)
        if sessions:
            links = [
                (
                    activity_link(row, activity_name(row["kind"])),
                    text(clock_time(datetime.fromtimestamp(row["started"], UTC).isoformat(), zone)),
                )
                for row in sessions
            ]
            timeline += table(("Activity on this day", "Started"), links)
    return f'<section class="panel" id="metric-history"><h2>{text(label)} history</h2>{chart}{note}{timeline}{content}</section>'


def health_sync_panel(
    cache: Cache,
    start: date,
    end: date,
    now: datetime,
    zone: ZoneInfo,
    pending: bool,
    summary: dict[str, Any],
    backoff: str,
) -> str:
    today = now.astimezone(zone).date()
    days = calendar_days(start, end)
    state = summary.get("state", "")
    if pending:
        message = {
            "running": "Health sync running.",
            "waiting": "Health sync paused. It will resume automatically.",
        }.get(state, "Health sync queued.")
        if retry := retry_time(summary.get("retry_at", 0), zone) or backoff:
            message += f" Next attempt after {retry}."
        message += " Refresh this page to check progress."
    elif state == "partial" or summary.get("warnings"):
        message = "Health sync finished with warnings. Use Sync health to try again."
    elif summary:
        message = "Health sync complete."
    else:
        message = "Use Sync health to check this period."
    if summary.get("at"):
        message += f" Last check {clock_time(summary['at'], zone)}."
    elif last_fetch := max((entry[0] for entry in cache.values()), default=0):
        checked_at = datetime.fromtimestamp(last_fetch, UTC).isoformat()
        message += f" Last check in this view {clock_time(checked_at, zone)}."
    warnings = ", ".join(summary.get("warnings", []))
    rows = []
    fields = [("weight", key, label) for key, label in WEIGH_IN_LABELS.items()]
    fields += [(dataset, "", label) for dataset, label in HEALTH_SYNC_DATASETS.items()]
    sync_started = summary.get("started_at", now.timestamp()) if pending else None
    for dataset, key, label in fields:
        checked_days = days if dataset in HISTORY_DATASETS else [end]
        errors = summary.get("errors", {}).get(dataset, {})
        counts = dict.fromkeys(("Saved", "No data returned", "Waiting", "Unchecked", "Error"), 0)
        selected = ""
        last_saved = ""
        for day in checked_days:
            entry = cache.get((day, dataset))
            payload = entry[1] if entry else None
            needs_check = needs_health_check(
                entry, dataset, day, today, now.timestamp(), sync_started
            )
            if payload and (not key or key in payload["values"]):
                status = "Saved"
                last_saved = day.isoformat()
            elif pending and needs_check:
                status = "Waiting"
            elif day.isoformat() in errors:
                status = "Error"
            elif entry is None or (
                key and payload and payload.get("weigh_in_version") != WEIGH_IN_VERSION
            ):
                status = "Unchecked"
            else:
                status = "No data returned"
            counts[status] += 1
            if day == end:
                selected = status
        rows.append(
            (
                text(label),
                str(len(checked_days)),
                *(str(count) for count in counts.values()),
                selected,
                last_saved or "—",
            )
        )
    coverage = table(
        (
            "Measurement or dataset",
            "Days",
            "Saved",
            "No data returned",
            "Waiting",
            "Unchecked",
            "Error",
            "Selected date",
            "Last saved",
        ),
        rows,
    )
    warning_view = f'<p class="muted">{text(warnings)}</p>' if warnings else ""
    expanded = " open" if pending or warnings else ""
    return f"""<section class="panel" id="health-sync"><h2>Health sync status</h2>
<p role="status">{text(message)}</p>{warning_view}
<details{expanded}><summary>Data coverage by dataset</summary>{coverage}</details></section>"""


def health_overview(config: Config, end: date, days: int, csrf: str, metric: str = "") -> str:
    zone = ZoneInfo(config.timezone)
    now = utcnow()
    today = now.astimezone(zone).date()
    start = previous_date(end, days - 1)
    cache: Cache = {}
    summary: dict[str, Any] = {}
    backoff = ""
    ready = False
    latest_weight = None
    sessions: list[sqlite3.Row] = []
    if (config.data / "analyzer.sqlite3").is_file():
        with open_store(config.data) as store:
            ready = store.meta("initialized") is not None
            cache = read_health_cache(store, config.timezone, start, end)
            if metric in ("", "weight_kg"):
                latest_weight = store.latest_weight(config.timezone, end.isoformat())
            summary = json.loads(store.meta("health_sync_result") or "{}")
            backoff = retry_time(store.garmin_retry_at(), zone)
            if metric:
                sessions = store.activities_between(
                    datetime.combine(end, time.min, zone).timestamp(),
                    datetime.combine(end + timedelta(days=1), time.min, zone).timestamp(),
                )

    history: dict[date, dict[str, Any]] = {day: {} for day in calendar_days(start, end)}
    for (day, _dataset), (_, recorded) in cache.items():
        if recorded:
            history[day].update(recorded["values"])
    values = history[end]
    definitions = metric_definitions(tuple(DATASETS))
    try:
        request_id = health_request_path(config.data, end, days).stat().st_mtime_ns
    except FileNotFoundError:
        request_id = None
    pending = request_id is not None
    if (
        summary.get("date") != end.isoformat()
        or summary.get("days") != days
        or (pending and summary.get("request_id") != request_id)
    ):
        summary = {}
    status = (
        health_sync_panel(cache, start, end, now, zone, pending, summary, backoff) if ready else ""
    )

    weight = ""
    if metric in ("", "weight_kg"):
        weight_link = text(health_url(end, days, "weight_kg"))
        heading = "Latest saved weigh-in"
        if not metric:
            heading = f'<a href="{weight_link}">{heading}</a>'
        if latest_weight is not None:
            reading_data = json.loads(latest_weight["payload"])
            weigh_in = reading_data["values"]
            reading = health_value(weigh_in["weight_kg"], "kg")
            measured_day = date.fromisoformat(latest_weight["day"])
            reading_url = text(health_url(measured_day, days, "weight_kg"))
            weight_note = (
                "No weigh-in is saved for the selected date." if measured_day != end else ""
            )
            composition = "".join(
                f'<div><dt><a href="{text(health_url(measured_day, days, key))}">{label}</a></dt>'
                f"<dd>{health_value(weigh_in[key], definitions[key]['unit'])}"
                f'<span class="muted summary-note">{text(clock_time(weigh_in_time(reading_data, key), zone))}</span></dd></div>'
                for key, label in WEIGH_IN_LABELS.items()
                if key != "weight_kg" and key in weigh_in
            )
            metrics_view = f'<dl class="metrics">{composition}</dl>' if composition else ""
            weight = f'<section class="panel"><h2>{heading}</h2><p class="card-value">{reading}</p><p class="muted"><a href="{reading_url}">{measured_day.isoformat()}</a> {weight_note}</p>{metrics_view}</section>'
        else:
            weight = f'<section class="panel"><h2>{heading}</h2><p class="muted">No weigh-in is saved on or before the selected date.</p></section>'

    panels = ""
    if values:
        for title, fields in HEALTH_SECTIONS.items():
            items = "".join(
                f'<div><dt><a href="{text(health_url(end, days, key))}">{text(label)}</a></dt><dd>{health_value(values.get(key), definitions[key]["unit"])}</dd></div>'
                for key, label in fields
            )
            panels += f'<section class="panel"><h2>{text(title)}</h2><dl class="metrics">{items}</dl></section>'
    else:
        message = "No Garmin measurements are saved for this date."
        if not ready:
            message = "Health sync is available after the initial Garmin import."
        panels = f'<div class="panel empty"><p>{message}</p></div>'

    charts = ""
    has_gaps = False
    for key, label, unit, divisor in HEALTH_TRENDS:
        points = [round(row[key] / divisor, 2) if key in row else None for row in history.values()]
        if any(value is not None for value in points):
            has_gaps |= reading_gap(points)
            charts += health_chart(
                label,
                unit,
                {
                    "points": points,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "links": [health_url(day, days, key) for day in history],
                },
                health_url(end, days, key),
            )
    trends = ""
    if any(history.values()):
        rows = [
            (
                f'<a href="/health?date={day.isoformat()}&amp;days={days}">{day.isoformat()}</a>',
                *(
                    health_value(row.get(key), definitions[key]["unit"])
                    for key in (
                        "hrv_nightly_average",
                        "resting_or_min_heart_rate",
                        "sleep_duration",
                        "sleep_score",
                        "stress_average",
                        "steps",
                        *WEIGH_IN_LABELS,
                    )
                ),
            )
            for day, row in reversed(history.items())
        ]
        readings = table(
            (
                "Date",
                "HRV",
                "Resting or minimum HR",
                "Sleep",
                "Sleep score",
                "Stress",
                "Steps",
                *WEIGH_IN_LABELS.values(),
            ),
            rows,
        )
        trends = f"""<section class="panel"><h2>Trends</h2><div class="health-charts">{charts}</div>
{GAP_NOTE if has_gaps else ""}
<details{" open" if not charts else ""}><summary>Daily readings</summary>{readings}</details></section>
"""

    options = select_options(((period, f"{period} days") for period in HEALTH_WINDOWS), days)
    sync = (
        f'''<form method="post" action="/health/sync"><input type="hidden" name="csrf" value="{text(csrf)}">
<input type="hidden" name="date" value="{end.isoformat()}"><input type="hidden" name="days" value="{days}">
{'<input type="hidden" name="metric" value="' + text(metric) + '">' if metric else ""}
<button type="submit"{" disabled" if pending else ""}>Sync health</button></form>'''
        if ready
        else ""
    )
    unsupported = ", ".join(name.replace("_", " ") for name in UNSUPPORTED_METRICS)
    selected = (
        health_metric_detail(metric, end, days, zone, cache, history, sessions, definitions)
        if metric
        else ""
    )
    hidden_metric = f'<input type="hidden" name="metric" value="{text(metric)}">' if metric else ""
    content = f"{weight}{panels}{trends}"
    if metric:
        content = f"{weight}{selected}"
    back = (
        f'<a class="back" href="{text(health_url(end, days))}">All health measurements</a>'
        if metric
        else ""
    )
    return layout(
        "Health",
        f'''{back}<div class="heading"><h1>Health &amp; recovery</h1><a class="button secondary" href="{text(health_url(end, days, metric))}">Refresh</a></div>
<section class="panel"><div class="heading health-controls"><form class="controls" action="/health">
{hidden_metric}
<label>Date <input type="date" name="date" value="{end.isoformat()}" max="{today.isoformat()}" required></label>
<label>History <select name="days">{options}</select></label><button class="secondary" type="submit">View</button></form>{sync}</div></section>
{status}{content}<p class="muted">The Garmin Personal API does not expose {text(unsupported)}.</p><script src="/dashboard.js" defer></script>''',
    )


def history_panel(status: dict[str, Any], csrf: str, zone: ZoneInfo, details: str) -> str:
    if not status["initialized"]:
        return ""
    waiting = status["requests"]["history"]
    last = status["history_request_result"]
    note = ""
    if waiting:
        note = f"Waiting to import {max(waiting)} days of history."
    if last is not None:
        when = clock_time(last["at"], zone)
        unit = "activity" if last["added"] == 1 else "activities"
        outcome = (
            f"Import error {last['error']}"
            if last["error"]
            else f"{last['added']} {unit} added from {last['days']} days"
        )
        note = f"{note} {outcome} · {when}".strip()
    options = select_options(((days, f"{days} days") for days in HISTORY_WINDOWS), 90)
    return f'''<section class="panel" id="garmin-imports"><h2>Garmin imports</h2><div class="import-tools">
<div><h3>Import history</h3><form class="controls" method="post" action="/history">
<input type="hidden" name="csrf" value="{text(csrf)}"><label>Period <select name="days">{options}</select></label>
<button type="submit">Import activities</button></form>
<p class="muted">Add activity summaries from the selected period.</p><p class="muted" role="status">{text(note)}</p></div>
<div><h3>Activity details</h3>{details or '<p class="muted">No historical summaries are waiting for a detail request.</p>'}</div>
</div></section>'''


def run_quality(run: sqlite3.Row) -> str:
    if run["completed"] is None:
        return "Details queued" if run["exported"] else "Import queued"
    if not run["exported"]:
        return "Publishing report"
    if run["summary_only"]:
        return "Summary only"
    return "Partial data" if run["partial"] else "Full report"


def latest_panel(run: sqlite3.Row | None, status: dict[str, Any], csrf: str, zone: ZoneInfo) -> str:
    latest = '<p class="muted">No activities found yet.</p>'
    if run is not None:
        metrics = json.loads(run["metrics"])
        started = datetime.fromtimestamp(run["started"], UTC).isoformat()
        name = text(RUN_NAMES.get(run["kind"], "Run"))
        latest = f"""<div class="latest-run"><a class="run-link" href="/runs/{run["id"]}">{name}</a>
<p class="muted">{text(clock_time(started, zone))} · {text(run_quality(run))}</p>
<dl class="metrics"><div><dt>Distance</dt><dd>{distance(metrics.get("distance_m"))}</dd></div>
<div><dt>Timer</dt><dd>{duration(metrics.get("timer_s"))}</dd></div>
<div><dt>Average pace</dt><dd>{per_km(pace(metrics.get("speed_mps")))}</dd></div></dl></div>"""
    action = ""
    if status["initialized"]:
        busy = status["requests"]["sync"]
        action = f'''<form method="post" action="/sync"><input type="hidden" name="csrf" value="{text(csrf)}">
<button type="submit"{" disabled" if busy else ""}>Sync now</button></form>'''
    result = status["sync_request_result"]
    notes = []
    if status["requests"]["sync"]:
        notes.append("Garmin sync pending.")
    if result:
        when = clock_time(result["at"], zone)
        notes.append(
            f"Sync error {result['error']} · {when}"
            if result["error"]
            else f"Garmin checked {when}."
        )
    if status["garmin_retry_at"] and parse_time(status["garmin_retry_at"]) > utcnow():
        notes.append(f"Garmin requests resume after {clock_time(status['garmin_retry_at'], zone)}.")
    note = (
        f'<p class="muted sync-result" role="status">{text(" ".join(notes))}</p>' if notes else ""
    )
    return f'<section class="panel latest"><div class="heading"><h2>Latest run</h2>{action}</div>{latest}{note}</section>'


def activity_link(row: sqlite3.Row, label: str) -> str:
    section = "runs" if row["is_run"] else "activities"
    return f'<a href="/{section}/{row["id"]}">{text(label)}</a>'


def training_totals(group: list[dict[str, Any]]) -> tuple[str, str, str]:
    distances = [row["distance_m"] for row in group if "distance_m" in row]
    timers = [row["timer_s"] for row in group if "timer_s" in row]
    load = load_total(row.get("activity_training_load") for row in group)
    return (
        distance(sum(distances) if distances else None),
        duration(sum(timers) if timers else None),
        f"{load.points:,.1f} pts · {load.scored} of {load.activities} scored"
        if load.points is not None
        else "—",
    )


def run_scores(rows: list[sqlite3.Row]) -> list[RunScore]:
    return [
        (row["started"], row["activity_training_load"])
        for row in rows
        if row["is_run"] and row["activity_training_load"] is not None
    ]


def load_difference(points: float, reference: float) -> str:
    if points == reference:
        return "matches your typical load"
    direction = "above" if points > reference else "below"
    difference = abs(points - reference)
    if reference == 0:
        return f"{difference:,.1f} points {direction} your typical load"
    percentage = 100 * difference / reference
    return f"{percentage:.1f}% {direction} your typical load"


def run_load_reading(
    value: float | None, started: float, history: list[RunScore], *, detail: bool = False
) -> str:
    if value is None:
        return "—"
    load = health_value(value, "points")
    comparison = compare_run_load(value, started, history)
    if comparison.typical is None:
        note = f"{comparison.count} prior scored runs in 90 days. At least {MIN_RUN_SCORES} are needed for a rating."
    else:
        load += f' <span class="load-level">{text(comparison.level)}</span>'
        note = (
            f"{load_difference(value, comparison.typical).capitalize()} of "
            f"{comparison.typical:,.1f} points across {comparison.count} prior scored runs in 90 days."
        )
    return f'{load}<span class="muted summary-note">{text(note)}</span>' if detail else load


def training_load_panel(
    period: str,
    selected: LoadWindow,
    previous: list[LoadWindow],
    rows: list[sqlite3.Row],
    history_start: float | None,
    ongoing: bool,
) -> str:
    def total(window: LoadWindow) -> LoadTotal:
        start, end = window.start.timestamp(), window.end.timestamp()
        return load_total(
            row["activity_training_load"] for row in rows if start <= row["started"] < end
        )

    def eligible(window: LoadWindow, load: LoadTotal) -> bool:
        return (
            window.matches_elapsed
            and history_start is not None
            and window.start.date()
            >= datetime.fromtimestamp(history_start, window.start.tzinfo).date()
            and load.complete
        )

    current = total(selected)
    past = [(window, total(window)) for window in previous]
    reference = [
        load.points for window, load in past if eligible(window, load) and load.points is not None
    ]
    heading = "Training load comparison"
    if current.points is None:
        summary = "No load scores are saved for the selected period."
    elif not current.complete:
        summary = (
            "Some activities have no score. The total below includes the scores Garmin supplied."
        )
    elif len(reference) < 2:
        summary = "At least two comparable periods with full scores are needed for a typical load."
    else:
        typical = median(reference)
        summary = f"{load_difference(current.points, typical).capitalize()} of {typical:,.1f} points across {len(reference)} prior periods."
    time_note = (
        f"Earlier periods use the same elapsed calendar days and local cutoff time ({selected.end:%H:%M})."
        if ongoing
        else "Completed periods use their full calendar totals."
    )
    maximum = max((load.points or 0 for _, load in [(selected, current), *past]), default=0) or 1
    history = []
    for window, load in [(selected, current), *past]:
        day = window.start.date()
        name = day.strftime("%B %Y") if period == "month" else day.isoformat()
        current_row = window is selected
        label = (
            f"<strong>{text(name)} · Selected</strong>"
            if current_row
            else (f'<a href="{text(summary_url(period, day))}">{text(name)}</a>')
        )
        coverage = (
            f"{load.scored} of {load.activities} scored"
            if load.activities
            else "No stored activities"
        )
        result = "—"
        if load.points is not None:
            amount = f"{load.points:,.1f} points"
            title = text(f"{name} · {amount} · {coverage}")
            result = f'<meter min="0" max="{maximum}" value="{load.points}" title="{title}" aria-label="{title}"></meter> {amount}'
        basis = (
            "Selected period"
            if current_row
            else "Comparable"
            if eligible(window, load)
            else "Limited coverage"
        )
        if not window.matches_elapsed:
            basis = "Shorter period"
        history.append((label, result, text(coverage), text(basis)))
    content = table(("Period", "Recorded load", "Coverage", "Comparison"), history)
    return f"""<section class="panel load-comparison"><h2>{heading}</h2><p>{text(summary)}</p>
<p class="muted chart-note">Load is the sum of available Garmin activity scores. {text(time_note)}</p>
{content}</section>"""


def activity_zones(row: sqlite3.Row) -> dict[str, Any] | None:
    if not row["zones"]:
        return None
    result = json.loads(row["zones"])
    return result if result["seconds"] and sum(result["seconds"]) > 0 else None


def summary_window(period: str, value: str, today: date) -> tuple[date, date]:
    selected = date.fromisoformat(value)
    if value != selected.isoformat() or selected > today or period not in SUMMARY_PERIODS:
        raise ValueError("invalid_summary_window")
    if period == "month":
        start = selected.replace(day=1)
        return start, (start + timedelta(days=32)).replace(day=1)
    if period == "week":
        start = selected - timedelta(days=selected.weekday())
        return start, start + timedelta(days=7)
    return selected, selected + timedelta(days=1)


def summary_url(period: str, day: date) -> str:
    return f"/summary?period={period}&date={day.isoformat()}"


def weekly_overview(store: Store, zone: ZoneInfo) -> str:
    now = utcnow()
    today = now.astimezone(zone).date()
    week = today - timedelta(days=today.weekday())
    first = week - timedelta(weeks=7)
    start = datetime.combine(first, time.min, zone)
    groups: list[list[sqlite3.Row]] = [[] for _ in range(8)]
    for row in store.activities_between(start.timestamp(), now.timestamp()):
        day = datetime.fromtimestamp(row["started"], zone).date()
        groups[(day - first).days // 7].append(row)
    rows = []
    for index, group in reversed(list(enumerate(groups))):
        monday = first + timedelta(weeks=index)
        runs = [
            json.loads(row["metrics"] or "{}")
            for row in group
            if row["is_run"] and row["report_ready"]
        ]
        run_distance, run_time, _ = training_totals(runs)
        _, _, load = training_totals([json.loads(row["metrics"] or "{}") for row in group])
        analyses = [zones for row in group if (zones := activity_zones(row)) is not None]
        coverage = (
            f"{duration(sum(sum(zone['seconds']) for zone in analyses))} ({len(analyses)}/{len(group)})"
            if analyses
            else "—"
        )
        label = monday.strftime("%d %b %Y") + (" · This week" if monday == week else "")
        rows.append(
            (
                f'<a href="/weeks/{monday.isoformat()}">{text(label)}</a>',
                str(len(runs)),
                run_distance,
                run_time,
                load,
                coverage,
            )
        )
    return f"""<section class="panel"><h2>Weekly training</h2>
{table(("Week of", "Runs", "Run distance", "Run timer", "Training load", "Zone time (coverage)"), rows)}
<p class="muted">Select a week to see the time in each heart rate zone.</p></section>"""


def zone_meter(label: str, seconds: float, total: float) -> str:
    share = 100 * seconds / total
    description = text(f"{label} · {duration(seconds)} · {share:.1f}% of recorded time")
    return f'<meter min="0" max="100" value="{share:.2f}" aria-label="{description}" title="{description}"></meter> {share:.0f}%'


def zone_summary(
    activities: list[sqlite3.Row],
    pending: int,
    csrf: str,
    period: str,
    start: date,
    backoff: str,
    initialized: bool,
) -> str:
    groups: dict[tuple[str, tuple[int, ...]], list[float]] = {}
    total = [0.0] * len(ZONE_LABELS)
    covered = 0
    for row in activities:
        if (result := activity_zones(row)) is None:
            continue
        covered += 1
        key = (result["sport"], tuple(result["floors"]))
        group = groups.setdefault(key, [0.0] * len(ZONE_LABELS))
        for index, seconds in enumerate(result["seconds"]):
            group[index] += seconds
            total[index] += seconds
    action = ""
    if initialized and not pending and covered < len(activities):
        action = f'''<form method="post" action="/summary/zones"><input type="hidden" name="csrf" value="{text(csrf)}">
<input type="hidden" name="period" value="{period}"><input type="hidden" name="date" value="{start.isoformat()}">
<button type="submit">Fetch zone time</button></form>'''
    status = f"{covered} of {len(activities)} activities with measured zone time · {duration(sum(total) if covered else None)} recorded."
    if pending:
        status += f" {pending} queued. Refresh this page to check progress."
        if backoff:
            status += f" Garmin requests resume after {backoff}."
    rows = (
        [
            (
                label,
                duration(seconds),
                zone_meter(label, seconds, sum(total)),
            )
            for label, seconds in zip(ZONE_LABELS, total)
        ]
        if covered
        else []
    )
    breakdown = (
        '<p class="muted">A Garmin zone profile and an activity recording with heart rate are required.</p>'
        if activities
        else ""
    )
    if covered:
        profiles = [
            (
                text(sport.title()),
                text(" / ".join(map(str, floors))),
                *(duration(seconds) for seconds in times),
            )
            for (sport, floors), times in sorted(groups.items())
        ]
        breakdown = f"""{table(("Zone", "Recorded time", "Share"), rows)}
<details><summary>By Garmin zone profile</summary>{table(("Profile", "Zone floors (bpm)", "Below Z1", "Z1", "Z2", "Z3", "Z4", "Z5"), profiles)}</details>
<p class="muted">Combined times use the zone number from each activity's saved profile.</p>"""
    return f'<section class="panel" id="zone-time"><div class="heading"><h2>Heart rate zone time</h2>{action}</div><p class="muted" role="status">{text(status)}</p>{breakdown}</section>'


def summary_health(
    cache: Cache,
    period: str,
    start: date,
    end: date,
    csrf: str,
    initialized: bool,
    pending: bool,
    backoff: str,
    sync_result: dict[str, Any] | None,
) -> str:
    daily: dict[date, dict[str, Any]] = {}
    for (day, _), (_, saved) in sorted(cache.items()):
        if saved:
            daily.setdefault(day, {}).update(saved["values"])
    definitions = metric_definitions(tuple(DATASETS))
    featured = (
        "hrv_nightly_average",
        "resting_heart_rate",
        "resting_or_min_heart_rate",
        "sleep_duration",
        "sleep_score",
        "body_battery_latest",
        "stress_average",
        "steps",
        "respiration_average",
        "spo2_average",
        *WEIGH_IN_METRICS,
        "vo2_max_generic",
    )
    items = []
    details = []
    for key in (*featured, *(key for key in definitions if key not in featured)):
        measured = [(day, values[key]) for day, values in daily.items() if key in values]
        if not measured:
            continue
        unit = definitions[key]["unit"]
        label = HEALTH_LABELS.get(key, key.replace("_", " ").capitalize())
        if key == "body_battery_latest":
            label = "Body Battery (daily latest)" if period != "day" else "Latest Body Battery"
        basis = "Recorded"
        last, latest = measured[-1]
        if period == "day":
            value = latest
        elif (
            key in WEIGH_IN_METRICS
            or key.startswith(("vo2_max_", "hrv_baseline_"))
            or unit == "category"
        ):
            value = latest
            basis = "Latest"
        elif key in {
            "steps",
            "step_distance",
            "moderate_intensity",
            "vigorous_intensity",
            "active_energy",
        }:
            value = sum(value for _, value in measured)
            basis = "Total"
        else:
            value = mean(value for _, value in measured)
            basis = "Average"
        formatted = health_value(value, unit)
        details.append((text(label), text(basis), formatted, str(len(measured)), last.isoformat()))
        if key not in featured:
            continue
        label = f"{basis} {label}" if basis != "Recorded" else label
        note = f"{len(measured)} measured days" if period != "day" else ""
        if basis == "Latest":
            note = f"{last.isoformat()} · {note}"
        note_html = f'<span class="muted summary-note">{text(note)}</span>' if note else ""
        items.append(f"<div><dt>{text(label)}</dt><dd>{formatted}{note_html}</dd></div>")
    content = f'<dl class="metrics">{"".join(items)}</dl>' if items else ""
    if details:
        content += f'<details class="summary-details"><summary>All health measurements</summary>{table(("Measurement", "Statistic", "Value", "Measured days", "Latest day"), details)}</details>'
    else:
        content = '<p class="muted">No health measurements are saved for this period.</p>'
    action = ""
    if initialized:
        action = f'''<form method="post" action="/summary/health"><input type="hidden" name="csrf" value="{text(csrf)}">
<input type="hidden" name="period" value="{period}"><input type="hidden" name="date" value="{start.isoformat()}">
<button type="submit"{" disabled" if pending else ""}>Sync health</button></form>'''
    status = "Health sync queued. Refresh this page to check progress." if pending else ""
    if pending and backoff:
        status += f" Garmin requests resume after {backoff}."
    if (
        sync_result
        and sync_result["date"] == end.isoformat()
        and sync_result["days"] == (end - start).days + 1
        and sync_result["warnings"]
    ):
        status += " Garmin sync returned " + ", ".join(sync_result["warnings"]) + "."
    status_view = f'<p class="muted" role="status">{text(status.strip())}</p>' if status else ""
    return f"""<section class="panel" id="period-health"><div class="heading"><h2>Health and recovery</h2>
<div class="summary-actions"><a href="/health?date={end.isoformat()}">Health details</a>{action}</div></div>{status_view}{content}</section>"""


def planned_workouts(report: dict[str, Any]) -> str:
    status = report["status"]
    notes = []
    if status == "unavailable":
        details = ", ".join(report["warnings"])
        notes.append(f"The Garmin calendar could not be read{f' ({details})' if details else ''}.")
    elif status == "stale":
        notes.append("The latest refresh failed. Showing the previous calendar snapshot.")
    if report["fetched_at"] and status in {"available", "stale"}:
        checked = clock_time(report["fetched_at"], ZoneInfo(report["timezone"]))
        notes.append(f"Calendar checked {checked}.")
    rows = [(text(entry["date"]), text(entry["title"])) for entry in report["entries"]]
    if not rows and status in {"available", "stale"}:
        notes.append("No entries were published for this period.")
    note = f'<p class="muted">{text(" ".join(notes))}</p>' if notes else ""
    dates = f"{report['start_date']} to {report['end_date']}"
    entries = table(("Date", "Workout or event"), rows) if rows else ""
    return f'<section class="panel"><h2>Upcoming Garmin workouts</h2><p class="muted">{text(dates)}</p>{entries}{note}</section>'


def period_detail(
    period: str,
    start: date,
    end: date,
    selected: date,
    today: date,
    activities: list[sqlite3.Row],
    zone: ZoneInfo,
    cache: Cache,
    csrf: str,
    pending: int,
    backoff: str,
    initialized: bool,
    health_pending: bool,
    sync_result: dict[str, Any] | None,
    weeks: str,
    planned: str,
    load_history: list[RunScore],
    load_view: str,
) -> str:
    groups: dict[str, list[dict[str, Any]]] = {}
    sessions = []
    by_day: dict[date, list[dict[str, Any]]] = {}
    running_metrics = []
    for row in activities:
        metrics = json.loads(row["metrics"] or "{}")
        name = activity_name(row["kind"])
        category = zone_sport(row["kind"], bool(row["is_run"]))
        sport = name if category == "DEFAULT" else category.title()
        groups.setdefault(sport, []).append(metrics)
        if row["is_run"]:
            running_metrics.append(metrics)
        when = datetime.fromtimestamp(row["started"], zone)
        by_day.setdefault(when.date(), []).append(metrics)
        load = metrics.get("activity_training_load")
        sessions.append(
            (
                activity_link(row, name),
                text(clock_time(when.isoformat(), zone)),
                distance(metrics.get("distance_m")),
                duration(metrics.get("timer_s")),
                run_load_reading(load, row["started"], load_history)
                if row["is_run"]
                else health_value(load, "points"),
            )
        )
    sports = [
        (text(sport), str(len(group)), *training_totals(group))
        for sport, group in sorted(groups.items())
    ]
    summary = table(("Sport", "Activities", "Distance", "Timer", "Training load"), sports)
    details = table(("Activity", "Started", "Distance", "Timer", "Training load"), sessions)
    all_metrics = [metrics for group in groups.values() for metrics in group]
    _, total_time, load = training_totals(all_metrics)
    running_distance, _, _ = training_totals(running_metrics)
    elevation = [
        metrics["elevation_gain_m"] for metrics in all_metrics if "elevation_gain_m" in metrics
    ]
    headline = (
        ("Activities", len(activities)),
        ("Run distance", running_distance),
        ("Training time", total_time),
        ("Elevation gain", measure(sum(elevation) if elevation else None, "m")),
        ("Training load", load),
    )
    totals = "".join(
        f"<div><dt>{text(label)}</dt><dd>{text(value)}</dd></div>" for label, value in headline
    )
    activity_totals = (
        f'<section class="panel"><h2>Training totals</h2><dl class="metrics">{totals}</dl></section>'
        if sessions
        else '<p class="panel empty">No stored activities for this period.</p>'
    )
    by_sport = f'<section class="panel"><h2>By sport</h2>{summary}</section>' if sessions else ""
    activity_details = (
        f'<section class="panel"><h2>Activities</h2>{details}</section>' if sessions else ""
    )
    by_date = ""
    if period != "day":
        daily = []
        for day in calendar_days(start, min(today, end - timedelta(days=1))):
            metrics = by_day.get(day, [])
            daily.append(
                (
                    f'<a href="{text(summary_url("day", day))}">{day.isoformat()}</a>',
                    str(len(metrics)),
                    *training_totals(metrics),
                )
            )
        by_date = f'<details class="panel"><summary>Daily training totals</summary>{table(("Date", "Activities", "Distance", "Timer", "Training load"), daily)}</details>'
    period_label = {
        "day": f"Day of {start.isoformat()}",
        "week": f"Week of {start.isoformat()}",
        "month": start.strftime("%B %Y"),
    }[period]
    tabs = "".join(
        f'<a href="{text(summary_url(item, selected))}"{' aria-current="page"' if item == period else ""}>{item.title()}</a>'
        for item in SUMMARY_PERIODS
    )
    latest = min(today, end - timedelta(days=1))
    next_link = f'<a href="{text(summary_url(period, end))}">Next</a>' if end <= today else ""
    controls = f'''<section class="panel"><div class="heading"><nav aria-label="Period">{tabs}</nav>
<form class="controls" action="/summary"><input type="hidden" name="period" value="{period}">
<label>Date <input type="date" name="date" value="{selected.isoformat()}" max="{today.isoformat()}" required></label>
<button class="secondary" type="submit">View</button></form></div>
<nav class="pagination" aria-label="Summary periods"><a href="{text(summary_url(period, previous_date(start, 1)))}">Previous</a>{next_link}</nav></section>'''
    return layout(
        "Training summary",
        f'<h1 class="heading">{text(period_label)}</h1>{controls}{activity_totals}{load_view}{by_sport}{planned}'
        f"{zone_summary(activities, pending, csrf, period, start, backoff, initialized)}"
        f"{summary_health(cache, period, start, latest, csrf, initialized, health_pending, backoff, sync_result)}"
        f"{by_date}{activity_details}{weeks}",
    )


def similar_runs(payload: dict[str, Any], entries: list[sqlite3.Row], zone: ZoneInfo) -> str:
    target = {
        key: item["value"] for key, item in payload["metrics"].items() if item["value"] is not None
    }
    match_rows = []
    for row in reversed(entries):
        if not row["is_run"] or not row["report_ready"] or row["kind"] != payload["activity_type"]:
            continue
        metrics = json.loads(row["metrics"] or "{}")
        previous_pace = comparable_pace(target, metrics)
        if previous_pace is None:
            continue
        when = datetime.fromtimestamp(row["started"], zone)
        match_rows.append(
            (
                activity_link(row, clock_time(when.isoformat(), zone)),
                distance(metrics.get("distance_m")),
                per_km(previous_pace),
                measure(metrics.get("heart_rate_bpm"), "bpm"),
                measure(metrics.get("elevation_gain_m"), "m"),
                f'<a href="/health?date={when.date().isoformat()}">Health</a>',
            )
        )
    current = f'<p class="muted">This run {per_km(payload["average_pace_s_per_km"]["value"])} · {measure(target.get("heart_rate_bpm"), "bpm")}</p>'
    content = (
        table(
            ("Run date", "Distance", "Pace", "Avg. heart rate", "Elevation gain", "Recovery"),
            match_rows,
        )
        if match_rows
        else '<p class="muted">No matching runs in the previous 42 days.</p>'
    )
    return f'<section class="panel" id="similar-runs"><h2>Similar runs</h2>{current}{content}<p class="muted">Matches use the same Garmin run type, distance within 20%, and average heart rate within 10 bpm.</p></section>'


def activity_name(kind: str) -> str:
    return RUN_NAMES.get(kind, kind.replace("_", " ").capitalize())


def planned_duration(step: dict[str, Any]) -> str:
    value = step["duration"]
    match step["duration_type"]:
        case "TIME":
            return duration(value)
        case "DISTANCE":
            return measure(value, "m")
        case "REPS":
            return health_value(value, "reps")
        case "REPEAT_UNTIL_STEPS_CMPLT" if value is not None and step["target"] is not None:
            return f"Repeat from step {int(value) + 1} × {int(step['target'])}"
        case _:
            return "—"


def planned_target(step: dict[str, Any], running: bool) -> str:
    low, high = step["low"], step["high"]
    target = step["target"]
    label = step["target_type"]
    if not label or label == "OPEN" or step["duration_type"] == "REPEAT_UNTIL_STEPS_CMPLT":
        return "—"
    if target:
        return f"{text(label.replace('_', ' ').title())} zone {int(target)}"
    if label == "SPEED" and low is not None and high is not None and 0.1 <= low <= high <= 20:
        if running:
            return f"{duration(1000 / high)} – {duration(1000 / low)} /km"
        return f"{low * 3.6:.1f} – {high * 3.6:.1f} km/h"
    return text(label.replace("_", " ").title())


def training_panel(
    activity_id: int,
    report: dict[str, Any] | None,
    pending: bool,
    csrf: str,
    zone: ZoneInfo,
    *,
    running: bool,
    retry_at: float = 0,
) -> str:
    base = "runs" if running else "activities"
    action = f'''<form method="post" action="/{base}/{activity_id}/analysis">
<input type="hidden" name="csrf" value="{text(csrf)}"><button type="submit"{" disabled" if pending else ""}>Fetch training analysis</button></form>'''
    header = f'<div class="heading"><h2>Training analysis</h2>{action}</div>'
    if pending:
        header += '<p class="muted" role="status">Analysis queued. Refresh this page to check progress.</p>'
        if retry := retry_time(retry_at, zone):
            header += f'<p class="muted">Garmin requests resume after {text(retry)}.</p>'
    if not report:
        return f'<section class="panel" id="training-analysis">{header}<p class="muted">Fetch time in Garmin heart rate zones and any associated workout steps.</p></section>'
    body = f'<p class="muted">Checked {text(clock_time(report["checked_at"], zone))}.</p>'
    zones = report["zones"]
    if zones and zones["seconds"] is not None and sum(zones["seconds"]) > 0:
        floors, seconds = zones["floors"], zones["seconds"]
        total = sum(seconds)
        labels = [
            f"Below {floors[0]} bpm",
            *(f"{lo}–{hi - 1} bpm" for lo, hi in itertools.pairwise(floors)),
            f"{floors[-1]} bpm and above",
        ]
        rows = [
            (
                "Below zone 1" if index == 0 else f"Zone {index}",
                text(label),
                duration(seconds[index]),
                zone_meter(
                    "Below zone 1" if index == 0 else f"Zone {index}", seconds[index], total
                ),
            )
            for index, label in enumerate(labels)
        ]
        as_of = clock_time(datetime.fromtimestamp(zones["fetched"], UTC).isoformat(), zone)
        body += f'<h3>Heart rate zones</h3><p class="muted">Current {text(zones["sport"].lower())} settings checked {text(as_of)}. Heart rate covers {duration(total)} of {duration(zones["timer_s"])} timer time.</p>'
        body += table(("Zone", "Range", "Recorded time", "Share of recorded time"), rows)
    else:
        body += '<h3>Heart rate zones</h3><p class="muted">Garmin zone settings or usable heart rate samples are unavailable.</p>'
    body += "<h3>Workout steps and recorded laps</h3>"
    if not report["workouts"]:
        body += '<p class="muted">Garmin returned no associated workout steps.</p>'
    for workout in report["workouts"]:
        steps = workout["steps"]
        plan = {step["index"]: step for step in steps}
        rows = [
            (
                str(step["index"] + 1),
                text(step["intensity"].title()) if step["intensity"] else "—",
                planned_duration(step),
                planned_target(step, running),
            )
            for step in steps
        ]
        body += table(("Step", "Effort", "Planned duration", "Target"), rows)
        if report["matched_laps"]:
            actual = []
            for lap in report["matched_laps"]:
                step = plan[lap["step"]]
                pace_or_speed = (
                    per_km(lap["pace_s_per_km"])
                    if running
                    else (
                        measure(lap["speed_mps"] * 3.6, "km/h", 1)
                        if lap["speed_mps"] is not None
                        else "—"
                    )
                )
                actual.append(
                    (
                        str(lap["lap"]),
                        str(lap["step"] + 1),
                        planned_duration(step),
                        planned_target(step, running),
                        duration(lap["timer_s"]),
                        distance(lap["distance_m"]),
                        pace_or_speed,
                        measure(lap["heart_rate_bpm"], "bpm"),
                        measure(lap["power_w"], "W"),
                    )
                )
            body += table(
                (
                    "FIT lap",
                    "Workout step",
                    "Planned duration",
                    "Target",
                    "Actual timer",
                    "Distance",
                    "Actual pace" if running else "Actual speed",
                    "Avg. heart rate",
                    "Avg. power",
                ),
                actual,
            )
        else:
            body += '<p class="muted">The FIT laps could not be linked to these workout steps.</p>'
    if report["errors"]:
        body += (
            '<p class="muted">Import diagnostics '
            + text(", ".join(f"{key} {code}" for key, code in report["errors"].items()))
            + ".</p>"
        )
    return f'<section class="panel" id="training-analysis">{header}{body}</section>'


def activity_detail(
    activity: sqlite3.Row, zone: ZoneInfo, import_status: str, training: str = ""
) -> str:
    activity_id = activity["id"]
    title = activity_name(activity["kind"])
    start = datetime.fromtimestamp(activity["started"], UTC).isoformat()
    report = json.loads(activity["payload"]) if activity["payload"] else None
    metrics = (
        {**json.loads(activity["metrics"]), **report["metrics"]}
        if report
        else json.loads(activity["metrics"])
    )
    fields = (
        ("Distance", "distance_m", distance),
        ("Timer time", "timer_s", duration),
        ("Moving time", "moving_s", duration),
        ("Elapsed time", "elapsed_s", duration),
        ("Average heart rate", "heart_rate_bpm", lambda n: measure(n, "bpm")),
        ("Maximum heart rate", "max_heart_rate_bpm", lambda n: measure(n, "bpm")),
        ("Average power", "power_w", lambda n: measure(n, "W")),
        ("Maximum power", "max_power_w", lambda n: measure(n, "W")),
        ("Elevation gain", "elevation_gain_m", lambda n: measure(n, "m")),
        ("Elevation loss", "elevation_loss_m", lambda n: measure(n, "m")),
        ("Stroke rate", "stroke_rate_spm", lambda n: measure(n, "spm")),
        ("Training load", "activity_training_load", lambda n: health_value(n, "points")),
    )
    summary = "".join(
        f"<div><dt>{text(label)}</dt><dd>{formatter(metrics[key])}</dd></div>"
        for label, key, formatter in fields
        if key in metrics
    )
    measurements = (
        f'<dl class="metrics">{summary}</dl>'
        if summary
        else '<p class="muted">No measurements available.</p>'
    )
    recordings = ""
    if report:
        recordings = (
            timeline(report, start, zone, running=False)
            + lap_panel(report)
            + recording_table(report, running=False)
        )
        if "no_fit_records" in report["warnings"]:
            recordings = (
                '<p class="message">The FIT file contains no usable laps or recording samples.</p>'
                + recordings
            )
    return layout(
        title,
        f"""<a class="back" href="/">All activities</a><div class="heading"><div><h1>{text(title)}</h1>
<p class="muted">{text(clock_time(start, zone))} · Activity {activity_id}</p></div>
<div class="form-actions"><a class="button secondary" href="/activities/{activity_id}">Refresh</a>
<a class="button secondary" href="/health?date={parse_time(start).astimezone(zone).date().isoformat()}">Health on this day</a></div></div>{import_status}
<section class="panel"><h2>Measurements</h2>{measurements}</section>{training}{recordings}""",
    )


def timeline(payload: dict[str, Any], start: str, zone: ZoneInfo, *, running: bool = True) -> str:
    series = payload["time_series"]
    points = []
    for row in series["bins"]:
        values = row["values"]
        points.append(
            [
                row["offset_s"],
                pace(values.get("speed_mps")) if running else None,
                values.get("heart_rate_bpm"),
                values.get("power_w"),
            ]
        )
    tracks = ((1, "Pace", "min/km"), (2, "Heart rate", "bpm"), (3, "Power", "W"))
    plots = "".join(
        f'<div class="chart"><h3>{label} <span class="muted">{unit}</span></h3><div class="chart-frame">'
        f'<canvas data-track="{index}" tabindex="0" aria-label="{label} over time, use arrow keys to explore"></canvas>'
        '<output class="chart-tooltip" aria-hidden="true" hidden></output></div></div>'
        for index, label, unit in tracks
        if any(point[index] is not None for point in points)
    )
    if not plots:
        return ""
    data = text(
        compact(
            {
                "interval": series["bin_s"],
                "start": start,
                "timezone": zone.key,
                "points": points,
                "laps": [lap["offset_s"] for lap in payload["laps"]],
            }
        )
    )
    lap_note = " Dashed lines mark lap starts." if payload["laps"] else ""
    title = "Run timeline" if running else "Activity timeline"
    return f'''<section class="panel timeline" data-timeline="{data}" hidden>
<h2>{title}</h2><p class="muted">{series["bin_s"]}-second recording bins.{lap_note}</p>
<output class="timeline-value" aria-live="polite">Point at a chart, tap it or use the arrow keys to inspect a sample.</output>
{plots}</section><script src="/dashboard.js" defer></script>'''


def import_panel(
    run: sqlite3.Row,
    zone: ZoneInfo,
    csrf: str,
    *,
    requested: bool,
    garmin_retry_at: float,
    listing_error: str | None,
    running: bool = True,
) -> str:
    pending = run["completed"] is None if running else run["details_retry_at"] is not None
    if running:
        status = run_quality(run)
    elif pending:
        status = "Details queued"
    elif run["payload"] is None:
        status = "Summary only"
    else:
        status = "Partial data" if run["retryable"] else "Full report"
    notes = []
    if requested:
        status = "Retry requested"
    elif pending and (not running or run["exported"]):
        notes.append("Historical details queued. The summary remains available during import.")
    if run["import_error"]:
        stage = {"fit": "FIT", "details": "Garmin details"}.get(run["import_stage"], "Import")
        notes.append(f"{stage} error {run['import_error']}.")
    if requested or pending:
        if retry := retry_time(max(run["details_retry_at"] or 0, garmin_retry_at), zone):
            notes.append(f"Next attempt after {retry}.")
        if listing_error and listing_error != run["import_error"]:
            notes.append(f"Last Garmin listing error {listing_error}.")
    action = ""
    if run["retryable"] and not requested and (running or not pending):
        path = "runs" if running else "activities"
        label = "Retry run import" if running else "Fetch activity details"
        action = f'''<form method="post" action="/{path}/{run["id"]}/retry">
<input type="hidden" name="csrf" value="{text(csrf)}"><button type="submit">{label}</button></form>'''
    return f"""<section class="panel import-state"><div class="heading"><div><h2>Import status</h2>
<p>{text(status)}</p></div>{action}</div><p class="muted">{text(" ".join(notes))}</p></section>"""


def lap_panel(payload: dict[str, Any]) -> str:
    laps = [
        (
            text(lap["index"]),
            duration(lap["offset_s"]),
            distance(lap["metrics"].get("distance_m")),
            duration(lap["metrics"].get("timer_s")),
            measure(lap["metrics"].get("heart_rate_bpm"), "bpm"),
        )
        for lap in payload["laps"]
    ]
    view = (
        table(("Lap", "Start", "Distance", "Timer", "Heart rate"), laps)
        if laps
        else '<p class="muted">No lap data.</p>'
    )
    return f'<details class="panel"><summary>Laps ({len(laps)})</summary>{view}</details>'


def recording_table(payload: dict[str, Any], *, running: bool = True) -> str:
    series = payload["time_series"]["bins"]
    fields: tuple[str, ...] = ("Offset", "Speed", "Heart rate", "Power")
    if running:
        fields += ("Cadence",)
    bins = []
    for row in series[:300]:
        values = row["values"]
        cells = (
            duration(row["offset_s"]),
            measure(values.get("speed_mps"), "m/s", 2),
            measure(values.get("heart_rate_bpm"), "bpm"),
            measure(values.get("power_w"), "W"),
        )
        bins.append(cells + (measure(values.get("cadence_spm"), "spm"),) if running else cells)
    view = table(fields, bins) if bins else '<p class="muted">No recording samples.</p>'
    if len(series) > len(bins):
        note = " Download JSON for the full series." if running else ""
        view += f'<p class="muted">Showing {len(bins)} of {len(series)} bins.{note}</p>'
    return f'<details class="panel"><summary>Time series ({len(series)} bins)</summary>{view}</details>'


def run_detail(
    payload: dict[str, Any],
    zone: ZoneInfo,
    import_status: str,
    comparisons: str = "",
    training: str = "",
    load: str = "",
) -> str:
    run_id = payload["activity_id"]
    title = RUN_NAMES.get(payload["activity_type"], "Run")
    metrics = payload["metrics"]
    speed = payload["average_pace_s_per_km"]["value"]
    specifications = (
        ("Distance", "distance_m", distance),
        ("Timer time", "timer_s", duration),
        ("Moving time", "moving_s", duration),
        ("Elapsed time", "elapsed_s", duration),
        ("Average heart rate", "heart_rate_bpm", lambda n: measure(n, "bpm")),
        ("Average power", "power_w", lambda n: measure(n, "W")),
        ("Cadence", "cadence_spm", lambda n: measure(n, "spm")),
        ("Elevation gain", "elevation_gain_m", lambda n: measure(n, "m")),
        ("Elevation loss", "elevation_loss_m", lambda n: measure(n, "m")),
        ("Step length", "step_length_m", lambda n: measure(n, "m", 2)),
        ("Ground contact", "ground_contact_ms", lambda n: measure(n, "ms")),
        ("Vertical oscillation", "vertical_oscillation_mm", lambda n: measure(n, "mm", 1)),
        ("Vertical ratio", "vertical_ratio_pct", lambda n: measure(n, "%", 1)),
        ("Aerobic training effect", "aerobic_training_effect", lambda n: measure(n, "", 1)),
        ("Anaerobic training effect", "anaerobic_training_effect", lambda n: measure(n, "", 1)),
    )
    summary = f"<div><dt>Average pace</dt><dd>{per_km(speed)}</dd></div>"
    summary += "".join(
        f"<div><dt>{text(label)}</dt><dd>{formatter(metrics[key]['value'])}</dd></div>"
        for label, key, formatter in specifications
        if key in metrics
    )
    if load:
        summary += f"<div><dt>Training load</dt><dd>{load}</dd></div>"
    notes = []
    if "bootstrap_summary" in payload["warnings"]:
        notes.append(
            "This historical run was saved as a summary. Request its import again to retrieve available laps and recording samples."
        )
    elif payload["partial"]:
        notes.append("This run has partial data.")
    notes.extend(
        text(warning.replace("_", " ").capitalize())
        for warning in payload["warnings"]
        if warning != "bootstrap_summary"
    )
    warnings = (
        f'<ul class="message">{"".join(f"<li>{note}</li>" for note in notes)}</ul>' if notes else ""
    )
    history = [
        (
            text(row["days"]),
            text(row["run_count"]),
            distance(row["distance_m"]),
            duration(row["timer_s"]),
        )
        for row in payload["history"]["windows"]
    ]
    trend = payload["trend"]
    trend_view = ""
    if trend:
        halves = [
            (
                label,
                per_km(trend[key]["pace_s_per_km"]),
                measure(trend[key]["heart_rate_bpm"], "bpm"),
            )
            for label, key in (("First half", "first_half"), ("Second half", "second_half"))
        ]
        trend_view = f'<section class="panel"><h2>Pace and heart rate</h2>{table(("Segment", "Pace", "Heart rate"), halves)}'
        trend_view += f'<p class="muted">Speed–heart rate decoupling {measure(trend["speed_hr_decoupling_pct"], "%", 1)} · Power–heart rate decoupling {measure(trend["power_hr_decoupling_pct"], "%", 1)}</p></section>'
    comparison = payload["history"]["comparison"]
    comparison_view = ""
    if comparison and comparison["sample_count"]:
        comparison_view = f'<p class="muted">{text(comparison["sample_count"])} similar runs · Median pace {per_km(comparison["median_pace_s_per_km"])} · Median heart rate {measure(comparison["median_hr_bpm"], "bpm")}</p>'
    return layout(
        title,
        f"""<a class="back" href="/">All activities</a><div class="heading"><div><h1>{text(title)}</h1>
<p class="muted">{text(clock_time(payload["start_time"], zone))} · Activity {text(run_id)}</p></div>
<div class="form-actions"><a class="button secondary" href="/runs/{run_id}">Refresh</a>
<a class="button secondary" href="/health?date={parse_time(payload["start_time"]).astimezone(zone).date().isoformat()}">Health on this day</a>
<a class="button secondary" href="/runs/{run_id}.json">Download JSON</a></div></div>{warnings}{import_status}
<section class="panel"><h2>Measurements</h2><dl class="metrics">{summary}</dl></section>
{timeline(payload, payload["start_time"], zone)}{trend_view}<section class="panel"><h2>Previous training volume</h2>{table(("Days", "Runs", "Distance", "Timer"), history)}{comparison_view}</section>
{comparisons}{training}{lap_panel(payload)}{recording_table(payload)}""",
    )


class Dashboard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], config: Config, status: Callable[[], dict[str, Any]]
    ):
        self.config = config
        self.status = status
        self.calendar = CalendarFeed(config, utcnow)
        password = config.secret("dashboard_password")
        self.auth = b"Basic " + base64.b64encode(f"analyzer:{password}".encode())
        self.csrf = secrets.token_hex(32)
        self.css = files(__package__).joinpath("dashboard.css").read_bytes()
        self.script = files(__package__).joinpath("dashboard.js").read_bytes()
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: Dashboard

    def setup(self) -> None:
        self.request.settimeout(5)
        super().setup()

    def log_message(self, format: str, *args: object) -> None:
        pass

    def reply(
        self,
        body: bytes | str,
        *,
        status: HTTPStatus = HTTPStatus.OK,
        content_type: str = "text/html; charset=utf-8",
        headers: dict[str, str] | None = None,
    ) -> None:
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response_only(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Browsers send a null Origin for form POSTs under no-referrer.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'self'; script-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        )
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def permitted(self) -> bool:
        if not HOST.fullmatch(self.headers.get("Host", "")):
            self.reply("Invalid dashboard host.", status=HTTPStatus.BAD_REQUEST)
            return False
        if not hmac.compare_digest(
            self.headers.get("Authorization", "").encode("utf-8"), self.server.auth
        ):
            self.reply(
                "Sign in as analyzer with the dashboard password.",
                status=HTTPStatus.UNAUTHORIZED,
                headers={"WWW-Authenticate": 'Basic realm="Garmin Run Analyzer", charset="UTF-8"'},
            )
            return False
        return True

    def do_GET(self) -> None:
        if not self.permitted():
            return
        if not self.path.startswith("/") or self.path.startswith("//"):
            self.not_found()
            return
        route = urlsplit(self.path)
        try:
            if route.path == "/dashboard.css":
                self.reply(self.server.css, content_type="text/css; charset=utf-8")
            elif route.path == "/dashboard.js":
                self.reply(self.server.script, content_type="text/javascript; charset=utf-8")
            elif route.path == "/health":
                query = parse_qs(route.query, keep_blank_values=True)
                config = self.server.config
                today = utcnow().astimezone(ZoneInfo(config.timezone)).date()
                try:
                    day, period = health_window(
                        query.get("date", [today.isoformat()])[0],
                        query.get("days", ["14"])[0],
                        today,
                    )
                    metric = query.get("metric", [""])[0]
                    if metric and metric not in HEALTH_LABELS:
                        raise ValueError("invalid_health_metric")
                except ValueError:
                    self.reply(
                        "Choose a valid date and history period.", status=HTTPStatus.BAD_REQUEST
                    )
                    return
                self.reply(health_overview(config, day, period, self.server.csrf, metric))
            elif match := WEEK_PATH.fullmatch(route.path):
                self.show_week(match[1])
            elif route.path == "/summary":
                query = parse_qs(route.query, keep_blank_values=True)
                today = self.summary_today()
                self.show_summary(
                    query.get("period", ["week"])[0], query.get("date", [today.isoformat()])[0]
                )
            elif route.path == "/status":
                query = parse_qs(route.query)
                feedback = ""
                if query.get("details") == ["queued"]:
                    feedback = "Details queued. Refresh to check progress."
                elif query.get("history") == ["queued"]:
                    feedback = "History import requested. Refresh to check progress."
                self.reply(
                    system_status(
                        self.server.config, self.server.status(), self.server.csrf, feedback
                    )
                )
            elif route.path == "/":
                query = parse_qs(route.query)
                page = query.get("page", ["1"])[0]
                size = query.get("size", [str(PAGE_SIZES[0])])[0]
                quality = query.get("quality", ["all"])[0]
                if (
                    not re.fullmatch(r"[1-9][0-9]{0,4}", page)
                    or int(page) > 10000
                    or size not in {str(value) for value in PAGE_SIZES}
                    or quality not in DATA_FILTERS
                ):
                    self.not_found()
                    return
                feedback = (
                    "Garmin sync requested. Refresh to check progress."
                    if query.get("sync") == ["queued"]
                    else ""
                )
                self.reply(
                    overview(
                        self.server.config,
                        self.server.status(),
                        int(page),
                        self.server.csrf,
                        feedback,
                        page_size=int(size),
                        data_quality=quality,
                    )
                )
            elif match := RUN_PATH.fullmatch(route.path):
                self.show_run(int(match[1]), download=match[2] == ".json")
            elif match := ACTIVITY_PATH.fullmatch(route.path):
                self.show_activity(int(match[1]))
            else:
                self.not_found()
        except (AppError, OSError, sqlite3.Error, ValueError) as exc:
            self.unavailable(exc)

    def show_run(self, activity_id: int, *, download: bool) -> None:
        data = self.server.config.data
        if activity_id >= 2**63 or not (data / "analyzer.sqlite3").exists():
            self.not_found()
            return
        with open_store(data) as store:
            run = store.run_state(activity_id)
            listing_error = store.meta("listing_error")
            garmin_retry_at = store.garmin_retry_at()
            analyses = (
                store.training_analysis(activity_id) if run is not None and not download else None
            )
            previous = (
                store.activities_between(run["started"] - 42 * 86400, run["started"])
                if run is not None and not download
                else []
            )
            load = (
                json.loads(run["metrics"] or "{}").get("activity_training_load")
                if run is not None and not download
                else None
            )
            scores = (
                run_scores(
                    store.training_activities(
                        run["started"] - RUN_LOAD_DAYS * 86400, run["started"]
                    )
                )
                if run is not None and not download and load is not None
                else []
            )
        if run is None or (download and not run["exported"]):
            self.not_found()
            return
        payload = json.loads(run["payload"]) if run["exported"] else None
        if download:
            self.reply(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                content_type="application/json",
                headers={
                    "Content-Disposition": f'attachment; filename="garmin-run-{activity_id}.json"'
                },
            )
        else:
            zone = ZoneInfo(self.server.config.timezone)
            training = training_panel(
                activity_id,
                analyses,
                training_request_path(data, activity_id).is_file()
                or zone_request_path(data, activity_id).is_file(),
                self.server.csrf,
                zone,
                running=True,
                retry_at=garmin_retry_at,
            )
            status = import_panel(
                run,
                zone,
                self.server.csrf,
                requested=run_retry_path(data, activity_id).is_file(),
                garmin_retry_at=garmin_retry_at,
                listing_error=listing_error,
            )
            if payload is not None:
                self.reply(
                    run_detail(
                        payload,
                        zone,
                        status,
                        similar_runs(payload, previous, zone),
                        training,
                        run_load_reading(load, run["started"], scores, detail=True)
                        if load is not None
                        else "",
                    )
                )
            else:
                title = RUN_NAMES.get(run["kind"], "Run")
                started = datetime.fromtimestamp(run["started"], UTC).isoformat()
                load_view = (
                    '<section class="panel"><h2>Training load</h2>'
                    f"<p>{run_load_reading(load, run['started'], scores, detail=True)}</p></section>"
                    if load is not None
                    else ""
                )
                self.reply(
                    layout(
                        title,
                        f"""<a class="back" href="/">All activities</a><div class="heading">
<div><h1>{text(title)}</h1><p class="muted">{text(clock_time(started, zone))} · Activity {activity_id}</p></div>
<a class="button secondary" href="/runs/{activity_id}">Refresh</a></div>{status}{load_view}{training}""",
                    )
                )

    def show_week(self, value: str) -> None:
        try:
            monday = date.fromisoformat(value)
        except ValueError:
            self.not_found()
            return
        if monday.weekday() != 0 or monday > self.summary_today():
            self.not_found()
            return
        self.show_summary("week", value)

    def summary_today(self) -> date:
        return utcnow().astimezone(ZoneInfo(self.server.config.timezone)).date()

    def show_summary(self, period: str, selected: str) -> None:
        config = self.server.config
        zone = ZoneInfo(config.timezone)
        now = utcnow().astimezone(zone)
        today = now.date()
        try:
            start, end = summary_window(period, selected, today)
        except ValueError:
            self.reply("Choose a valid date and period.", status=HTTPStatus.BAD_REQUEST)
            return
        rows = []
        cache: Cache = {}
        backoff = ""
        sync_result = None
        initialized = False
        weeks = ""
        loads: list[sqlite3.Row] = []
        history_start = None
        current_window, previous_windows = load_windows(period, start, end, now)
        last_day = min(today, end - timedelta(days=1))
        if (config.data / "analyzer.sqlite3").is_file():
            with open_store(config.data) as store:
                rows = store.activities_between(
                    current_window.start.timestamp(),
                    current_window.end.timestamp(),
                )
                cache = read_health_cache(store, config.timezone, start, last_day)
                backoff = retry_time(store.garmin_retry_at(), zone)
                sync_result = json.loads(store.meta("health_sync_result") or "null")
                initialized = store.meta("initialized") is not None
                first = current_window.start.timestamp() - RUN_LOAD_DAYS * 86400
                if previous_windows:
                    first = min(first, previous_windows[-1].start.timestamp())
                loads = store.training_activities(first, current_window.end.timestamp())
                history_start = store.training_history_start()
                if initialized and period == "week":
                    weeks = weekly_overview(store, zone)
        pending = sum(
            zone_request_path(config.data, row["id"]).is_file()
            or training_request_path(config.data, row["id"]).is_file()
            for row in rows
        )
        health_pending = health_request_path(
            config.data, last_day, (last_day - start).days + 1
        ).is_file()
        planned = (
            planned_workouts(self.server.calendar.upcoming())
            if config.calendar_url and start <= today < end
            else ""
        )
        self.reply(
            period_detail(
                period,
                start,
                end,
                date.fromisoformat(selected),
                today,
                rows,
                zone,
                cache,
                self.server.csrf,
                pending,
                backoff,
                initialized,
                health_pending,
                sync_result,
                weeks,
                planned,
                run_scores(loads),
                training_load_panel(
                    period,
                    current_window,
                    previous_windows,
                    loads,
                    history_start,
                    start <= today < end,
                ),
            )
        )

    def show_activity(self, activity_id: int) -> None:
        config = self.server.config
        if activity_id >= 2**63 or not (config.data / "analyzer.sqlite3").exists():
            self.not_found()
            return
        with open_store(config.data) as store:
            activity = store.activity_summary(activity_id)
            listing_error = store.meta("listing_error")
            garmin_retry_at = store.garmin_retry_at()
            analyses = store.training_analysis(activity_id) if activity is not None else None
        if activity is None:
            self.not_found()
            return
        zone = ZoneInfo(config.timezone)
        status = import_panel(
            activity,
            zone,
            self.server.csrf,
            requested=run_retry_path(config.data, activity_id).is_file(),
            garmin_retry_at=garmin_retry_at,
            listing_error=listing_error,
            running=False,
        )
        training = training_panel(
            activity_id,
            analyses,
            training_request_path(config.data, activity_id).is_file()
            or zone_request_path(config.data, activity_id).is_file(),
            self.server.csrf,
            zone,
            running=False,
            retry_at=garmin_retry_at,
        )
        self.reply(activity_detail(activity, zone, status, training))

    def do_POST(self) -> None:
        if not self.permitted():
            return
        retry = RETRY_PATH.fullmatch(self.path)
        analysis = ANALYSIS_PATH.fullmatch(self.path)
        if (
            self.path
            not in {
                "/sync",
                "/enrich",
                "/history",
                "/health/sync",
                "/summary/zones",
                "/summary/health",
            }
            and retry is None
            and analysis is None
        ):
            self.not_found()
            return
        # A reverse proxy can terminate HTTPS before reaching the local HTTP dashboard.
        if not same_dashboard_origin(self.headers["Host"], self.headers.get_all("Origin", [])):
            self.reply("Request origin is not the dashboard.", status=HTTPStatus.FORBIDDEN)
            return
        if (
            self.headers.get_content_type() != "application/x-www-form-urlencoded"
            or self.headers.get("Transfer-Encoding")
        ):
            self.reply(
                "Submit the form from the dashboard.", status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= FORM_BYTES:
                self.reply(
                    "Form submission is too large or empty.",
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return
            form = parse_qs(
                self.rfile.read(length).decode("ascii"),
                strict_parsing=True,
                max_num_fields=4
                if self.path == "/health/sync"
                else 3
                if self.path.startswith("/summary/")
                else 2,
                errors="strict",
                keep_blank_values=True,
            )
            if not hmac.compare_digest(
                form.get("csrf", [""])[0].encode("utf-8"), self.server.csrf.encode("ascii")
            ):
                self.reply("Reload the page before submitting.", status=HTTPStatus.FORBIDDEN)
                return
            if self.path == "/enrich":
                self.enrich()
                return
            if self.path == "/history":
                self.request_history(form.get("days", [""])[0])
                return
            if self.path == "/health/sync":
                self.request_health(
                    form.get("date", [""])[0],
                    form.get("days", [""])[0],
                    form.get("metric", [""])[0],
                )
                return
            if self.path in {"/summary/zones", "/summary/health"}:
                self.request_period(
                    form.get("period", [""])[0],
                    form.get("date", [""])[0],
                    zones=self.path == "/summary/zones",
                )
                return
            if analysis:
                self.request_analysis(int(analysis[2]), running=analysis[1] == "runs")
                return
            if retry:
                self.request_retry(int(retry[2]), running=retry[1] == "runs")
            else:
                self.request_sync()
        except (KeyError, UnicodeError, ValueError):
            self.reply("Invalid form submission.", status=HTTPStatus.BAD_REQUEST)
        except (AppError, OSError, sqlite3.Error) as exc:
            self.unavailable(exc)

    def enrich(self) -> None:
        data = self.server.config.data
        if not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        if not any((data / name).is_file() for name in (ENRICHMENT_REQUEST, ENRICHMENT_CLAIM)):
            atomic_write(data / ENRICHMENT_REQUEST, "")
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/status?details=queued"})

    def request_history(self, days: str) -> None:
        if days not in {str(period) for period in HISTORY_WINDOWS}:
            self.reply("Choose a supported history period.", status=HTTPStatus.BAD_REQUEST)
            return
        data = self.server.config.data
        if not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(data) as store:
            if store.meta("initialized") is None:
                self.reply("Wait for the initial import.", status=HTTPStatus.CONFLICT)
                return
        request = history_request_path(data, int(days))
        if not request.is_file():
            atomic_write(request, "")
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/status?history=queued"})

    def request_sync(self) -> None:
        data = self.server.config.data
        if not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(data) as store:
            if store.meta("initialized") is None:
                self.reply("Wait for the initial import.", status=HTTPStatus.CONFLICT)
                return
        if not any((data / name).is_file() for name in (SYNC_REQUEST, SYNC_CLAIM)):
            atomic_write(data / SYNC_REQUEST, "")
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/?sync=queued"})

    def request_health(self, day: str, period: str, metric: str) -> None:
        config = self.server.config
        today = utcnow().astimezone(ZoneInfo(config.timezone)).date()
        end, days = health_window(day, period, today)
        if metric and metric not in HEALTH_LABELS:
            raise ValueError("invalid_health_metric")
        if not (config.data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(config.data) as store:
            if store.meta("initialized") is None:
                self.reply("Wait for the initial import.", status=HTTPStatus.CONFLICT)
                return
        marker = health_request_path(config.data, end, days)
        if not marker.is_file():
            atomic_write(marker, "")
        self.reply(
            "",
            status=HTTPStatus.SEE_OTHER,
            headers={"Location": health_url(end, days, metric)},
        )

    def request_analysis(self, activity_id: int, *, running: bool) -> None:
        data = self.server.config.data
        if activity_id >= 2**63 or not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(data) as store:
            row = store.run_state(activity_id) if running else store.activity_summary(activity_id)
        if row is None:
            self.not_found()
            return
        marker = training_request_path(data, activity_id)
        if not marker.is_file():
            atomic_write(marker, "")
        path = "runs" if running else "activities"
        self.reply(
            "",
            status=HTTPStatus.SEE_OTHER,
            headers={"Location": f"/{path}/{activity_id}#training-analysis"},
        )

    def request_period(self, period: str, selected: str, *, zones: bool) -> None:
        today = self.summary_today()
        start, end = summary_window(period, selected, today)
        config = self.server.config
        if not (config.data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(config.data) as store:
            if store.meta("initialized") is None:
                self.reply("Wait for the initial import.", status=HTTPStatus.CONFLICT)
                return
            if zones:
                zone = ZoneInfo(config.timezone)
                rows = store.activities_between(
                    datetime.combine(start, time.min, zone).timestamp(),
                    datetime.combine(end, time.min, zone).timestamp(),
                )
        if zones:
            for row in rows:
                marker = zone_request_path(config.data, row["id"])
                if (
                    activity_zones(row) is None
                    and not marker.exists()
                    and not training_request_path(config.data, row["id"]).exists()
                ):
                    atomic_write(marker, "")
        else:
            last_day = min(today, end - timedelta(days=1))
            marker = health_request_path(config.data, last_day, (last_day - start).days + 1)
            if not marker.is_file():
                atomic_write(marker, "")
        fragment = "#zone-time" if zones else "#period-health"
        self.reply(
            "",
            status=HTTPStatus.SEE_OTHER,
            headers={"Location": summary_url(period, start) + fragment},
        )

    def request_retry(self, activity_id: int, *, running: bool) -> None:
        data = self.server.config.data
        if activity_id >= 2**63 or not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(data) as store:
            activity = (
                store.run_state(activity_id) if running else store.activity_summary(activity_id)
            )
        if activity is None or not activity["retryable"]:
            self.not_found()
            return
        marker = run_retry_path(data, activity_id)
        if not marker.is_file():
            atomic_write(marker, "")
        path = "runs" if running else "activities"
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": f"/{path}/{activity_id}"})

    def not_found(self) -> None:
        self.reply(
            layout("Page not found", '<h1>Page not found</h1><a href="/">Return to overview</a>'),
            status=HTTPStatus.NOT_FOUND,
        )

    def unavailable(self, error: Exception) -> None:
        code = operational_error_code(error)
        LOG.warning("dashboard %s data unavailable (%s)", self.command, code)
        self.reply(
            layout(
                "Data unavailable",
                f'<h1>Data temporarily unavailable</h1><p>Error <code>{text(code)}</code></p><a href="/">Return to overview</a>',
            ),
            status=HTTPStatus.SERVICE_UNAVAILABLE,
        )


def serve(
    config: Config,
    port: int,
    container: bool,
    stop: threading.Event,
    status: Callable[[], dict[str, Any]],
) -> None:
    if not 1 <= port <= 65535:
        raise AppError("invalid_dashboard_port")
    with Dashboard(("0.0.0.0" if container else "127.0.0.1", port), config, status) as server:
        server.timeout = 0.25
        print(f"Dashboard listening on port {port}", flush=True)
        while not stop.is_set():
            server.handle_request()
