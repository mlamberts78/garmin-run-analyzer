from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from .config import AppError, Config
from .normalize import pace
from .store import open_store
from .util import (
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    HISTORY_WINDOWS,
    atomic_write,
    history_request_path,
    operational_error_code,
)

LOG = logging.getLogger(__name__)
PAGE_SIZES = (15, 30, 60)
DATA_FILTERS = {
    "all": "All runs",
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
PROMPT_BYTES = 24 * 1024
RUN_PATH = re.compile(r"/runs/([1-9][0-9]{0,18})(\.json)?")
HOST = re.compile(r"(?:[a-z0-9.-]{1,253}|\[[0-9a-f:.]{2,45}\])(?::[0-9]{1,5})?", re.IGNORECASE)
RUN_NAMES = {
    "running": "Run",
    "road_running": "Road run",
    "trail_running": "Trail run",
    "treadmill_running": "Treadmill run",
    "track_running": "Track run",
}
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


def layout(title: str, body: str, *, on_prompt: bool = False) -> str:
    selected = ' aria-current="page"'
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{text(title)} · Garmin Run Analyzer</title><link rel="stylesheet" href="/dashboard.css"></head>
<body><a class="skip" href="#main">Skip to content</a><header class="top"><div class="shell">
<a class="brand" href="/"><span class="mark" aria-hidden="true">G</span> Garmin Run Analyzer</a>
<nav aria-label="Dashboard"><a href="/"{"" if on_prompt else selected}>Overview</a>
<a href="/prompt"{selected if on_prompt else ""}>Coaching prompt</a></nav></div></header>
<main id="main" class="shell">{body}</main><footer class="shell">Data provided by Garmin. Derived values calculated locally.</footer>
</body></html>'''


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
    if status["initialized"]:
        with open_store(config.data) as store:
            runs = store.recent_runs(page_size + 1, (page - 1) * page_size, data_quality)
            summary_count = store.enrichable_count()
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
            else "Start the MCP profile to monitor the tunnel.",
            tunnel_tone,
        ),
    ]
    summary = "".join(
        f'<article class="panel"><p class="label">{text(label)}</p>'
        f'<p class="card-value {card_tone}">{text(value)}</p>'
        f'<p class="muted">{text(note)}</p></article>'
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
        speed = pace(data.get("speed_mps"))
        quality = "Full"
        if run["enriching"]:
            quality = "Details queued"
        elif run["summary_only"]:
            quality = "Summary only"
        elif run["partial"]:
            quality = "Partial"
        rows.append(
            (
                f'<a class="run-link" href="/runs/{run["id"]}">{text(RUN_NAMES.get(run["kind"], "Run"))}</a>',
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
        else '<p class="empty muted">No runs on this page.</p>'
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
    elif summary_count:
        action = f'''<form method="post" action="/enrich">
<input type="hidden" name="csrf" value="{text(csrf)}">
<button type="submit">Fetch run details ({summary_count})</button></form>
<p class="muted">Retrieve available laps and recording samples for historical summaries.</p>'''
    if counts["awaiting_details"]:
        action += f'<p class="muted" role="status">Historical runs awaiting details: {counts["awaiting_details"]}. Open a run for its status.</p>'
    message = f'<p class="message" role="status">{text(feedback)}</p>' if feedback else ""
    quality_options = select_options(DATA_FILTERS.items(), data_quality)
    size_options = select_options(((size, str(size)) for size in PAGE_SIZES), page_size)
    imports = history_panel(status, csrf, zone, action)
    return layout(
        "Overview",
        f"""<div class="heading"><h1>Run overview</h1><a class="button secondary" href="/?page={page}&amp;{view}">Refresh</a></div>
<section class="cards" aria-label="Analyzer status">{summary}</section>{problems}{message}
{imports}<section class="panel activity"><div class="heading"><h2>Recent runs</h2>
<form class="controls" method="get" action="/"><label>Data <select name="quality">{quality_options}</select></label>
<label>Rows <select name="size">{size_options}</select></label><button class="secondary" type="submit">Apply</button></form></div>
{recent}{pagination}</section>""",
    )


def select_options(choices: Iterable[tuple[str | int, str]], selected: str | int) -> str:
    return "".join(
        f'<option value="{text(value)}"{" selected" if value == selected else ""}>{text(label)}</option>'
        for value, label in choices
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
        unit = "run" if last["added"] == 1 else "runs"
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
<button type="submit">Import runs</button></form>
<p class="muted">Add activity summaries from the selected period.</p><p class="muted" role="status">{text(note)}</p></div>
<div><h3>Run details</h3>{details or '<p class="muted">No historical summaries are waiting for a detail request.</p>'}</div>
</div></section>'''


def run_detail(payload: dict[str, Any], zone: ZoneInfo, details: str) -> str:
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
    if details:
        notes.append(text(details))
    elif "bootstrap_summary" in payload["warnings"]:
        notes.append(
            'This historical run was saved as a summary. Use <a href="/">Fetch run details</a> on the overview to request available laps and recording samples.'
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
    history = [
        (
            text(row["days"]),
            text(row["run_count"]),
            distance(row["distance_m"]),
            duration(row["timer_s"]),
        )
        for row in payload["history"]["windows"]
    ]
    series = payload["time_series"]["bins"]
    bins = [
        (
            duration(row["offset_s"]),
            measure(row["values"].get("speed_mps"), "m/s", 2),
            measure(row["values"].get("heart_rate_bpm"), "bpm"),
            measure(row["values"].get("power_w"), "W"),
            measure(row["values"].get("cadence_spm"), "spm"),
        )
        for row in series[:300]
    ]
    lap_view = (
        table(("Lap", "Start", "Distance", "Timer", "Heart rate"), laps)
        if laps
        else '<p class="muted">No lap data.</p>'
    )
    bin_view = (
        table(("Offset", "Speed", "Heart rate", "Power", "Cadence"), bins)
        if bins
        else '<p class="muted">No recording samples.</p>'
    )
    if len(series) > len(bins):
        bin_view += f'<p class="muted">Showing {len(bins)} of {len(series)} bins. Download JSON for the full series.</p>'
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
        f"""<a class="back" href="/">All runs</a><div class="heading"><div><h1>{text(title)}</h1>
<p class="muted">{text(clock_time(payload["start_time"], zone))} · Activity {text(run_id)}</p></div>
<div class="form-actions"><a class="button secondary" href="/runs/{run_id}">Refresh</a>
<a class="button secondary" href="/runs/{run_id}.json">Download JSON</a></div></div>{warnings}
<section class="panel"><h2>Measurements</h2><dl class="metrics">{summary}</dl></section>
{trend_view}<section class="panel"><h2>Previous training volume</h2>{table(("Days", "Runs", "Distance", "Timer"), history)}{comparison_view}</section>
<details class="panel"><summary>Laps ({len(laps)})</summary>{lap_view}</details>
<details class="panel"><summary>Time series ({len(series)} bins)</summary>{bin_view}</details>""",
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
        self.prompt_path = config.data / "coaching-prompt.md"
        self.prompt_lock = threading.Lock()
        self.default_prompt = (
            files(__package__).joinpath("coaching_prompt.txt").read_text(encoding="utf-8")
        )
        self.css = files(__package__).joinpath("dashboard.css").read_bytes()
        super().__init__(address, Handler)

    def prompt(self) -> str:
        try:
            with self.prompt_path.open(encoding="utf-8") as prompt:
                return prompt.read(PROMPT_BYTES + 1)
        except FileNotFoundError:
            return self.default_prompt


def revision(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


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
            "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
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

    def settings(
        self,
        value: str,
        *,
        saved: bool = False,
        error: str = "",
        status: HTTPStatus = HTTPStatus.OK,
        current_revision: str | None = None,
    ) -> None:
        feedback = (
            f'<p class="message" role="status">{text(error or "Prompt saved.")}</p>'
            if error or saved
            else ""
        )
        page = layout(
            "Coaching prompt",
            f'''<h1>Coaching prompt</h1>
<p class="intro muted">Edit your coaching instructions here. Copy the saved prompt into your ChatGPT Work conversation to use it with Garmin Run Analyzer.</p>
{feedback}<form class="panel prompt" method="post" action="/prompt">
<input type="hidden" name="csrf" value="{self.server.csrf}">
<input type="hidden" name="revision" value="{current_revision or revision(value)}">
<label for="prompt">General coaching instructions</label><textarea id="prompt" name="prompt" required>{text(value)}</textarea>
<div class="form-actions"><button type="submit">Save prompt</button><a class="button secondary" href="/prompt.txt">Download saved prompt</a><a href="/prompt-example.txt">Dutch coaching prompt</a></div></form>''',
            on_prompt=True,
        )
        self.reply(page, status=status)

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
            elif route.path == "/prompt":
                self.settings(self.server.prompt(), saved=route.query == "saved=1")
            elif route.path in {"/prompt.txt", "/prompt-example.txt"}:
                example = route.path == "/prompt-example.txt"
                filename = "coaching-prompt-nl.txt" if example else "coaching-prompt.txt"
                self.reply(
                    self.server.default_prompt if example else self.server.prompt(),
                    content_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                )
            elif match := RUN_PATH.fullmatch(route.path):
                self.show_run(int(match[1]), download=match[2] == ".json")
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
            run = store.run_export(activity_id)
            listing_error = store.meta("listing_error") if not download else None
        if run is None:
            self.not_found()
            return
        payload = json.loads(run["payload"])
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
            details = ""
            if run["completed"] is None:
                details = "Historical details queued. The summary remains available during import."
                if retry := retry_time(run["details_retry_at"], zone):
                    details += f" Next attempt after {retry}."
                if listing_error:
                    details += f" Last Garmin listing error {listing_error}."
            self.reply(run_detail(payload, zone, details))

    def do_POST(self) -> None:
        if not self.permitted():
            return
        if self.path not in {"/prompt", "/enrich", "/history"}:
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
            if not 0 < length <= PROMPT_BYTES * 3 + 1024:
                self.reply(
                    "Form submission is too large or empty.",
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return
            form = parse_qs(
                self.rfile.read(length).decode("ascii"),
                strict_parsing=True,
                max_num_fields=3,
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
            new_prompt = form["prompt"][0].replace("\r\n", "\n")
            if not new_prompt.endswith("\n"):
                new_prompt += "\n"
            if (
                not new_prompt.strip()
                or len(new_prompt.encode("utf-8")) > PROMPT_BYTES
                or "\x00" in new_prompt
            ):
                self.reply("Enter a prompt of up to 24 KiB.", status=HTTPStatus.BAD_REQUEST)
                return
            with self.server.prompt_lock:
                current = self.server.prompt()
                current_revision = revision(current)
                if form.get("revision", [""])[0] != current_revision:
                    self.settings(
                        new_prompt,
                        error="The saved prompt changed in another tab. Your draft is still here. Download the saved prompt to compare before saving again.",
                        status=HTTPStatus.CONFLICT,
                        current_revision=current_revision,
                    )
                    return
                atomic_write(self.server.prompt_path, new_prompt)
            self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/prompt?saved=1"})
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
