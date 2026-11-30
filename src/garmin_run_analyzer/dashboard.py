from __future__ import annotations

import base64
import hmac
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
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from .config import AppError, Config
from .health import Cache, calendar_days, fresh, previous_date, read_health_cache
from .health_data import DATASETS, UNSUPPORTED_METRICS, metric_definitions
from .normalize import pace
from .store import Store, open_store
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
    utcnow,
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
HOST = re.compile(r"(?:[a-z0-9.-]{1,253}|\[[0-9a-f:.]{2,45}\])(?::[0-9]{1,5})?", re.IGNORECASE)
RUN_NAMES = {
    "running": "Run",
    "road_running": "Road run",
    "trail_running": "Trail run",
    "treadmill_running": "Treadmill run",
    "track_running": "Track run",
    "virtual_run": "Virtual run",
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
    "Daily activity and vitals": (
        ("weight_kg", "Weight"),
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
    ("weight_kg", "Weight", "kg", 1),
)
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
<nav aria-label="Main navigation"><a href="/"{' aria-current="page"' if title == "Overview" else ""}>Activities</a>
<a href="/health"{' aria-current="page"' if title == "Health" else ""}>Health</a></nav>
</div></header>
<main id="main" class="shell">{body}</main><footer class="shell">Data provided by Garmin. Derived values calculated locally.</footer>
</body></html>"""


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
    summary_count = 0
    activity_summary_count = 0
    latest = None
    weeks = ""
    if status["initialized"]:
        with open_store(config.data) as store:
            runs = store.recent_activities(
                page_size + 1, (page - 1) * page_size, data_quality, include_other=True
            )
            summary_count = store.enrichable_count()
            activity_summary_count = store.activity_enrichable_count()
            latest = store.latest_run_state()
            weeks = weekly_overview(store, zone)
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
    quality_options = select_options(DATA_FILTERS.items(), data_quality)
    size_options = select_options(((size, str(size)) for size in PAGE_SIZES), page_size)
    imports = history_panel(status, csrf, zone, action)
    return layout(
        "Overview",
        f"""<div class="heading"><h1>Training overview</h1><a class="button secondary" href="/?page={page}&amp;{view}">Refresh</a></div>
{message}{latest_panel(latest, status, csrf, zone)}
<section class="cards" aria-label="Analyzer status">{summary}</section>{problems}
{weeks}{imports}<section class="panel activity"><div class="heading"><h2>Recent activities</h2>
<form class="controls" method="get" action="/"><label>Data <select name="quality">{quality_options}</select></label>
<label>Rows <select name="size">{size_options}</select></label><button class="secondary" type="submit">Apply</button></form></div>
{recent}{pagination}</section>""",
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


def health_overview(config: Config, end: date, days: int, csrf: str) -> str:
    zone = ZoneInfo(config.timezone)
    now = utcnow()
    today = now.astimezone(zone).date()
    start = previous_date(end, days - 1)
    cache: Cache = {}
    summary = None
    backoff = ""
    ready = False
    if (config.data / "analyzer.sqlite3").is_file():
        with open_store(config.data) as store:
            ready = store.meta("initialized") is not None
            cache = read_health_cache(store, config.timezone, start, end)
            summary = json.loads(store.meta("health_sync_result") or "null")
            backoff = retry_time(store.garmin_retry_at(), zone)

    history: dict[date, dict[str, Any]] = {day: {} for day in calendar_days(start, end)}
    for (day, _dataset), (_, recorded) in cache.items():
        if recorded:
            history[day].update(recorded["values"])
    values = history[end]
    definitions = metric_definitions(tuple(DATASETS))
    notes = []
    pending = health_request_path(config.data, end, days).is_file()
    if pending:
        notes.append("Health sync queued. Refresh this page to check progress.")
        if backoff:
            notes.append(f"Garmin requests resume after {backoff}.")
    if summary and summary["date"] == end.isoformat() and summary["days"] == days:
        notes.append(f"Last check {clock_time(summary['at'], zone)}.")
        if summary["warnings"]:
            notes.append("Garmin sync returned " + ", ".join(summary["warnings"]) + ".")
    elif last_fetch := max(
        (entry[0] for (day, _), entry in cache.items() if day == end), default=0
    ):
        notes.append(
            f"Last check {clock_time(datetime.fromtimestamp(last_fetch, UTC).isoformat(), zone)}."
        )
    if any(
        day == end and entry[1] and not fresh(entry, end, today, now.timestamp())
        for (day, _), entry in cache.items()
    ):
        notes.append("Some measurements are from an older sync.")
    if end == today:
        notes.append("Today's totals can still change.")
    status = (
        f'<p class="muted health-status" role="status">{text(" ".join(notes))}</p>' if notes else ""
    )

    panels = ""
    if values:
        for title, fields in HEALTH_SECTIONS.items():
            items = "".join(
                f"<div><dt>{text(label)}</dt><dd>{health_value(values.get(key), definitions[key]['unit'])}</dd></div>"
                for key, label in fields
            )
            panels += f'<section class="panel"><h2>{text(title)}</h2><dl class="metrics">{items}</dl></section>'
    else:
        message = "No Garmin measurements are saved for this date."
        if not ready:
            message = "Health sync is available after the initial Garmin import."
        panels = f'<div class="panel empty"><p>{message}</p></div>'

    charts = ""
    for key, label, unit, divisor in HEALTH_TRENDS:
        points = [round(row[key] / divisor, 2) if key in row else None for row in history.values()]
        if any(value is not None for value in points):
            chart = compact({"points": points, "start": start.isoformat(), "end": end.isoformat()})
            charts += f'<div class="chart" data-health-chart="{text(chart)}" hidden><h3>{text(label)} <span class="muted">{unit}</span></h3><canvas aria-hidden="true"></canvas></div>'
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
                        "weight_kg",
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
                "Weight",
            ),
            rows,
        )
        trends = f"""<section class="panel"><h2>Trends</h2><div class="health-charts">{charts}</div>
<details{" open" if not charts else ""}><summary>Daily readings</summary>{readings}</details></section>
<script src="/dashboard.js" defer></script>"""

    options = select_options(((period, f"{period} days") for period in HEALTH_WINDOWS), days)
    sync = (
        f'''<form method="post" action="/health/sync"><input type="hidden" name="csrf" value="{text(csrf)}">
<input type="hidden" name="date" value="{end.isoformat()}"><input type="hidden" name="days" value="{days}">
<button type="submit"{" disabled" if pending else ""}>Sync health</button></form>'''
        if ready
        else ""
    )
    unsupported = ", ".join(name.replace("_", " ") for name in UNSUPPORTED_METRICS)
    return layout(
        "Health",
        f'''<div class="heading"><h1>Health &amp; recovery</h1><a class="button secondary" href="/health?date={end.isoformat()}&amp;days={days}">Refresh</a></div>
<section class="panel"><div class="heading health-controls"><form class="controls" action="/health">
<label>Date <input type="date" name="date" value="{end.isoformat()}" max="{today.isoformat()}" required></label>
<label>History <select name="days">{options}</select></label><button class="secondary" type="submit">View</button></form>{sync}</div>{status}</section>
{panels}{trends}<p class="muted">The Garmin Personal API does not expose {text(unsupported)}.</p>''',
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
    return f'''<section class="panel"><h2>Garmin imports</h2><div class="import-tools">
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


def weekly_overview(store: Store, zone: ZoneInfo) -> str:
    now = utcnow()
    today = now.astimezone(zone).date()
    week = today - timedelta(days=today.weekday())
    first = week - timedelta(weeks=7)
    start = datetime.combine(first, time.min, zone)
    groups: list[list[sqlite3.Row]] = [[] for _ in range(8)]
    for row in store.completed_metrics(start.timestamp(), now.timestamp()):
        day = datetime.fromtimestamp(row["started"], zone).date()
        groups[(day - first).days // 7].append(row)
    rows = []
    for index, group in reversed(list(enumerate(groups))):
        monday = first + timedelta(weeks=index)
        distances = [row["distance_m"] for row in group if row["distance_m"] is not None]
        timers = [row["timer_s"] for row in group if row["timer_s"] is not None]
        label = monday.strftime("%d %b %Y") + (" · This week" if monday == week else "")
        rows.append(
            (
                label,
                str(len(group)),
                distance(sum(distances) if distances else None),
                duration(sum(timers) if timers else None),
            )
        )
    return f"""<section class="panel"><h2>Weekly training</h2>
{table(("Week of", "Runs", "Distance", "Timer"), rows)}
<p class="muted">Totals use available measurements from stored runs.</p></section>"""


def activity_name(kind: str) -> str:
    return RUN_NAMES.get(kind, kind.replace("_", " ").capitalize())


def activity_detail(activity: sqlite3.Row, zone: ZoneInfo, import_status: str) -> str:
    activity_id = activity["id"]
    title = activity_name(activity["kind"])
    start = datetime.fromtimestamp(activity["started"], UTC).isoformat()
    report = json.loads(activity["payload"]) if activity["payload"] else None
    metrics = report["metrics"] if report else json.loads(activity["metrics"])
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
            timeline(report, running=False)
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
<a class="button secondary" href="/activities/{activity_id}">Refresh</a></div>{import_status}
<section class="panel"><h2>Measurements</h2>{measurements}</section>{recordings}""",
    )


