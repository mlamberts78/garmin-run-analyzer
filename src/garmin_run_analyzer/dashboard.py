from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Sequence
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
from .util import atomic_write

PAGE_SIZE = 15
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


def overview(config: Config, status: dict[str, Any], page: int) -> str:
    zone = ZoneInfo(config.timezone)
    runs = []
    if status["initialized"]:
        with open_store(config.data) as store:
            runs = store.recent_runs(PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
    condition = status["worker"] if status["initialized"] else "bootstrap_required"
    tone = "good" if condition == "healthy" else "caution"
    counts, delivery = status["counts"], status["delivery"]
    cards = [
        (
            "Worker",
            CONDITIONS.get(condition, "Unknown"),
            f"Last poll {clock_time(status['last_successful_poll'], zone)}",
        ),
        (
            "Stored runs",
            counts["stored"],
            f"{counts['awaiting_import']} awaiting import · {counts['awaiting_export']} awaiting export",
        ),
        (
            "Email queue",
            delivery["pending"],
            f"{delivery['sent']} sent · {delivery['failed']} failed",
        ),
    ]
    summary = "".join(
        f'<article class="panel"><p class="label">{text(label)}</p>'
        f'<p class="card-value {tone if label == "Worker" else ""}">{text(value)}</p>'
        f'<p class="muted">{text(note)}</p></article>'
        for label, value, note in cards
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
    if delivery["recent_failed"]:
        failures = [
            (text(item["activity_id"]), text(item["attempts"]), text(item["error"]))
            for item in delivery["recent_failed"]
        ]
        problems += f'<details class="panel errors"><summary>Failed deliveries</summary>{table(("Activity", "Attempts", "Error"), failures)}</details>'
    rows = []
    for run in runs[:PAGE_SIZE]:
        data = json.loads(run["metrics"])
        start = datetime.fromtimestamp(run["started"], UTC).isoformat()
        speed = pace(data.get("speed_mps"))
        rows.append(
            (
                f'<a class="run-link" href="/runs/{run["id"]}">{text(RUN_NAMES.get(run["kind"], "Run"))}</a>',
                text(clock_time(start, zone)),
                distance(data.get("distance_m")),
                duration(data.get("timer_s")),
                per_km(speed),
                '<span class="pill">Partial</span>' if run["partial"] else "Full",
            )
        )
    recent = (
        table(("Activity", "Started", "Distance", "Timer", "Pace", "Data"), rows)
        if rows
        else '<p class="empty muted">No runs on this page.</p>'
    )
    previous = f'<a href="/?page={page - 1}">Previous</a>' if page > 1 else ""
    following = (
        f'<a href="/?page={page + 1}">Next</a>' if len(runs) > PAGE_SIZE and page < 10000 else ""
    )
    pagination = (
        f'<nav class="pagination" aria-label="Activity pages">{previous}<span>Page {page}</span>{following}</nav>'
        if previous or following
        else ""
    )
    return layout(
        "Overview",
        f"""<div class="heading"><h1>Run overview</h1><a class="button secondary" href="/">Refresh</a></div>
<section class="cards" aria-label="Analyzer status">{summary}</section>{problems}
<section class="panel activity"><h2>Recent runs</h2>{recent}{pagination}</section>""",
    )


def run_detail(payload: dict[str, Any], zone: ZoneInfo) -> str:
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
    if payload["partial"]:
        notes.append("This run has partial data.")
    notes.extend(text(warning.replace("_", " ").capitalize()) for warning in payload["warnings"])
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
<a class="button secondary" href="/runs/{run_id}.json">Download JSON</a></div>{warnings}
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
        self.send_header("Referrer-Policy", "no-referrer")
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
<p class="intro muted">Edit the instructions you use for run feedback. Copy the saved prompt into your ChatGPT Work workflow to apply it there.</p>
{feedback}<form class="panel prompt" method="post" action="/prompt">
<input type="hidden" name="csrf" value="{self.server.csrf}">
<input type="hidden" name="revision" value="{current_revision or revision(value)}">
<label for="prompt">General coaching instructions</label><textarea id="prompt" name="prompt" required>{text(value)}</textarea>
<div class="form-actions"><button type="submit">Save prompt</button><a class="button secondary" href="/prompt.txt">Download saved prompt</a></div></form>''',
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
                page = parse_qs(route.query).get("page", ["1"])[0]
                if not re.fullmatch(r"[1-9][0-9]{0,4}", page) or int(page) > 10000:
                    self.not_found()
                    return
                self.reply(overview(self.server.config, self.server.status(), int(page)))
            elif route.path == "/prompt":
                self.settings(self.server.prompt(), saved=route.query == "saved=1")
            elif route.path == "/prompt.txt":
                self.reply(
                    self.server.prompt(),
                    content_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="coaching-prompt.txt"'},
                )
            elif match := RUN_PATH.fullmatch(route.path):
                self.show_run(int(match[1]), download=bool(match[2]))
            else:
                self.not_found()
        except (AppError, OSError, sqlite3.Error, ValueError):
            self.unavailable()

    def show_run(self, activity_id: int, *, download: bool) -> None:
        data = self.server.config.data
        if activity_id >= 2**63 or not (data / "analyzer.sqlite3").exists():
            self.not_found()
            return
        with open_store(data) as store:
            raw = store.run_payload(activity_id)
        if raw is None:
            self.not_found()
            return
        payload = json.loads(raw)
        if download:
            self.reply(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                content_type="application/json",
                headers={
                    "Content-Disposition": f'attachment; filename="garmin-run-{activity_id}.json"'
                },
            )
        else:
            self.reply(run_detail(payload, ZoneInfo(self.server.config.timezone)))

    def do_POST(self) -> None:
        if not self.permitted():
            return
        if self.path != "/prompt":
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
                "Use the prompt editor to save changes.", status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= PROMPT_BYTES * 3 + 1024:
                self.reply(
                    "Prompt submission is too large or empty.",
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
                self.reply("Reload the prompt editor before saving.", status=HTTPStatus.FORBIDDEN)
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
            self.reply("Invalid prompt submission.", status=HTTPStatus.BAD_REQUEST)
        except OSError:
            self.unavailable()

    def not_found(self) -> None:
        self.reply(
            layout("Page not found", '<h1>Page not found</h1><a href="/">Return to overview</a>'),
            status=HTTPStatus.NOT_FOUND,
        )

    def unavailable(self) -> None:
        self.reply(
            layout(
                "Data unavailable",
                "<h1>Data temporarily unavailable</h1><p>Try again in a moment.</p>",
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