def timeline(payload: dict[str, Any], *, running: bool = True) -> str:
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
        f'<div class="chart"><h3>{label} <span class="muted">{unit}</span></h3>'
        f'<canvas data-track="{index}" tabindex="0" aria-label="{label} over time, use arrow keys to explore"></canvas></div>'
        for index, label, unit in tracks
        if any(point[index] is not None for point in points)
    )
    if not plots:
        return ""
    data = text(
        compact(
            {
                "interval": series["bin_s"],
                "points": points,
                "laps": [lap["offset_s"] for lap in payload["laps"]],
            }
        )
    )
    lap_note = " Dashed lines mark lap starts." if payload["laps"] else ""
    title = "Run timeline" if running else "Activity timeline"
    return f'''<section class="panel timeline" data-timeline="{data}" hidden>
<h2>{title}</h2><p class="muted">{series["bin_s"]}-second recording bins.{lap_note}</p>
<output class="timeline-value" aria-live="polite">Point at a chart or use the arrow keys to inspect a sample.</output>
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


def run_detail(payload: dict[str, Any], zone: ZoneInfo, import_status: str) -> str:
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
    )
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
<a class="button secondary" href="/runs/{run_id}.json">Download JSON</a></div></div>{warnings}{import_status}
<section class="panel"><h2>Measurements</h2><dl class="metrics">{summary}</dl></section>
{timeline(payload)}{trend_view}<section class="panel"><h2>Previous training volume</h2>{table(("Days", "Runs", "Distance", "Timer"), history)}{comparison_view}</section>
{lap_panel(payload)}{recording_table(payload)}""",
    )


class Dashboard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], config: Config, status: Callable[[], dict[str, Any]]
    ):
        self.config = config
        self.status = status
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
                except ValueError:
                    self.reply(
                        "Choose a valid date and history period.", status=HTTPStatus.BAD_REQUEST
                    )
                    return
                self.reply(health_overview(config, day, period, self.server.csrf))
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
                    "Details queued. Refresh to check progress."
                    if query.get("details") == ["queued"]
                    else ""
                )
                if query.get("history") == ["queued"]:
                    feedback = "History import requested. Refresh to check progress."
                if query.get("sync") == ["queued"]:
                    feedback = "Garmin sync requested. Refresh to check progress."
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
            status = import_panel(
                run,
                zone,
                self.server.csrf,
                requested=run_retry_path(data, activity_id).is_file(),
                garmin_retry_at=garmin_retry_at,
                listing_error=listing_error,
            )
            if payload is not None:
                self.reply(run_detail(payload, zone, status))
            else:
                title = RUN_NAMES.get(run["kind"], "Run")
                started = datetime.fromtimestamp(run["started"], UTC).isoformat()
                self.reply(
                    layout(
                        title,
                        f"""<a class="back" href="/">All activities</a><div class="heading">
<div><h1>{text(title)}</h1><p class="muted">{text(clock_time(started, zone))} · Activity {activity_id}</p></div>
<a class="button secondary" href="/runs/{activity_id}">Refresh</a></div>{status}""",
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
        self.reply(activity_detail(activity, zone, status))

    def do_POST(self) -> None:
        if not self.permitted():
            return
        retry = RETRY_PATH.fullmatch(self.path)
        if self.path not in {"/sync", "/enrich", "/history", "/health/sync"} and retry is None:
            self.not_found()
            return
        if self.headers.get("Origin") != f"http://{self.headers['Host']}":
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
                max_num_fields=3 if self.path == "/health/sync" else 2,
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
                self.request_health(form.get("date", [""])[0], form.get("days", [""])[0])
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
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/?details=queued"})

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
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/?history=queued"})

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

    def request_health(self, day: str, period: str) -> None:
        config = self.server.config
        today = utcnow().astimezone(ZoneInfo(config.timezone)).date()
        end, days = health_window(day, period, today)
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
            headers={"Location": f"/health?date={end.isoformat()}&days={days}"},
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
