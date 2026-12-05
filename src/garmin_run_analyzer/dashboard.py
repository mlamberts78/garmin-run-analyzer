from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
from bisect import bisect_left
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from ipaddress import IPv6Address, ip_address, ip_network
from statistics import mean, median
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from . import workout_web
from .aerobic import ENVIRONMENTS, environment, performance, period_rows, rolling_median
from .calendar_feed import CalendarFeed
from .config import AppError, AthleteProfile, Config
from .dashboard_language import (
    COOKIE_NAME,
    language,
    request_path,
    select_language,
    translate,
    translate_page,
)
from .health import Cache, calendar_days, needs_health_check, previous_date, read_health_cache
from .health_data import (
    DATASETS,
    DETAIL_DATASETS,
    HISTORY_DATASETS,
    UNSUPPORTED_METRICS,
    WEIGH_IN_METRICS,
    WEIGH_IN_VERSION,
    metric_definitions,
    weigh_in_time,
)
from .intelligence import (
    Classification,
    Distribution,
    PersonalTrend,
    classify,
    comparable,
    distribution,
    personal_trend,
    running_surface,
    weekly_volume,
)
from .normalize import pace
from .planner_preferences import training_profile
from .records import EFFORTS_VERSION, garmin_records, personal_records, record_sport
from .sports import INDOOR_TYPES, stored_sport
from .store import Store, open_store
from .training import FRIEL_ZONE_LABELS
from .training_load import (
    ACTIVITY_LOAD_DAYS,
    MIN_ACTIVITY_SCORES,
    MIN_RECOVERY_BASELINE,
    RECOVERY_BASELINE_DAYS,
    VISIBLE_LOAD_PERIODS,
    ActivityScore,
    LoadTotal,
    LoadWindow,
    compare_activity_load,
    compare_recovery,
    load_advice,
    load_change_percent,
    load_level,
    load_total,
    load_windows,
)
from .util import (
    ARCHIVE_REQUEST,
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    HEALTH_WINDOWS,
    HISTORY_WINDOWS,
    RECENT_HEALTH_DAYS,
    SYNC_CLAIM,
    SYNC_REQUEST,
    atomic_write,
    compact,
    health_request_path,
    history_request_path,
    next_health_request,
    operational_error_code,
    parse_time,
    run_retry_path,
    training_request_path,
    utcnow,
    zone_request_path,
)
from .web_components import (
    ANALYSIS_MARKDOWN,
    PERIOD_CHOICES,
    ROLLING_DAYS,
    RUN_NAMES,
    activity_measurements,
    activity_name,
    activity_rate,
    analysis_link,
    chart_series,
    clock_time,
    coaching_update_panel,
    display_date,
    display_month,
    display_range,
    distance,
    duration,
    format_number,
    health_chart,
    heart_rate_ranges,
    kpi_strip,
    layout,
    measure,
    per_km,
    period_bounds,
    period_picker,
    running_distribution,
    table,
    text,
    verbatim,
    weekday_name,
)
from .workout_completion import compare_period
from .workout_service import WorkoutManager

LOG = logging.getLogger(__name__)
PAGE_SIZES = (15, 30, 60)
DATA_FILTERS = {
    "all": "Alle activiteiten",
    "full": "Volledig",
    "summary": "Alleen samenvatting",
    "partial": "Gedeeltelijk",
    "queued": "Details in wachtrij",
}
TUNNEL_STATES = {
    "ready": ("Gereed", "good"),
    "not_ready": ("Nog niet gereed", "caution"),
    "unavailable": ("Onbereikbaar", "caution"),
    "stale": ("Status verlopen", "caution"),
    "unknown": ("Nog niet gecontroleerd", ""),
}
FORM_BYTES = 1024
LAN_NETWORKS = tuple(
    ip_network(value)
    for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7", "fe80::/10")
)
RUN_PATH = re.compile(r"/runs/([1-9][0-9]{0,18})(\.json)?")
ACTIVITY_PATH = re.compile(r"/activities/([1-9][0-9]{0,18})")
RETRY_PATH = re.compile(r"/(runs|activities)/([1-9][0-9]{0,18})/retry")
ANALYSIS_PATH = re.compile(r"/(runs|activities)/([1-9][0-9]{0,18})/analysis")
REMOVE_CHATGPT_ANALYSIS_PATH = re.compile(
    r"/(runs|activities)/([1-9][0-9]{0,18})/chatgpt-analysis/remove"
)
WEEK_PATH = re.compile(r"/weeks/([0-9]{4}-[0-9]{2}-[0-9]{2})")
CALENDAR_PERIODS = ("day", "week", "month")
SUMMARY_PERIODS = {*PERIOD_CHOICES, *ROLLING_DAYS, "custom"}
COMPARISON_COLUMNS = 6
COMPARISON_HEALTH = (
    ("Slaap totaal", "sleep_duration", sum),
    ("Gem. slaap per meetdag", "sleep_duration", mean),
    ("Gem. slaapscore", "sleep_score", mean),
    ("Gem. gewicht", "weight_kg", mean),
    ("Gem. vetpercentage", "body_fat_pct", mean),
    ("Gem. spiermassa", "muscle_mass_kg", mean),
    ("Gem. nachtelijke HRV", "hrv_nightly_average", mean),
    ("Gem. rusthartslag", "resting_heart_rate", mean),
    ("Gem. rusthartslag of laagste hartslag", "resting_or_min_heart_rate", mean),
    ("Gem. stress", "stress_average", mean),
    ("Stappen totaal", "steps", sum),
)
ZONE_LABELS = ("Onder zone 1", "Zone 1", "Zone 2", "Zone 3", "Zone 4", "Zone 5")
FRIEL_SOURCES = {
    "garmin_profile": "Garmin-hardloopprofiel (schatting)",
    "garmin_activity": "Garmin-activiteit",
    "garmin_history": "Eerdere Garmin-activiteit (schatting)",
    "manual": "Ingestelde drempel",
}
CLASSIFICATIONS = {
    "unknown": "Type onbekend",
    "race": "Wedstrijd",
    "interval": "Intervaltraining",
    "recovery": "Herstelloop",
    "easy": "Rustige duurloop",
    "long": "Lange duurloop",
    "threshold": "Drempeltraining",
    "tempo": "Tempoloop",
}
HOST = re.compile(r"(?:[a-z0-9.-]{1,253}|\[[0-9a-f:.]{2,45}\])(?::[0-9]{1,5})?", re.IGNORECASE)
SPORT_LABELS = {
    "DEFAULT": "Standaard",
    "RUNNING": "Hardlopen",
    "CYCLING": "Fietsen",
    "SWIMMING": "Zwemmen",
    "ROWING": "Roeien",
}
WORKOUT_INTENSITIES = {
    "ACTIVE": "Actief",
    "WARMUP": "Warming-up",
    "COOLDOWN": "Cooling-down",
    "REST": "Rust",
    "RECOVERY": "Herstel",
    "INTERVAL": "Interval",
    "OTHER": "Overig",
}
WORKOUT_TARGETS = {
    "SPEED": "Snelheid",
    "POWER": "Vermogen",
    "HEART_RATE": "Hartslag",
    "CADENCE": "Cadans",
    "SWIM_STROKE": "Zwemslag",
}
RUN_WARNINGS = {
    "core_measurements_missing": "Belangrijke metingen ontbreken.",
    "duration_inconsistent": "De tijdmetingen komen niet overeen.",
    "details_unavailable": "Garmin-details zijn niet beschikbaar.",
    "fit_unavailable": "Het FIT-bestand is niet beschikbaar.",
    "no_fit_records": "Er zijn geen bruikbare FIT-meetpunten gevonden.",
    "timer_events_missing": "De tijdstippen van timerwisselingen ontbreken.",
    "limited_record_coverage": "Een deel van de opname mist meetgegevens.",
    "decoupling_ineligible": "Deze opname is niet geschikt om hartslagontkoppeling te berekenen.",
}
HRV_LABELS = {
    "POOR": "Slecht",
    "LOW": "Laag",
    "UNBALANCED": "Uit balans",
    "BALANCED": "In balans",
}
DISPLAY_UNITS = {"steps": "stappen", "points": "punten", "breaths/min": "ademh./min"}
UNSUPPORTED_LABELS = {
    "training_readiness": "trainingsgereedheid",
    "training_status": "trainingsstatus",
    "acute_training_load": "acute trainingsbelasting",
    "load_focus": "focus trainingsbelasting",
    "recovery_time": "hersteltijd",
}
WEIGH_IN_LABELS = {
    "weight_kg": "Gewicht",
    "body_fat_pct": "Vetpercentage",
    "muscle_mass_kg": "Spiermassa",
}
BODY_COMPOSITION_VIEW = "body_composition"
BODY_COMPOSITION_LABEL = "Lichaamssamenstelling"
HEALTH_SYNC_DATASETS = {
    "weight": "Wegingen",
    "daily_summary": "Dagelijkse gezondheidsgegevens",
    "hrv": "HRV-geschiedenis",
    "sleep": "Slaap",
    "vo2_max": "VO₂max",
    "hrv_night": "Tijdstip nachtelijke HRV",
    "heart_rate": "Hartslag",
    "body_battery": "Body Battery",
    "pulse_ox": "SpO₂",
}
HEALTH_SECTIONS = {
    "Herstelmetingen": (
        ("hrv_nightly_average", "Nachtelijke HRV"),
        ("hrv_7_day_average", "7-daagse HRV"),
        ("hrv_baseline_balanced_low", "Ondergrens Garmin HRV"),
        ("hrv_baseline_balanced_high", "Bovengrens Garmin HRV"),
        ("hrv_status", "Garmin HRV-status"),
        ("resting_heart_rate", "Rusthartslag"),
        ("resting_or_min_heart_rate", "Rusthartslag of laagste hartslag"),
        ("resting_heart_rate_7_day_average", "7-daags gemiddelde rusthartslag"),
        ("body_battery_latest", "Laatste Body Battery"),
        ("stress_average", "Gemiddelde stress"),
    ),
    "Slaap": (
        ("sleep_duration", "Slaapduur"),
        ("sleep_score", "Slaapscore"),
        ("sleep_deep", "Diepe slaap"),
        ("sleep_light", "Lichte slaap"),
        ("sleep_rem", "REM-slaap"),
        ("sleep_awake", "Wakker"),
        ("nap_duration", "Dutjes"),
        ("sleep_respiration_average", "Ademhaling tijdens slaap"),
        ("sleep_spo2_average", "SpO₂ tijdens slaap"),
    ),
    BODY_COMPOSITION_LABEL: tuple(WEIGH_IN_LABELS.items()),
    "Dagelijkse activiteit en metingen": (
        ("steps", "Stappen"),
        ("step_goal", "Stappendoel"),
        ("step_distance", "Stapafstand"),
        ("moderate_intensity", "Matige intensiteit"),
        ("vigorous_intensity", "Hoge intensiteit"),
        ("min_heart_rate", "Laagste hartslag"),
        ("max_heart_rate", "Hoogste hartslag"),
        ("respiration_average", "Gemiddelde ademhaling"),
        ("spo2_average", "Gemiddelde SpO₂"),
        ("vo2_max_generic", "VO₂max"),
        ("vo2_max_cycling", "VO₂max voor fietsen"),
        ("vo2_max_rowing", "VO₂max voor roeien"),
    ),
}
HEALTH_TRENDS = (
    ("hrv_nightly_average", "Nachtelijke HRV", "ms", 1),
    ("resting_or_min_heart_rate", "Rusthartslag of laagste hartslag", "bpm", 1),
    ("sleep_duration", "Slaapduur", "h", 3600),
    *((key, label, WEIGH_IN_METRICS[key].unit, 1) for key, label in WEIGH_IN_LABELS.items()),
)
HEALTH_LABELS = {key: label for fields in HEALTH_SECTIONS.values() for key, label in fields}
HEALTH_LABELS.update(
    {
        "hrv_baseline_low_upper": "Bovengrens lage HRV",
        "active_energy": "Actieve calorieën",
        "stress_max": "Hoogste stress",
        "stress_high_duration": "Duur hoge stress",
        "body_battery_min": "Laagste Body Battery",
        "body_battery_max": "Hoogste Body Battery",
        "body_battery_charged": "Opgeladen Body Battery",
        "body_battery_drained": "Verbruikte Body Battery",
        "respiration_min": "Laagste ademhalingsfrequentie",
        "respiration_max": "Hoogste ademhalingsfrequentie",
        "respiration_latest": "Laatste ademhalingsfrequentie",
        "spo2_min": "Laagste SpO₂",
        "spo2_latest": "Laatste SpO₂",
        "heart_rate_daily_min": "Laagste gemeten hartslag",
        "heart_rate_daily_max": "Hoogste gemeten hartslag",
        "body_battery_report_charged": "Opgeladen Body Battery volgens dagrapport",
        "body_battery_report_drained": "Verbruikte Body Battery volgens dagrapport",
        "spo2_report_average": "Gemiddelde SpO₂ volgens dagrapport",
        "spo2_report_min": "Laagste SpO₂ volgens dagrapport",
        "spo2_report_latest": "Laatste SpO₂ volgens dagrapport",
        "spo2_7_day_average": "7-daags SpO₂-gemiddelde",
    }
)
CONDITIONS = {
    "healthy": "Werkt normaal",
    "upstream_degraded": "Garmin-verbinding beperkt",
    "stale_listing": "Garmin-controle te laat",
    "worker_cycle_failed": "Verwerkingsronde mislukt",
    "worker_stalled_or_stopped": "Verwerking gestopt of vastgelopen",
    "bootstrap_required": "Eerste import vereist",
}
LOAD_LABELS = {
    "Low": ("Laag", "low"),
    "Typical": ("Gemiddeld", "typical"),
    "High": ("Hoog", "high"),
    "Very high": ("Zeer hoog", "very-high"),
}
EFFECT_LABELS = {
    "aerobic_training_effect": "Aeroob trainingseffect",
    "anaerobic_training_effect": "Anaeroob trainingseffect",
}
ADVICE_LABELS = {
    "prioritize": (
        "Geef herstel voorrang",
        "Je hogere weekbelasting valt samen met afwijkende herstelsignalen. Stel je volgende zware training uit en kies voor rust of een korte, rustige training. Zo geef je vermoeidheid minder kans om zich op te stapelen. Kijk morgen opnieuw hoe je je voelt en hoe je herstelmetingen eruitzien.",
    ),
    "monitor": (
        "Let op je herstel",
        "Plan eerst een rustige training of rustdag. Houd bij hoe je je voelt en kijk naar je volgende metingen voordat je opnieuw intensief traint.",
    ),
    "unknown": (
        "Beperkt inzicht in belasting of herstel",
        "Gebruik je trainingsplan en hoe je je voelt. Vul ontbrekende gegevens aan via Activiteiten en Gezondheid voor een beter beeld.",
    ),
    "steady": (
        "Binnen je gebruikelijke bandbreedte",
        "Je weekbelasting en de beschikbare herstelsignalen passen bij je recente patroon. Volg je trainingsplan als je je goed voelt.",
    ),
    "light": (
        "Lager dan gebruikelijk",
        "Een rustige week kan goed passen bij herstel of taperen. Je hoeft de lagere belasting niet in te halen.",
    ),
}


def same_dashboard_origin(host: str, origins: list[str]) -> bool:
    if len(origins) != 1:
        return False
    origin = origins[0].lower()
    host = host.lower()
    for scheme, default_port in (("http", ":80"), ("https", ":443")):
        if origin in {f"{scheme}://{host}", f"{scheme}://{host.removesuffix(default_port)}"}:
            return True
    return False


def private_peer(peer: str) -> bool:
    try:
        address = ip_address(peer)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback or any(address in network for network in LAN_NETWORKS)


def retry_time(timestamp: float, zone: ZoneInfo) -> str:
    if timestamp <= datetime.now(UTC).timestamp():
        return ""
    return clock_time(datetime.fromtimestamp(timestamp, UTC).isoformat(), zone)


def system_status(
    config: Config, status: dict[str, Any], csrf: str, feedback: str, workouts: str = ""
) -> str:
    zone = ZoneInfo(config.timezone)
    progress = ""
    if status["initialized"]:
        with open_store(config.data) as store:
            progress = analysis_progress(store.analysis_progress(), store.garmin_retry_at(), zone)
    condition = status["worker"] if status["initialized"] else "bootstrap_required"
    tone = "good" if condition == "healthy" else "caution"
    counts, requests = status["counts"], status["requests"]
    tunnel = status["tunnel"]
    tunnel_label, tunnel_tone = TUNNEL_STATES[tunnel["state"]]
    cards = [
        (
            "Verwerking",
            CONDITIONS.get(condition, "Onbekend"),
            f"Laatste Garmin-controle {clock_time(status['last_successful_poll'], zone)}",
            tone,
        ),
        (
            "Opgeslagen hardloopactiviteiten",
            counts["stored"],
            f"{counts['awaiting_import']} wachten op import · {counts['awaiting_export']} wachten op export",
            "",
        ),
        (
            "MCP-tunnel",
            tunnel_label,
            f"Laatste controle {clock_time(tunnel['checked_at'], zone)}"
            if tunnel["checked_at"]
            else "De eerste tunnelcontrole is nog niet uitgevoerd. Blijft dit zo, bekijk dan de logs van de MCP-dienst.",
            tunnel_tone,
        ),
    ]
    last_report = f"Laatste succesvolle MCP-rapport {clock_time(tunnel['last_report_at'], zone)}"
    if tunnel["last_report_at"] is None:
        last_report = "Er is nog geen MCP-rapport opgevraagd."
    report_note = f'<p class="muted mcp-report">{text(last_report)}</p>'
    summary = "".join(
        f'<article class="panel"><p class="label">{text(label)}</p>'
        f'<p class="card-value {card_tone}">{text(value)}</p>'
        f'<p class="muted">{text(note)}</p>{report_note if label == "MCP-tunnel" else ""}</article>'
        for label, value, note, card_tone in cards
    )
    problems = ""
    if status["lookback_gap"]:
        gap = status["lookback_gap"]
        problems += f'<p class="message">Gemiste periode van {text(clock_time(gap["from"], zone))} tot {text(clock_time(gap["to"], zone))}.</p>'
    if status["recent_errors"]:
        errors = [
            (text(clock_time(item["at"], zone)), text(item["stage"]), text(item["code"]))
            for item in status["recent_errors"]
        ]
        problems += f'<details class="panel errors"><summary>Recente fouten ({len(errors)})</summary>{table(("Tijd", "Fase", "Fout"), errors)}</details>'
    action = progress
    if requests["details"]:
        action += '<p class="muted" role="status">Details van oudere activiteiten aangevraagd. De verwerking moet nog beginnen.</p>'
    if counts["awaiting_details"]:
        action += f'<p class="muted" role="status">Oudere hardloopactiviteiten die wachten op details: {counts["awaiting_details"]}. Open een hardloopactiviteit om de status te zien.</p>'
    message = f'<p class="message" role="status">{text(feedback)}</p>' if feedback else ""
    return layout(
        "Status",
        '<div class="heading"><h1>Status en imports</h1><a class="button secondary" href="/status">Vernieuwen</a></div>'
        f'{message}<section class="cards" aria-label="Status van de verwerking">{summary}</section>{sync_panel(status, csrf, zone)}{workouts}{problems}'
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
    sport: str = "",
    sports: dict[str, tuple[str, ...]] | None = None,
) -> str:
    zone = ZoneInfo(config.timezone)
    sports = sports or {}
    runs = []
    analysis_ids: set[int] = set()
    if status["initialized"]:
        with open_store(config.data) as store:
            runs = store.recent_activities(
                page_size + 1,
                (page - 1) * page_size,
                data_quality,
                include_other=True,
                kinds=sports.get(sport, ()),
            )
            analysis_ids = store.activity_analysis_ids({run["id"] for run in runs[:page_size]})
    rows = []
    for run in runs[:page_size]:
        data = json.loads(run["metrics"])
        start = datetime.fromtimestamp(run["started"], UTC).isoformat()
        speed = pace(data.get("speed_mps")) if run["is_run"] else None
        name = activity_name(run["kind"])
        path = "runs" if run["is_run"] else "activities"
        quality = "Volledig"
        if run["enriching"]:
            quality = "Details in wachtrij"
        elif run["summary_only"]:
            quality = "Alleen samenvatting"
        elif run["partial"]:
            quality = "Gedeeltelijk"
        rows.append(
            (
                f'<a class="run-link" href="/{path}/{run["id"]}">{text(name)}</a>'
                + (analysis_link(f"/{path}/{run['id']}") if run["id"] in analysis_ids else ""),
                text(clock_time(start, zone)),
                distance(data.get("distance_m")),
                duration(data.get("timer_s")),
                per_km(speed),
                f'<span class="pill">{quality}</span>' if quality != "Volledig" else quality,
            )
        )
    recent = (
        table(
            *relevant_columns(("Activiteit", "Start", "Afstand", "Tijd", "Tempo", "Gegevens"), rows)
        )
        if rows
        else '<p class="empty muted">Geen activiteiten op deze pagina.</p>'
    )
    view = f"size={page_size}&amp;quality={data_quality}" + (f"&amp;sport={sport}" if sport else "")
    previous = f'<a href="/activities?page={page - 1}&amp;{view}">Vorige</a>' if page > 1 else ""
    following = (
        f'<a href="/activities?page={page + 1}&amp;{view}">Volgende</a>'
        if len(runs) > page_size and page < 10000
        else ""
    )
    pagination = (
        f'<nav class="pagination" aria-label="Activiteitspagina’s">{previous}<span>Pagina {page}</span>{following}</nav>'
        if previous or following
        else ""
    )
    message = f'<p class="message" role="status">{text(feedback)}</p>' if feedback else ""
    quality_options = select_options(DATA_FILTERS.items(), data_quality)
    size_options = select_options(((size, str(size)) for size in PAGE_SIZES), page_size)
    return layout(
        "Activiteiten",
        f"""<div class="heading"><h1>Activiteiten</h1><a class="button secondary" href="/activities?page={page}&amp;{view}">Vernieuwen</a></div>
{message}
<section class="panel activity"><div class="heading"><h2>Recente activiteiten</h2>
<form class="controls" method="get" action="/activities">{sport_select(sports, sport)}<label>Gegevens <select name="quality">{quality_options}</select></label>
<label>Rijen <select name="size">{size_options}</select></label><button class="secondary" type="submit">Toepassen</button></form></div>
{recent}{pagination}<p class="muted"><a href="/status#garmin-imports">Geschiedenis importeren en analysevoortgang</a></p></section>""",
    )


def select_options(choices: Iterable[tuple[str | int, str]], selected: str | int) -> str:
    return "".join(
        f'<option value="{text(value)}"{" selected" if value == selected else ""}>{text(label)}</option>'
        for value, label in choices
    )


def health_window(
    value: str, period: str, today: date, *, allow_any_window: bool = False
) -> tuple[date, int]:
    end = date.fromisoformat(value)
    days = int(period)
    allowed = 1 <= days <= 366 if allow_any_window else days in HEALTH_WINDOWS
    if value != end.isoformat() or end > today or str(days) != period or not allowed:
        raise ValueError("invalid_health_window")
    return end, days


def health_value(value: object, unit: str) -> str:
    if isinstance(value, str):
        return text(HRV_LABELS.get(value, value))
    if not isinstance(value, int | float):
        return "—"
    if unit == "s":
        hours, minutes = divmod(round(value / 60), 60)
        unit = "h" if language.get() == "en" else "u"
        return f"{hours} {unit} {minutes:02d} min"
    if unit == "m":
        return distance(value)
    if unit == "score_0_100":
        return f"{value:.0f} / 100"
    return measure(value, DISPLAY_UNITS.get(unit, unit), 0 if value == int(value) else 1)


def health_url(day: date, period: str | int, metric: str = "") -> str:
    parameter = "days" if isinstance(period, int) else "period"
    return f"/health?date={day.isoformat()}&{parameter}={period}" + (
        f"&metric={metric}" if metric else ""
    )


def health_archive(config: Config, selected: date, today: date, metric: str) -> str:
    months = []
    composition = metric == BODY_COMPOSITION_VIEW
    if (config.data / "analyzer.sqlite3").is_file():
        with open_store(config.data) as store:
            months = store.health_months(
                config.timezone,
                today.isoformat(),
                "" if composition else metric,
                dataset="weight" if composition else "",
            )
    if months:
        rows = []
        for row in months:
            month = date.fromisoformat(row["month"] + "-01")
            rows.append(
                (
                    f'<a href="{text(health_url(month, "month", metric))}">{display_month(month)}</a>',
                    str(row["measured_days"]),
                    display_date(date.fromisoformat(row["first_day"])),
                    display_date(date.fromisoformat(row["last_day"])),
                )
            )
        content = table(("Maand", "Meetdagen", "Eerste meetdag", "Laatste meetdag"), rows)
    else:
        content = '<p class="muted">Er zijn nog geen metingen opgeslagen. <a href="/status#archive">Bekijk de geschiedenisimport</a>.</p>'
    context = ""
    if metric:
        label = BODY_COMPOSITION_LABEL if composition else HEALTH_LABELS[metric]
        context = f'<p class="muted">{text(label)} · <a href="{text(health_url(selected, "archive"))}">Alle metingen</a></p>'
    return layout(
        "Gezondheidsarchief",
        f'<h1 class="heading">Gezondheidsarchief</h1>{period_picker("/health", "archive", selected, today, None, filters={"metric": metric})}'
        f'<section class="panel" id="health-archive"><h2>Opgeslagen maanden</h2>{context}{content}</section>',
    )


def body_composition_detail(
    history: dict[date, dict[str, Any]],
    selected: date,
    period: str | int,
    reference: dict[date, dict[str, Any]],
    cache: Cache,
) -> str:
    start, end = next(iter(history)), next(reversed(history))
    dates = [health_url(day, "day", BODY_COMPOSITION_VIEW) for day in history]
    charts = []
    has_gaps = False
    for metric, label in WEIGH_IN_LABELS.items():
        points = [values.get(metric) for values in history.values()]
        has_gaps |= reading_gap(points)
        charts.append(
            health_chart(
                label,
                WEIGH_IN_METRICS[metric].unit,
                {
                    "points": points,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "links": dates,
                },
                health_url(selected, period, metric),
            )
        )
    rows = [
        (
            f'<a href="{text(health_url(day, "day", BODY_COMPOSITION_VIEW))}">{display_date(day)}</a>',
            *(health_value(values.get(key), WEIGH_IN_METRICS[key].unit) for key in WEIGH_IN_LABELS),
        )
        for day, values in reversed(history.items())
    ]
    readings = table(("Datum", *WEIGH_IN_LABELS.values()), rows)
    changes = []
    for metric, label in WEIGH_IN_LABELS.items():
        unit = WEIGH_IN_METRICS[metric].unit
        measured = [
            (day, values[metric]) for day, values in sorted(reference.items()) if metric in values
        ]
        if not measured:
            continue
        day, value = measured[-1]
        prior = []
        for days in (30, 90):
            anchor = previous_date(day, days)
            earlier = next(
                (
                    reading
                    for dated, reading in reversed(measured)
                    if dated <= anchor and (anchor - dated).days <= 14
                ),
                None,
            )
            prior.append(
                f"{format_number(value - earlier, 1)} {'procentpunt' if unit == '%' else unit}"
                if earlier is not None
                else "—"
            )
        recent = [number for dated, number in measured if dated >= previous_date(day, 29)]
        changes.append(
            (
                label,
                display_date(day),
                health_value(value, unit),
                health_value(mean(recent), unit),
                *prior,
            )
        )
    comparison = (
        table(
            (
                "Meting",
                "Datum",
                "Laatste waarde",
                "Gemiddeld over 30 dagen",
                "Verschil na 30 dagen",
                "Verschil na 90 dagen",
            ),
            changes,
        )
        if changes
        else ""
    )
    fat_mass: list[float | None] = []
    for day in history:
        entry = cache.get((day, "weight"))
        row = entry[1] if entry else None
        weight_at = weigh_in_time(row, "weight_kg") if row else None
        values = row["values"] if row else {}
        fat_mass.append(
            values["weight_kg"] * values["body_fat_pct"] / 100
            if row
            and weight_at
            and weight_at == weigh_in_time(row, "body_fat_pct")
            and "weight_kg" in values
            and "body_fat_pct" in values
            else None
        )
    fat_chart = chart_series("Afgeleide vetmassa", "kg", list(history), fat_mass)
    if fat_chart:
        fat_chart = f'<details><summary>Afgeleide vetmassa</summary>{fat_chart}<p class="muted chart-note">Gewicht × vetpercentage uit dezelfde weging.</p></details>'
    return f"""<section class="panel">
{comparison}
<p class="muted chart-note">Wijs een meetdatum aan, tik op de grafiek of gebruik de pijltjestoetsen om de drie waarden op dezelfde dag te bekijken.</p>
<div class="composition-charts" data-linked-health-charts>{"".join(charts)}</div>
{GAP_NOTE if has_gaps else ""}
<details><summary>Dagelijkse metingen</summary>{readings}</details>{fat_chart}</section>"""


def reading_gap(points: list[float | None]) -> bool:
    observed = [index for index, value in enumerate(points) if value is not None]
    return bool(observed and observed[-1] - observed[0] + 1 > len(observed))


GAP_NOTE = (
    '<p class="muted chart-note">Stippellijnen verbinden meetpunten over dagen zonder meting.</p>'
)


def daily_timeline(
    day: date, zone: ZoneInfo, cache: Cache, dataset: str, sessions: list[sqlite3.Row]
) -> str:
    entry = cache.get((day, dataset))
    readings = entry[1]["series"].get(dataset) if entry and entry[1] else None
    if not readings:
        return '<p class="muted">Voor deze datum zijn geen metingen met tijdstip opgeslagen.</p>'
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
        return '<p class="muted">Voor deze datum zijn geen metingen met tijdstip opgeslagen.</p>'
    markers = [
        [
            (row["started"] - start) / 300,
            f"/{'runs' if row['is_run'] else 'activities'}/{row['id']}",
        ]
        for row in sessions
    ]
    return health_chart(
        "Gemeten gedurende de dag",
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
    period: str | int,
    zone: ZoneInfo,
    cache: Cache,
    history: dict[date, dict[str, Any]],
    sessions: list[sqlite3.Row],
    definitions: dict[str, dict[str, str]],
) -> str:
    label = HEALTH_LABELS[metric]
    key_unit = definitions[metric]["unit"]
    divisor = 3600 if key_unit == "s" else 1
    day_period = period if isinstance(period, int) else "day"
    unit = {"s": "h", "category": "", "score_0_100": "score / 100"}.get(
        key_unit, DISPLAY_UNITS.get(key_unit, key_unit)
    )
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
            "links": [health_url(day, day_period, metric) for day in history],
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
            data["overlayLabels"] = ["7-daags HRV-gemiddelde", "Ondergrens", "Bovengrens"]
            note += '<p class="muted chart-note">Goud toont het 7-daags HRV-gemiddelde. De blauwgrijze lijnen tonen je persoonlijke Garmin-referentiewaarden.</p>'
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
                    "links": [health_url(day, day_period, metric) for day in history],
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
                "Slaapfasen",
                "h",
                {
                    "points": [sum(stage) if stage is not None else None for stage in stages],
                    "stacks": stages,
                    "start": next(iter(history)).isoformat(),
                    "end": end.isoformat(),
                    "links": [health_url(day, day_period, metric) for day in history],
                },
            )
            chart += '<p class="muted">Diepe slaap is blauw, lichte slaap groen, REM-slaap paars en wakkere tijd goud.</p>'
    rows = [
        (
            f'<a href="{text(health_url(day, day_period, metric))}">{display_date(day)}</a>',
            *(health_value(row.get(key), definitions[key]["unit"]) for key in keys),
        )
        for day, row in reversed(history.items())
    ]
    content = table(("Datum", *(HEALTH_LABELS[key] for key in keys)), rows)
    timeline = ""
    if (period == "day" or isinstance(period, int)) and (
        metric.startswith("resting_")
        or metric in {"min_heart_rate", "max_heart_rate", "body_battery_latest"}
    ):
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
            timeline += table(("Activiteit op deze dag", "Start"), links)
    return f'<section class="panel" id="metric-history"><h2>{text(label)} door de tijd</h2>{chart}{note}{timeline}{content}</section>'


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
            "running": "Gezondheidssynchronisatie bezig.",
            "waiting": "Gezondheidssynchronisatie gepauzeerd. Deze wordt automatisch hervat.",
        }.get(state, "Gezondheidssynchronisatie staat in de wachtrij.")
        if retry := retry_time(summary.get("retry_at", 0), zone) or backoff:
            message += f" Volgende poging na {retry}."
        message += " Vernieuw de pagina om de voortgang te zien."
    elif state == "partial" or summary.get("warnings"):
        message = (
            "Gezondheidssynchronisatie afgerond met waarschuwingen. Bekijk de melding voor details."
        )
    elif summary:
        message = "Gezondheidssynchronisatie voltooid."
    else:
        message = "Hier zie je welke gegevens voor de gekozen periode lokaal beschikbaar zijn."
    if summary.get("at"):
        message += f" Laatste controle {clock_time(summary['at'], zone)}."
    elif last_fetch := max((entry[0] for entry in cache.values()), default=0):
        checked_at = datetime.fromtimestamp(last_fetch, UTC).isoformat()
        message += f" Laatste controle in dit overzicht {clock_time(checked_at, zone)}."
    warnings = ", ".join(summary.get("warnings", []))
    rows = []
    fields = [("weight", key, label) for key, label in WEIGH_IN_LABELS.items()]
    fields += [(dataset, "", label) for dataset, label in HEALTH_SYNC_DATASETS.items()]
    sync_started = summary.get("started_at", now.timestamp()) if pending else None
    for dataset, key, label in fields:
        checked_days = days if dataset in HISTORY_DATASETS else [end]
        errors = summary.get("errors", {}).get(dataset, {})
        counts = dict.fromkeys(
            ("Opgeslagen", "Geen gegevens ontvangen", "In wachtrij", "Ongecontroleerd", "Fout"), 0
        )
        selected = ""
        last_saved = ""
        for day in checked_days:
            entry = cache.get((day, dataset))
            payload = entry[1] if entry else None
            needs_check = needs_health_check(
                entry, dataset, day, today, now.timestamp(), sync_started
            )
            if payload and (not key or key in payload["values"]):
                status = "Opgeslagen"
                last_saved = display_date(day)
            elif pending and needs_check:
                status = "In wachtrij"
            elif day.isoformat() in errors:
                status = "Fout"
            elif entry is None or (
                key and payload and payload.get("weigh_in_version") != WEIGH_IN_VERSION
            ):
                status = "Ongecontroleerd"
            else:
                status = "Geen gegevens ontvangen"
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
            "Meting of gegevenssoort",
            "Dagen",
            "Opgeslagen",
            "Geen gegevens ontvangen",
            "In wachtrij",
            "Ongecontroleerd",
            "Fout",
            "Gekozen datum",
            "Laatst opgeslagen",
        ),
        rows,
    )
    warning_view = f'<p class="muted">{text(warnings)}</p>' if warnings else ""
    expanded = " open" if pending or warnings else ""
    return f"""<section class="panel" id="health-sync"><h2>Status gezondheidssynchronisatie</h2>
<p role="status">{text(message)}</p>{warning_view}
<details{expanded}><summary>Dekking per gegevenssoort</summary>{coverage}</details></section>"""


def period_health_value(
    key: str, unit: str, readings: list[tuple[date, Any]], *, daily: bool
) -> tuple[Any, str]:
    latest = readings[-1][1]
    if daily:
        return latest, "Gemeten"
    if (
        key in WEIGH_IN_METRICS
        or key.startswith(("vo2_max_", "hrv_baseline_"))
        or unit == "category"
    ):
        return latest, "Laatste"
    values = [value for _, value in readings]
    if key in {
        "steps",
        "step_distance",
        "moderate_intensity",
        "vigorous_intensity",
        "active_energy",
    }:
        return sum(values), "Totaal"
    return mean(values), "Gemiddelde"


def health_measurements(
    history: dict[date, dict[str, Any]],
    selected: date,
    period: str | int,
    ready: bool,
    definitions: dict[str, dict[str, str]],
) -> str:
    daily = period == "day" or isinstance(period, int)
    window = {selected: history[selected]} if daily else history
    available = {key for values in window.values() for key in values}
    composition_period = "month" if period == "day" else period
    composition_link = (
        f'<a href="{text(health_url(selected, composition_period, BODY_COMPOSITION_VIEW))}">'
        f"{BODY_COMPOSITION_LABEL}</a>"
    )
    if not available:
        if not ready:
            message = "Na de eerste Garmin-import kun je gezondheidsgegevens synchroniseren."
        elif daily:
            message = "Voor deze datum zijn geen Garmin-metingen opgeslagen."
        else:
            message = "Voor deze periode zijn geen Garmin-metingen opgeslagen."
        return f'<div class="panel empty"><p>{message}</p><p>{composition_link}</p></div>'

    def summary(key: str) -> tuple[str, str]:
        readings = [(day, values[key]) for day, values in window.items() if key in values]
        if not readings:
            return "—", ""
        unit = definitions[key]["unit"]
        value, basis = period_health_value(key, unit, readings, daily=daily)
        if daily:
            return health_value(value, unit), ""
        note = f"{basis} · {len(readings)} meetdagen"
        if basis == "Laatste":
            note += f" · {display_date(readings[-1][0])}"
        return health_value(value, unit), f'<span class="muted summary-note">{text(note)}</span>'

    panels = []
    unmeasured = []
    for title, fields in HEALTH_SECTIONS.items():
        items = []
        missing = []
        for key, label in fields:
            link = f'<a href="{text(health_url(selected, period, key))}">{text(label)}</a>'
            if key not in available:
                # Not recorded in this window; keep the detail page reachable without an empty card.
                missing.append(link)
                continue
            value, note = summary(key)
            items.append(f"<div><dt>{link}</dt><dd>{value}{note}</dd></div>")
        heading = composition_link if title == BODY_COMPOSITION_LABEL else text(title)
        if not items:
            unmeasured.append(f"<span>{heading}</span>")
            continue
        absent = (
            f'<p class="muted chart-note health-missing">Geen meting in deze periode: {", ".join(missing)}</p>'
            if missing
            else ""
        )
        panels.append(
            f'<section class="panel"><h2>{heading}</h2><dl class="metrics">{"".join(items)}</dl>{absent}</section>'
        )
    if unmeasured:
        panels.append(
            f'<p class="muted chart-note health-missing">Geen metingen in deze periode voor {", ".join(unmeasured)}.</p>'
        )
    shown = {key for fields in HEALTH_SECTIONS.values() for key, _ in fields}
    other = []
    for key in definitions:
        if key in available and key not in shown:
            value, note = summary(key)
            other.append(
                (
                    f'<a href="{text(health_url(selected, period, key))}">{text(HEALTH_LABELS[key])}</a>',
                    f"{value}{note}",
                )
            )
    if other:
        panels.append(
            f'<details class="panel"><summary>Meer opgeslagen metingen</summary>{table(("Meting", "Waarde"), other)}</details>'
        )
    return "".join(panels)


def health_overview(
    config: Config,
    selected_date: date,
    period: str | int,
    csrf: str,
    metric: str = "",
    view: str = "",
) -> str:
    zone = ZoneInfo(config.timezone)
    now = utcnow()
    today = now.astimezone(zone).date()
    composition = metric == BODY_COMPOSITION_VIEW
    legacy = isinstance(period, int)
    start, stop = period_bounds(period, selected_date)
    end = min(today, stop - timedelta(days=1))
    title = period_title(period, start, stop)
    day_period = period if legacy else "day"
    days = (end - start).days + 1
    cache: Cache = {}
    context: Cache = {}
    summary: dict[str, Any] = {}
    backoff = ""
    ready = False
    latest_weight = None
    sessions: list[sqlite3.Row] = []
    if (config.data / "analyzer.sqlite3").is_file():
        with open_store(config.data) as store:
            ready = store.meta("initialized") is not None
            cache = read_health_cache(store, config.timezone, start, end)
            context_start = previous_date(end, 120 if composition else 45)
            context = (
                cache
                if start <= context_start
                else {
                    **read_health_cache(
                        store, config.timezone, context_start, previous_date(start, 1)
                    ),
                    **cache,
                }
            )
            if metric in ("", "weight_kg"):
                latest_weight = store.latest_weight(config.timezone, end.isoformat())
            summary = json.loads(store.meta("health_sync_result") or "{}")
            backoff = retry_time(store.garmin_retry_at(), zone)
            if metric and not composition and (period == "day" or legacy):
                sessions = store.activities_between(
                    datetime.combine(end, time.min, zone).timestamp(),
                    datetime.combine(end + timedelta(days=1), time.min, zone).timestamp(),
                )

    history: dict[date, dict[str, Any]] = {day: {} for day in calendar_days(start, end)}
    for (day, _dataset), (_, recorded) in cache.items():
        if recorded:
            history[day].update(recorded["values"])
    definitions = metric_definitions(tuple(DATASETS))
    has_day_details = (
        ready
        and (period == "day" or legacy)
        and end < today
        and definitions.get(metric, {}).get("dataset") in DETAIL_DATASETS
    )
    detail_pending = has_day_details and health_request_path(config.data, end, 1).is_file()
    status_days = (
        1
        if has_day_details
        and (
            detail_pending or (summary.get("days") == 1 and summary.get("date") == end.isoformat())
        )
        else days
    )
    try:
        request_id = health_request_path(config.data, end, status_days).stat().st_mtime_ns
    except FileNotFoundError:
        request_id = None
    pending = request_id is not None
    if (
        summary.get("date") != end.isoformat()
        or summary.get("days") != status_days
        or (pending and summary.get("request_id") != request_id)
    ):
        summary = {}
    status = (
        health_sync_panel(
            cache, previous_date(end, status_days - 1), end, now, zone, pending, summary, backoff
        )
        if ready and status_days <= max(HEALTH_WINDOWS)
        else ""
    )
    other_sync = ""
    if ready and not pending and (request := next_health_request(config.data)):
        _, request_day, request_days = request
        request_url = text(health_url(request_day, request_days))
        other_sync = (
            '<p class="muted chart-note" role="status">Gezondheidssynchronisatie staat in de wachtrij '
            f'voor een andere periode. <a href="{request_url}#health-sync">Bekijk de voortgang</a>.</p>'
        )

    weight = ""
    if metric in ("", "weight_kg"):
        weight_link = text(health_url(selected_date, period, "weight_kg"))
        heading = "Laatst opgeslagen weging"
        if not metric:
            heading = f'<a href="{weight_link}">{heading}</a>'
        if latest_weight is not None:
            reading_data = json.loads(latest_weight["payload"])
            weigh_in = reading_data["values"]
            reading = health_value(weigh_in["weight_kg"], "kg")
            measured_day = date.fromisoformat(latest_weight["day"])
            reading_url = text(health_url(measured_day, day_period, "weight_kg"))
            weight_note = ""
            if legacy or period == "day":
                if measured_day != end:
                    weight_note = "Voor deze datum is geen weging opgeslagen."
            elif measured_day < start:
                weight_note = "Deze weging valt vóór de gekozen periode."
            composition_metrics = "".join(
                f'<div><dt><a href="{text(health_url(measured_day, day_period, key))}">{label}</a></dt>'
                f"<dd>{health_value(weigh_in[key], definitions[key]['unit'])}"
                f'<span class="muted summary-note">{text(clock_time(weigh_in_time(reading_data, key), zone))}</span></dd></div>'
                for key, label in WEIGH_IN_LABELS.items()
                if key != "weight_kg" and key in weigh_in
            )
            metrics_view = (
                f'<dl class="metrics">{composition_metrics}</dl>' if composition_metrics else ""
            )
            weight = f'<section class="panel"><h2>{heading}</h2><p class="card-value">{reading}</p><p class="muted"><a href="{reading_url}">{display_date(measured_day)}</a> {weight_note}</p>{metrics_view}</section>'
        else:
            weight = f'<section class="panel"><h2>{heading}</h2><p class="muted">Tot en met de gekozen datum is geen weging opgeslagen.</p></section>'

    panels = (
        health_measurements(history, selected_date, period, ready, definitions)
        if not metric
        else ""
    )
    if not metric and any("weight_kg" in row for row in history.values()):
        # The body composition section already shows the weigh-ins of this period.
        weight = ""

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
                    "links": [health_url(day, day_period, key) for day in history],
                },
                health_url(selected_date, period, key),
            )
    trends = ""
    if any(history.values()):
        rows = [
            (
                f'<a href="{text(health_url(day, day_period))}">{display_date(day)}</a>',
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
                "Datum",
                "HRV",
                "Rusthartslag of laagste hartslag",
                "Slaap",
                "Slaapscore",
                "Stress",
                "Stappen",
                *WEIGH_IN_LABELS.values(),
            ),
            rows,
        )
        trends = f"""<section class="panel"><h2>Trends</h2><div class="health-charts">{charts}</div>
{GAP_NOTE if has_gaps else ""}
<details{" open" if not charts else ""}><summary>Dagelijkse metingen</summary>{readings}</details></section>
"""

    recent_pending = health_request_path(config.data, today, RECENT_HEALTH_DAYS).is_file()
    recent_link = text(health_url(today, RECENT_HEALTH_DAYS))
    sync = (
        f'''<form method="post" action="/health/update"><input type="hidden" name="csrf" value="{text(csrf)}">
<button type="submit"{" disabled" if recent_pending else ""}>Nu bijwerken</button></form>'''
        if ready
        else ""
    )
    sync_note = (
        f'<p class="muted chart-note">Nu bijwerken controleert de afgelopen {RECENT_HEALTH_DAYS} dagen. '
        f'<a href="{recent_link}#health-sync">Recente synchronisatie</a> · '
        '<a href="/status#archive">Geschiedenis importeren</a></p>'
        if ready
        else ""
    )
    day_detail = (
        f'''<form class="form-actions" method="post" action="/health/sync"><input type="hidden" name="csrf" value="{text(csrf)}">
<input type="hidden" name="date" value="{end.isoformat()}"><input type="hidden" name="days" value="1">
<input type="hidden" name="metric" value="{text(metric)}">
<button class="secondary" type="submit"{" disabled" if detail_pending else ""}>Dagdetails ophalen</button></form>'''
        if has_day_details
        else ""
    )
    unsupported = ", ".join(UNSUPPORTED_LABELS[name] for name in UNSUPPORTED_METRICS)
    groups = (
        '<nav class="tabs health-groups" aria-label="Gezondheidsweergaven">'
        + "".join(
            (
                f'<a href="{text(health_url(selected_date, period))}"{" aria-current=page" if not view and not metric else ""}>Overzicht</a>',
                f'<a href="{text(health_url(selected_date, period))}&amp;view=recovery"{" aria-current=page" if view == "recovery" else ""}>Herstel</a>',
                f'<a href="{text(health_url(selected_date, period))}&amp;view=sleep"{" aria-current=page" if view == "sleep" else ""}>Slaap</a>',
                f'<a href="{text(health_url(selected_date, period, BODY_COMPOSITION_VIEW))}"{" aria-current=page" if composition else ""}>Lichaamssamenstelling</a>',
            )
        )
        + "</nav>"
    )
    context_days = health_days(context)
    recovery = f'<section class="panel"><h2>Herstel</h2>{recovery_overview(context_days, end, expanded=view == "recovery")}</section>'
    content = f"{recovery}{weight}{panels}{trends}"
    if view == "recovery":
        content = recovery + health_group_charts(
            history,
            (
                ("hrv_nightly_average", "Nachtelijke HRV", "ms", 1),
                ("resting_heart_rate", "Rusthartslag", "bpm", 1),
                ("stress_average", "Stress", "", 1),
                ("body_battery_latest", "Body Battery", "", 1),
            ),
        )
    if view == "sleep":
        content = sleep_overview(history, context, zone) + health_group_charts(
            history,
            (
                ("sleep_duration", "Slaapduur", "h", 3600),
                ("sleep_score", "Slaapscore", "", 1),
                ("sleep_deep", "Diepe slaap", "h", 3600),
                ("sleep_rem", "REM-slaap", "h", 3600),
            ),
        )
    if composition:
        content = body_composition_detail(history, selected_date, period, context_days, cache)
    elif metric:
        content = weight + health_metric_detail(
            metric, end, period, zone, cache, history, sessions, definitions
        )
    back = (
        f'<a class="back" href="{text(health_url(selected_date, period))}">Alle gezondheidsmetingen</a>'
        if metric
        else ""
    )
    controls = period_picker(
        "/health",
        period,
        selected_date,
        today,
        (start, stop),
        filters={"metric": metric, "view": view},
        actions=(
            f'<a href="{text(comparison_url(period, selected_date))}">Periodes vergelijken</a>'
            f'<a href="{text(health_url(selected_date, "archive", metric))}">Volledige historie</a>'
        ),
    )
    heading = BODY_COMPOSITION_LABEL if composition else "Gezondheid en herstel"
    main = f"{content}{status}"
    return layout(
        "Gezondheid",
        f'''{back}<div class="heading"><div><h1>{heading}</h1><p class="muted">{text(title)}</p></div><a class="button secondary" href="{text(health_url(selected_date, period, metric))}">Vernieuwen</a></div>
{groups}{controls}
{main}<details class="panel"><summary>Synchronisatie en beschikbare gegevens</summary>{sync}{sync_note}{other_sync}{day_detail}
<p class="muted">De Garmin Personal API levert geen gegevens voor {text(unsupported)}.</p></details>''',
    )


def health_group_charts(
    history: dict[date, dict[str, Any]], metrics: Sequence[tuple[str, str, str, int]]
) -> str:
    dates = list(history)
    charts = "".join(
        chart_series(
            label,
            unit,
            dates,
            [history[day][key] / divisor if key in history[day] else None for day in dates],
        )
        for key, label, unit, divisor in metrics
    )
    return (
        f'<section class="panel"><div class="health-charts">{charts}</div></section>'
        if charts
        else '<p class="panel muted">Geen metingen in deze periode.</p>'
    )


def sleep_overview(history: dict[date, dict[str, Any]], context: Cache, zone: ZoneInfo) -> str:
    durations = [row["sleep_duration"] for row in history.values() if "sleep_duration" in row]
    scores = [row["sleep_score"] for row in history.values() if "sleep_score" in row]
    timings = []
    for day in history:
        entry = context.get((day, "sleep"))
        if entry and entry[1]:
            ordered = entry[1].get("timestamps", {})
            if ordered.get("sleep_start") and ordered.get("sleep_end"):
                begin, end = [
                    parse_time(ordered[key]).astimezone(zone)
                    for key in ("sleep_start", "sleep_end")
                ]
                timings.append((day, begin, end))
    variation = None
    if len(durations) >= 5:
        middle = median(durations)
        variation = median(abs(value - middle) for value in durations)
    stats = kpi_strip(
        (
            (
                "Gemiddelde slaap",
                health_value(mean(durations) if durations else None, "s"),
                f"{len(durations)} nachten",
            ),
            (
                "Gemiddelde score",
                health_value(mean(scores) if scores else None, "score_0_100"),
                "Garmin",
            ),
            (
                "Gebruikelijk verschil in duur",
                health_value(variation, "s"),
                "Mediaan t.o.v. gebruikelijke nachtlengte",
            ),
            (
                "Laatste slaaptijden",
                f"{timings[-1][1]:%H:%M}–{timings[-1][2]:%H:%M}" if timings else "—",
                "Lokale tijd",
            ),
        )
    )
    schedule = ""
    if timings:
        schedule = (
            "<details><summary>Slaaptijden</summary>"
            + table(
                ("Datum", "Naar bed", "Wakker"),
                [
                    (display_date(day), f"{begin:%H:%M}", f"{end:%H:%M}")
                    for day, begin, end in reversed(timings)
                ],
            )
            + "</details>"
        )
    return f'<section class="panel"><h2>Slaapduur en regelmaat</h2>{stats}{schedule}<p class="muted chart-note">Slaapscores en fasen zijn schattingen van Garmin.</p></section>'


def archive_panel(status: dict[str, Any], csrf: str, zone: ZoneInfo) -> str:
    report = status.get("archive_result") or {}
    queued = status.get("archive_queued", False)
    state = str(report.get("state", ""))
    activity_and_health = ""
    message = "Importeer eenmalig activiteitssamenvattingen en dagelijkse gezondheidsmetingen van de afgelopen drie jaar."
    button = "3 jaar importeren"
    if report:
        start, end = (date.fromisoformat(report[key]) for key in ("start", "end"))
        count = (end - start).days + 1
        checked = count - (date.fromisoformat(report["activities_until"]) - start).days
        rows = [
            (
                text(HEALTH_SYNC_DATASETS[dataset]),
                format_number(values["saved"]),
                format_number(values["empty"]),
                format_number(values["unchecked"]),
            )
            for dataset, values in report["health"].items()
        ]
        activity_and_health = (
            f"<p>{display_date(start)} t/m {display_date(end)}</p>"
            f"<p>Activiteiten · {format_number(checked)} van {format_number(count)} kalenderdagen gecontroleerd. "
            f"{format_number(report['activities_added'])} samenvattingen toegevoegd.</p>"
            + table(("Gegevenssoort", "Opgeslagen", "Geen meting", "Te controleren"), rows)
        )
        errors = [
            f"{HEALTH_SYNC_DATASETS[dataset]} · {code}"
            for dataset, code in report.get("health_errors", {}).items()
            if report["health"][dataset]["unchecked"]
        ]
        if errors:
            activity_and_health += f'<p class="muted">{text(", ".join(errors))}</p>'
        if error := report.get("activities_error"):
            activity_and_health += f'<p class="muted">Activiteiten · {text(error)}</p>'
        if warnings := ", ".join(report["warnings"]):
            activity_and_health += f'<p class="muted">Garmin-melding · {text(warnings)}</p>'
        message = {
            "running": "De geschiedenis wordt opgehaald. Vernieuw de pagina voor de voortgang.",
            "waiting": "De import is gepauzeerd en gaat automatisch verder.",
            "partial": "De import is afgerond met openstaande gegevens. Je kunt deze opnieuw laten controleren.",
            "complete": "De import is voltooid. Opgeslagen gegevens zijn direct beschikbaar.",
        }.get(state, message)
        if state == "waiting" and (retry := retry_time(report["retry_at"], zone)):
            message += f" Volgende poging na {retry}."
        if state == "partial":
            button = "Ontbrekende gegevens opnieuw proberen"
    if queued and state in {"", "partial"}:
        message = "De geschiedenisimport staat in de wachtrij."
    form = (
        f'<form class="form-actions" method="post" action="/archive">'
        f'<input type="hidden" name="csrf" value="{text(csrf)}"><button type="submit">{button}</button></form>'
        if not queued and state != "complete"
        else ""
    )
    return f"""<div id="archive"><h3>Geschiedenis importeren</h3><p role="status">{text(message)}</p>
{activity_and_health}{form}<p class="muted">Dagdetails zoals hartslag haal je per datum op.</p></div>"""


def analysis_progress(progress: dict[str, Any], garmin_retry_at: float, zone: ZoneInfo) -> str:
    if not progress["total"]:
        return '<p class="muted">Er zijn nog geen activiteiten om te analyseren.</p>'
    message = (
        "Alle activiteiten hebben een trainingsanalyse."
        if not progress["remaining"]
        else "Ontbrekende trainingsanalyses worden automatisch aangevuld, nieuwste activiteiten eerst."
    )
    notes = []
    if progress["failed"] and (retry := retry_time(progress["retry_at"] or 0, zone)):
        notes.append(f"Tijdelijk mislukte analyses worden opnieuw geprobeerd na {retry}.")
    if progress["remaining"] and (retry := retry_time(garmin_retry_at, zone)):
        notes.append(f"Garmin-aanvragen worden hervat na {retry}.")
    rows = [
        tuple(format_number(progress[key]) for key in ("total", "complete", "remaining", "failed"))
    ]
    return (
        f'<p role="status">{text(message)}</p>'
        + table(("Activiteiten", "Verwerkt", "Te gaan", "Tijdelijk mislukt"), rows)
        + "".join(f'<p class="muted">{text(note)}</p>' for note in notes)
    )


def history_panel(status: dict[str, Any], csrf: str, zone: ZoneInfo, details: str) -> str:
    if not status["initialized"]:
        return ""
    waiting = status["requests"]["history"]
    last = status["history_request_result"]
    note = ""
    if waiting:
        note = f"Een import van {max(waiting)} dagen staat in de wachtrij."
    if last is not None:
        when = clock_time(last["at"], zone)
        unit = "activiteit" if last["added"] == 1 else "activiteiten"
        outcome = (
            f"Importfout {last['error']}"
            if last["error"]
            else f"{last['added']} {unit} toegevoegd uit {last['days']} dagen"
        )
        note = f"{note} {outcome} · {when}".strip()
    return f"""<section class="panel" id="garmin-imports"><h2>Garmin-imports</h2>
{archive_panel(status, csrf, zone)}<div class="import-tools">
<div><h3>Trainingsanalyse</h3>{details or '<p class="muted">Er staan geen oudere activiteiten in de wachtrij voor details.</p>'}</div>
<p class="muted" role="status">{text(note)}</p>
</div></section>"""


def run_quality(run: sqlite3.Row) -> str:
    if run["completed"] is None:
        return "Details in wachtrij" if run["exported"] else "Import in wachtrij"
    if not run["exported"]:
        return "Rapport wordt gepubliceerd"
    if run["summary_only"]:
        return "Alleen samenvatting"
    return "Gedeeltelijke gegevens" if run["partial"] else "Volledig rapport"


def sync_panel(status: dict[str, Any], csrf: str, zone: ZoneInfo) -> str:
    action = ""
    if status["initialized"]:
        busy = status["requests"]["sync"]
        action = f'''<form method="post" action="/sync"><input type="hidden" name="csrf" value="{text(csrf)}">
<button type="submit"{" disabled" if busy else ""}>Nu synchroniseren</button></form>'''
    result = status["sync_request_result"]
    notes = []
    if status["requests"]["sync"]:
        notes.append("Garmin-synchronisatie staat in de wachtrij.")
    if result:
        when = clock_time(result["at"], zone)
        notes.append(
            f"Synchronisatiefout {result['error']} · {when}"
            if result["error"]
            else f"Garmin gecontroleerd op {when}."
        )
    if status["garmin_retry_at"] and parse_time(status["garmin_retry_at"]) > utcnow():
        notes.append(
            f"Garmin-aanvragen worden hervat na {clock_time(status['garmin_retry_at'], zone)}."
        )
    note = (
        f'<p class="muted sync-result" role="status">{text(" ".join(notes))}</p>' if notes else ""
    )
    return (
        f'<section class="panel"><div class="heading"><h2>Synchronisatie</h2>{action}</div>{note}'
        '<p><a href="/health#health-sync">Gezondheidssynchronisatie en meetdekking</a></p></section>'
    )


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
        f"{format_number(load.points, 1)} punten · {load.scored} van {load.activities} met score"
        if load.points is not None
        else "—",
    )


def sport_key(row: sqlite3.Row) -> str:
    """Keep the existing individual filters for sports without a broader category."""
    sport = stored_sport(row)
    return row["kind"] if sport == "other" else sport


def sport_label(key: str) -> str:
    category = key.upper()
    if category in SPORT_LABELS and category != "DEFAULT":
        return SPORT_LABELS[category]
    return activity_name(key)


def in_sport(row: sqlite3.Row, sport: str) -> bool:
    return not sport or sport_key(row) == sport


def history_sports(config: Config) -> dict[str, tuple[str, ...]]:
    """Return the sports found in the stored history, most frequent first, with their types."""
    if not (config.data / "analyzer.sqlite3").is_file():
        return {}
    with open_store(config.data) as store:
        rows = store.activity_kinds()
    counts: dict[str, int] = {}
    kinds: dict[str, list[str]] = {}
    for row in rows:
        key = sport_key(row)
        counts[key] = counts.get(key, 0) + row["activities"]
        kinds.setdefault(key, []).append(row["kind"])
    ordered = sorted(counts, key=lambda key: (-counts[key], sport_label(key)))
    return {key: tuple(sorted(kinds[key])) for key in ordered}


def sport_select(sports: dict[str, tuple[str, ...]], selected: str) -> str:
    if len(sports) < 2 and not selected:
        return ""
    choices = (("", "Alle sporten"), *((key, sport_label(key)) for key in sports))
    return f'<label>Sport <select name="sport">{select_options(choices, selected)}</select></label>'


def relevant_columns(
    headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]
) -> tuple[tuple[str, ...], Sequence[tuple[str, ...]]]:
    """Leave out columns without any measured value in the shown rows."""
    keep = [index for index in range(len(headers)) if any(row[index] != "—" for row in rows)]
    if not rows:
        return headers, rows
    return tuple(headers[index] for index in keep), [
        tuple(row[index] for index in keep) for row in rows
    ]


def activity_scores(rows: list[sqlite3.Row]) -> list[ActivityScore]:
    return [
        (row["started"], row["activity_training_load"])
        for row in rows
        if row["activity_training_load"] is not None
    ]


def load_difference(points: float, reference: float) -> str:
    if points == reference:
        return "gelijk aan je gebruikelijke belasting"
    direction = "boven" if points > reference else "onder"
    percentage = load_change_percent(points, reference)
    if percentage is None:
        return f"{format_number(abs(points - reference), 1)} punten {direction} je gebruikelijke belasting"
    if not percentage:
        return "vrijwel gelijk aan je gebruikelijke belasting"
    return f"{format_number(abs(percentage), 1)}% {direction} je gebruikelijke belasting"


def load_badge(level: str) -> str:
    label, color = LOAD_LABELS[level]
    return f'<span class="load-level load-{color}">{label}</span>'


def activity_load_reading(
    value: float | None, started: float, history: list[ActivityScore], *, detail: bool = False
) -> str:
    if value is None:
        return "—"
    load = health_value(value, "punten")
    comparison = compare_activity_load(value, started, history)
    if comparison.typical is None:
        load += ' <span class="load-level load-unrated">Te weinig historie</span>'
        note = f"{comparison.count} eerdere activiteiten met een score in {ACTIVITY_LOAD_DAYS} dagen. Voor een niveau zijn er minstens {MIN_ACTIVITY_SCORES} nodig."
    else:
        badge = (
            load_badge(comparison.level)
            if comparison.level is not None
            else '<span class="load-level load-unrated">Referentie 0</span>'
        )
        load += f" {badge}"
        note = (
            f"{load_difference(value, comparison.typical).capitalize()} van "
            f"{format_number(comparison.typical, 1)} punten, gebaseerd op {comparison.count} eerdere activiteiten in {ACTIVITY_LOAD_DAYS} dagen."
        )
    return f'{load}<span class="muted summary-note">{text(note)}</span>' if detail else load


def recovery_advice(
    today: date,
    cache: Cache,
    current: LoadTotal,
    typical: float | None,
    level: str | None,
) -> str:
    def value(day: date, dataset: str, key: str) -> Any:
        _, payload = cache.get((day, dataset), (0, None))
        return payload["values"].get(key) if payload else None

    hrv = value(today, "hrv", "hrv_status")
    readings = []
    if hrv is not None:
        label = health_value(hrv, "category")
        readings.append((hrv != "BALANCED", f"HRV-status volgens Garmin · {label}"))

    for dataset, key, label, difference, unit in (
        ("heart_rate", "resting_heart_rate", "Rusthartslag", 5, "bpm"),
        ("sleep", "sleep_duration", "Slaapduur", -1800, "s"),
    ):
        prior = [
            reading
            for day in calendar_days(previous_date(today, RECOVERY_BASELINE_DAYS), today)
            if day < today and (reading := value(day, dataset, key)) is not None
        ]
        reading = compare_recovery(value(today, dataset, key), prior)
        if reading is None:
            continue
        change = reading.value - reading.typical
        flagged = change >= difference if difference > 0 else change <= difference
        description = (
            f"{label} · {health_value(reading.value, unit)} tegenover "
            f"{health_value(reading.typical, unit)} gebruikelijk ({reading.samples} metingen)"
        )
        readings.append((flagged, description))

    state = load_advice(level, sum(flagged for flagged, _ in readings), len(readings))
    heading, advice = ADVICE_LABELS[state]
    points = (
        f"Deze week · {format_number(current.points, 1)} punten"
        if current.points is not None
        else "Deze week · Geen belastingsscores"
    )
    badge = f" {load_badge(level)}" if level else ""
    if typical is not None and typical > 0:
        comparison = (
            f"Je gebruikelijke bandbreedte op dit moment in de week is "
            f"{format_number(typical * 0.75, 1)}–{format_number(typical * 1.25, 1)} punten."
        )
    elif typical == 0:
        comparison = "De mediaan op dit moment in eerdere weken is 0 punten."
    else:
        comparison = (
            "Voor een bandbreedte zijn minstens twee eerdere weken met volledige scores nodig."
        )
    if current.activities and not current.complete:
        comparison += " Bij sommige activiteiten deze week ontbreekt een Garmin-score."
    signals = "".join(
        f"<li>{text(label)}{(' · Wijkt af' if flagged else '')}</li>" for flagged, label in readings
    )
    unchecked = 3 - len(readings)
    if unchecked:
        signals += f"<li>{unchecked} van de 3 herstelsignalen zonder voldoende gegevens</li>"
    return f"""<section class="panel load-advice advice-{state}" id="hersteladvies">
<h2>Belasting en herstel</h2><p class="advice-status">{heading}</p><p>{advice}</p>
<p><strong>{text(points)}</strong>{badge}</p><p class="muted">{text(comparison)}</p>
<p class="muted">Herstelgegevens op {display_date(today)}</p><ul>{signals}</ul>
<details><summary>Waar komt dit advies vandaan?</summary>
<p>Hartslag en slaap worden vergeleken met je eigen mediaan over de {RECOVERY_BASELINE_DAYS} voorafgaande dagen met minstens {MIN_RECOVERY_BASELINE} metingen. Vanaf 5 slagen per minuut hoger of 30 minuten minder slaap telt het mee als afwijking. De HRV-status komt van Garmin.</p>
<p>De bandbreedte beschrijft je trainingshistorie. Gebruik het advies samen met je eigen gevoel, zeker als je pijn hebt of ongewoon moe bent.</p>
<p><a href="{text(health_url(today, RECOVERY_BASELINE_DAYS))}">Bekijk je gezondheidsgegevens</a></p>
</details></section>"""


def training_load_panel(
    period: str,
    selected: LoadWindow,
    previous: list[LoadWindow],
    rows: list[sqlite3.Row],
    history_start: date | None,
    ongoing: bool,
    recovery: Cache | None = None,
    sport: str = "",
) -> str:
    ordered = sorted(rows, key=lambda row: row["started"])
    starts = [row["started"] for row in ordered]

    def total(window: LoadWindow) -> LoadTotal:
        first = bisect_left(starts, window.start.timestamp())
        stop = bisect_left(starts, window.end.timestamp())
        return load_total(row["activity_training_load"] for row in ordered[first:stop])

    def limitation(window: LoadWindow, load: LoadTotal) -> str:
        if not window.matches_elapsed:
            return "Kortere periode"
        if history_start is None or window.start.date() < history_start:
            return "Beperkte historie"
        if load.activities == 0:
            return "Geen activiteiten"
        return "" if load.complete else "Scores ontbreken"

    current = total(selected)
    past = [(window, total(window)) for window in previous]
    reference = [
        load.points
        for window, load in past
        if not limitation(window, load) and load.points is not None
    ]
    typical = median(reference) if len(reference) >= 2 else None
    current_level = (
        load_level(current.points, typical)
        if not limitation(selected, current) and current.points is not None and typical is not None
        else None
    )
    if current.points is None:
        summary = "Er zijn geen belastingsscores voor deze periode."
    elif not current.complete:
        summary = (
            "Sommige activiteiten missen een score. Het totaal bevat de scores die Garmin leverde."
        )
    elif typical is None:
        summary = "Voor je gebruikelijke belasting zijn minstens twee eerdere periodes met volledige scores nodig."
    else:
        summary = f"{load_difference(current.points, typical).capitalize()} van {format_number(typical, 1)} punten, gebaseerd op {len(reference)} eerdere periodes."
    time_note = (
        f"De vergelijking loopt tot dag {(selected.end.date() - selected.start.date()).days + 1} om {selected.end:%H:%M} in elke periode."
        if ongoing
        else "De vergelijking gebruikt de volledige kalenderperiodes."
    )
    maximum = max((load.points or 0 for _, load in [(selected, current), *past]), default=0) or 1
    history = []
    for window, load in [(selected, current), *past]:
        day = window.start.date()
        name = display_month(day) if period == "month" else display_date(day)
        current_row = window is selected
        label = (
            f"<strong>{text(name)} · Gekozen periode</strong>"
            if current_row
            else (f'<a href="{text(summary_url(period, day, sport))}">{text(name)}</a>')
        )
        coverage = (
            f"{load.scored} van {load.activities} met score"
            if load.activities
            else "Geen opgeslagen activiteiten"
        )
        result = "—"
        problem = limitation(window, load)
        grade = (
            load_level(load.points, typical)
            if not problem and load.points is not None and typical is not None
            else None
        )
        if load.points is not None:
            amount = f"{format_number(load.points, 1)} punten"
            title = text(f"{name} · {amount} · {coverage}")
            color = f' class="load-{LOAD_LABELS[grade][1]}"' if grade is not None else ""
            result = f'<meter{color} min="0" max="{maximum}" value="{load.points}" title="{title}" aria-label="{title}"></meter> {amount}'
        level = load_badge(grade) if grade is not None else text(problem or "—")
        history.append((label, result, text(coverage), level))
    headers = ("Periode", "Trainingsbelasting", "Dekking", "Belastingniveau")
    cutoff = VISIBLE_LOAD_PERIODS.get(period, 6) + 1
    content = table(headers, history[:cutoff])
    if older := history[cutoff:]:
        content += f"<details><summary>Meer periodes ({len(older)})</summary>{table(headers, older)}</details>"
    advice = (
        recovery_advice(selected.end.date(), recovery, current, typical, current_level)
        if recovery is not None
        else ""
    )
    advice_link = (
        f'<p class="chart-note"><a href="{text(summary_url("week", selected.end.date()))}#hersteladvies">Bekijk belasting en herstel voor deze week</a></p>'
        if ongoing and period != "week"
        else ""
    )
    return f"""{advice}<section class="panel load-comparison"><h2>Vergelijking trainingsbelasting</h2><p>{text(summary)}</p>{advice_link}
    <p class="muted chart-note">{text(time_note)} Een periode telt mee als alle opgeslagen activiteiten een Garmin-score hebben. Het aantal activiteiten mag per periode verschillen.</p>
{content}<details><summary>Hoe wordt het niveau bepaald?</summary>
<p>Laag is meer dan 25% onder je gebruikelijke belasting. Gemiddeld loopt van 25% eronder tot minder dan 25% erboven. Hoog is 25% tot minder dan 60% erboven. Zeer hoog begint bij 60% erboven.</p>
</details></section>"""


def activity_zones(row: sqlite3.Row) -> dict[str, Any] | None:
    if not row["zones"]:
        return None
    result = json.loads(row["zones"])
    return result if result["seconds"] and sum(result["seconds"]) > 0 else None


def summary_window(period: str, value: str, today: date, from_value: str = "") -> tuple[date, date]:
    selected = date.fromisoformat(value)
    if value != selected.isoformat() or selected > today or period not in SUMMARY_PERIODS:
        raise ValueError("invalid_summary_window")
    if period == "custom":
        start = date.fromisoformat(from_value) if from_value else previous_date(selected, 27)
        if not 0 <= (selected - start).days < 366:
            raise ValueError("invalid_summary_window")
        return start, selected + timedelta(days=1)
    return period_bounds(period, selected)


def summary_url(period: str, day: date, sport: str = "") -> str:
    return f"/summary?period={period}&date={day.isoformat()}" + (f"&sport={sport}" if sport else "")


def period_title(period: str | int, start: date, stop: date) -> str:
    if period == "month":
        return display_month(start)
    if period == "year":
        return str(start.year)
    if period == "day" or stop == start + timedelta(days=1):
        return display_date(start)
    dates = display_range(start, stop - timedelta(days=1))
    return f"{translate('Week van')} {dates}" if period == "week" else dates


def comparison_url(period: str | int, day: date) -> str:
    if isinstance(period, int):
        period = f"rolling{period}"
    if period not in PERIOD_CHOICES:
        period = "week"
    return f"/compare?period={period}&date={day.isoformat()}"


def comparison_cell(value: str, count: int, total: int, unit: str) -> str:
    return f'{value}<span class="muted summary-note">{count}/{total} {unit}</span>'


def comparison_training(rows: list[sqlite3.Row]) -> tuple[str, ...]:
    runs = [row for row in rows if row["is_run"]]

    def total(entries: list[sqlite3.Row], key: str, format_value: Callable[[float], str]) -> str:
        values = [row[key] for row in entries if row[key] is not None]
        if not values:
            return "—"
        return comparison_cell(format_value(sum(values)), len(values), len(entries), "met meting")

    return (
        str(len(runs)),
        total(runs, "running_distance_m", distance),
        total(runs, "timer_s", duration),
        str(len(rows)),
        total(rows, "timer_s", duration),
        total(rows, "activity_training_load", lambda value: measure(value, "punten", 1)),
    )


def comparison_health(daily: list[dict[str, Any]], days: int) -> tuple[str, ...]:
    definitions = metric_definitions(tuple(DATASETS))
    result = []
    for _, key, aggregate in COMPARISON_HEALTH:
        values = [row[key] for row in daily if key in row]
        value = health_value(aggregate(values), definitions[key]["unit"]) if values else "—"
        result.append(comparison_cell(value, len(values), days, "meetdagen"))
    return tuple(result)


def comparison_group(title: str, labels: Sequence[str], columns: list[tuple[str, ...]]) -> str:
    width = len(columns) + 1
    heading = f'<tr class="comparison-section"><th colspan="{width}" scope="rowgroup">{text(title)}</th></tr>'
    rows = []
    for label, *values in zip(labels, *columns, strict=True):
        cells = "".join(f"<td>{value}</td>" for value in values)
        rows.append(f'<tr><th scope="row">{text(label)}</th>{cells}</tr>')
    return f"<tbody>{heading}{''.join(rows)}</tbody>"


def period_comparison(config: Config, period: str, value: str) -> str:
    zone = ZoneInfo(config.timezone)
    now = utcnow().astimezone(zone)
    today = now.date()
    if period not in PERIOD_CHOICES:
        raise ValueError("invalid_comparison_period")
    start, stop = summary_window(period, value, today)
    selected = date.fromisoformat(value)
    profile = training_profile(config)
    windows = [(start, stop)]
    while len(windows) < COMPARISON_COLUMNS and windows[-1][0] > date.min:
        earlier = previous_date(windows[-1][0], 1)
        windows.append(summary_window(period, earlier.isoformat(), today))
    first = windows[-1][0]
    last = min(today, stop - timedelta(days=1))
    activities: list[sqlite3.Row] = []
    zone_rows: list[sqlite3.Row] = []
    daily: dict[date, dict[str, Any]] = {}
    if (config.data / "analyzer.sqlite3").is_file():
        with open_store(config.data) as store:
            zone_rows = store.activities_between(
                datetime.combine(first, time.min, zone).timestamp(),
                min(now, datetime.combine(stop, time.min, zone)).timestamp(),
            )
            activities = store.training_activities(
                datetime.combine(first, time.min, zone).timestamp(),
                min(now, datetime.combine(stop, time.min, zone)).timestamp(),
            )
            for row in store.health_values_between(
                config.timezone, first.isoformat(), last.isoformat()
            ):
                daily.setdefault(date.fromisoformat(row["day"]), {}).update(
                    json.loads(row["metrics"])
                )

    headings = []
    training = []
    health = []
    intensities = []
    for begin, end in windows:
        ongoing = begin <= today < end
        period_end = min(today, end - timedelta(days=1))
        start_s = datetime.combine(begin, time.min, zone).timestamp()
        stop_s = min(now, datetime.combine(end, time.min, zone)).timestamp()
        training.append(
            comparison_training([row for row in activities if start_s <= row["started"] < stop_s])
        )
        health.append(
            comparison_health(
                [daily[day] for day in calendar_days(begin, period_end) if day in daily],
                (period_end - begin).days + 1,
            )
        )
        ongoing_label = '<span class="muted summary-note">Lopende periode</span>' if ongoing else ""
        label = display_date(begin) if period == "week" else period_title(period, begin, end)
        anchor = period_end if period in ROLLING_DAYS else begin
        runs = [row for row in zone_rows if row["is_run"] and start_s <= row["started"] < stop_s]
        if runs:
            intensity = running_distribution(
                distribution_for_rows(runs),
                profile,
                partial=ongoing,
                race=any(row_classification(row).kind == "race" for row in runs),
            )
            intensities.append(f"<section><h3>{text(label)}</h3>{intensity}</section>")
        headings.append(
            f'<th scope="col"><a href="{text(summary_url(period, anchor))}">{text(label)}</a>'
            f'{ongoing_label}<a class="comparison-health-link" href="{text(health_url(anchor, period))}">Gezondheid</a></th>'
        )

    tables = comparison_group(
        "Training",
        (
            "Hardloopsessies",
            "Hardloopafstand",
            "Hardlooptijd",
            "Alle activiteiten",
            "Totale trainingstijd",
            "Trainingsbelasting",
        ),
        training,
    )
    tables += comparison_group("Gezondheid", [row[0] for row in COMPARISON_HEALTH], health)
    controls = period_picker("/compare", period, selected, today, (start, stop))
    zone_comparison = (
        f'<details class="panel"><summary>Hardloopintensiteit per periode</summary><div class="compare-zones">{"".join(intensities)}</div></details>'
        if intensities
        else ""
    )
    return layout(
        "Periodes vergelijken",
        f"""<h1 class="heading">Periodes vergelijken</h1>
{controls}
<section class="panel">
<p class="muted chart-note">De tabel gebruikt lokaal opgeslagen gegevens. De lopende periode is nog onvolledig. Slaaptotalen tellen alleen gemeten dagen.</p>
<div class="table-scroll" tabindex="0" role="region" aria-label="Vergelijking van training en gezondheid">
<table class="comparison-table"><thead><tr><th scope="col">Meting</th>{"".join(headings)}</tr></thead>{tables}</table>
</div></section>{zone_comparison}""",
    )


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
        label = display_date(monday) + (" · Deze week" if monday == week else "")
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
    return f"""<section class="panel"><h2>Weekoverzicht</h2>
{table(("Week van", "Hardlooptrainingen", "Hardloopafstand", "Hardlooptijd", "Trainingsbelasting", "Zonetijd (dekking)"), rows)}
<p class="muted">Kies een week om de tijd per hartslagzone te zien.</p></section>"""


def zone_meter(label: str, seconds: float, total: float) -> str:
    share = 100 * seconds / total
    description = text(
        f"{label} · {duration(seconds)} · {format_number(share, 1)}% van de opgenomen tijd"
    )
    return f'<meter min="0" max="100" value="{share:.2f}" aria-label="{description}" title="{description}"></meter> {share:.0f}%'


def saved_friel(row: sqlite3.Row) -> dict[str, Any] | None:
    return json.loads(row["friel"]) if row["friel"] else None


def has_friel_time(report: dict[str, Any] | None) -> bool:
    return bool(report and any(report["seconds"] or ()))


def friel_references(reports: list[dict[str, Any]]) -> str:
    references = {
        (
            report["lthr_bpm"],
            report["source"],
            tuple(report["floors"]),
            report.get("max_bpm"),
            report.get("resting_bpm"),
            report.get("effective", ""),
        )
        for report in reports
    }
    rows = [
        (
            health_value(lthr, "bpm"),
            heart_rate_ranges(floors)[1],
            FRIEL_SOURCES[source],
            health_value(maximum, "bpm"),
            health_value(resting, "bpm"),
            text(effective.split("T")[0]) if effective else "—",
        )
        for lthr, source, floors, maximum, resting, effective in sorted(
            references, key=lambda row: (row[0], row[1], row[3] or 0, row[4] or 0, row[5])
        )
    ]
    return table(
        (
            "Drempel",
            "Friel-zone 2",
            "Bron",
            "Max. hartslag",
            "Rusthartslag",
            "Geldig of gemeten op",
        ),
        rows,
    )


def row_run_analysis(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "friel": saved_friel(row),
        "workouts": json.loads(row["workouts"] or "[]"),
        "race": bool(row["race"]),
        "interval_workout": bool(row["interval_workout"]),
    }


def row_classification(row: sqlite3.Row) -> Classification:
    return classify(row["kind"], json.loads(row["metrics"] or "{}"), row_run_analysis(row))


def distribution_for_rows(rows: list[sqlite3.Row]) -> Distribution:
    return distribution(
        (saved_friel(row), json.loads(row["metrics"] or "{}").get("timer_s"))
        for row in rows
        if row["is_run"]
    )


def health_days(cache: Cache) -> dict[date, dict[str, Any]]:
    entries: dict[date, dict[str, Any]] = {}
    for (day, _), (_, saved) in cache.items():
        if saved:
            entries.setdefault(day, {}).update(saved["values"])
    return entries


def metric_trend(daily: dict[date, dict[str, Any]], key: str, until: date) -> PersonalTrend | None:
    return personal_trend({day: row[key] for day, row in daily.items() if key in row}, until)


RECOVERY_METRICS = (
    ("hrv_nightly_average", "Nachtelijke HRV", "ms"),
    ("resting_heart_rate", "Rusthartslag", "bpm"),
    ("sleep_duration", "Slaap", "s"),
)


def recovery_overview(
    daily: dict[date, dict[str, Any]], today: date, *, expanded: bool = False
) -> str:
    cards = []
    signals = 0
    flags = []
    selected: tuple[tuple[str, str, str], ...] = (
        *RECOVERY_METRICS,
        ("sleep_score", "Slaapscore", "score_0_100"),
        ("body_battery_latest", "Body Battery", "score_0_100"),
    )
    if expanded:
        selected += (("stress_average", "Stress", "score_0_100"),)
    for key, label, unit in selected:
        reading = metric_trend(daily, key, today)
        if reading is None and key in {"body_battery_latest", "stress_average"}:
            continue  # Optional device measurements: omit instead of showing an empty card.
        value = health_value(reading.latest, unit) if reading else "—"
        context = "Geen meting"
        if reading:
            context = display_date(reading.day)
            if reading.baseline is not None:
                context += f" · normaal {health_value(reading.baseline, unit)}"
                if expanded:
                    context += f" · 7 dagen {health_value(reading.recent, unit)} · middelste helft {health_value(reading.low, unit)}–{health_value(reading.high, unit)}"
            if (
                key in {item[0] for item in RECOVERY_METRICS}
                and reading.day >= previous_date(today, 1)
                and reading.count >= 7
            ):
                signals += 1
                span = (reading.high or 0) - (reading.low or 0)
                adverse = (
                    reading.latest > (reading.high or 0) + max(3, span * 0.5)
                    if key == "resting_heart_rate"
                    else reading.latest
                    < (reading.low or 0) - max(1800 if key == "sleep_duration" else 3, span * 0.5)
                )
                if adverse:
                    flags.append(label)
                    context += " · wijkt af"
        cards.append((label, value, context))
    if flags:
        verdict = f"Afwijkende signalen bij {', '.join(flags).lower()}. Neem die samen met je eigen herstelgevoel mee in je trainingskeuze."
    elif signals >= 2:
        verdict = "De recente metingen liggen rond je gebruikelijke waarden."
    else:
        verdict = (
            "Er zijn te weinig recente metingen of eerdere meetdagen om herstel te beoordelen."
        )
    return f'<p class="insight">{text(verdict)}</p>{kpi_strip(cards)}'


def running_totals(
    rows: list[sqlite3.Row],
) -> tuple[list[dict[str, Any]], float | None, float | None]:
    runs = [json.loads(row["metrics"] or "{}") for row in rows if row["is_run"]]
    distances = [run["distance_m"] for run in runs if "distance_m" in run]
    timers = [run["timer_s"] for run in runs if "timer_s" in run]
    return runs, sum(distances) if distances else None, sum(timers) if timers else None


def volume_summary(
    rows: list[sqlite3.Row], profile: AthleteProfile, period_days: int, *, partial: bool
) -> str:
    runs, metres, timer = running_totals(rows)
    longest = max((run["distance_m"] for run in runs if "distance_m" in run), default=None)
    weekly = metres * 7 / period_days if metres is not None and period_days >= 7 else None
    return kpi_strip(
        (
            ("Hardloopafstand", distance(metres), ""),
            ("Hardlooptijd", duration(timer), ""),
            ("Hardloopsessies", str(len(runs)), f"Voorkeur {profile.weekly_runs} per week"),
            ("Gem. per 7 dagen", distance(weekly), "Tot nu toe" if partial else ""),
            ("Langste loop", distance(longest), ""),
        )
    )


def week_volume_view(
    anchor: date,
    zone: ZoneInfo,
    history: list[sqlite3.Row],
    profile: AthleteProfile,
    current: list[dict[str, Any]],
    *,
    partial: bool,
) -> str:
    reference = weekly_volume(
        anchor,
        (
            (
                datetime.fromtimestamp(row["started"], zone).date(),
                json.loads(row["metrics"] or "{}").get("distance_m"),
            )
            for row in history
            if row["is_run"]
        ),
        profile,
    )
    low, high = reference.low_m, reference.high_m
    title = "<h3>Persoonlijke weekbandbreedte</h3>"
    if low is None or high is None:
        return (
            f'{title}<p class="muted chart-note">Er zijn {reference.used_weeks} bruikbare eerdere loopweken. '
            f"Voor een bandbreedte zijn er minstens {profile.volume_min_weeks} nodig.</p>"
        )
    band = f"{format_number(low / 1000, 1)}–{format_number(high / 1000, 1)} km"
    expected = f'<p class="volume-reference"><strong>{band}</strong> <span class="muted">uit {reference.used_weeks} eerdere loopweken</span></p>'
    result = ""
    if current and all("distance_m" in run for run in current):
        distance_m = sum(run["distance_m"] for run in current)
        if distance_m > high:
            label, tone = "Boven je gebruikelijke weekvolume", "high"
        elif distance_m >= low:
            label, tone = "Binnen je gebruikelijke weekvolume", "typical"
        else:
            label, tone = (
                (
                    "Tot nu toe onder je gebruikelijke weekvolume"
                    if partial
                    else "Onder je gebruikelijke weekvolume"
                ),
                "low",
            )
        maximum = max(high * 1.15, distance_m, 1)
        result = (
            f'<meter class="volume-meter load-{tone}" min="0" max="{maximum}" value="{distance_m}" '
            f'aria-label="{text(f"{distance(distance_m)} gelopen · gebruikelijk {band}")}"></meter>'
            f'<p class="chart-note"><strong>{label}</strong> · {distance(distance_m)} gelopen</p>'
        )
    elif current:
        result = '<p class="muted chart-note">Bij één of meer runs ontbreekt de afstand. Vergelijking nog niet mogelijk.</p>'
    target = profile.distance_target()
    goal = ""
    if target is not None:
        low_km, high_km = (format_number(value) for value in target)
        goal = f" Voorkeur {low_km if low_km == high_km else f'{low_km}–{high_km}'} km per week."
    details = (
        f'<details><summary>Hoe de bandbreedte ontstaat</summary><p class="muted">We nemen de middelste helft van je weektotalen '
        f"uit de {profile.volume_weeks} voorafgaande kalenderweken met opgeslagen runs en bekende afstanden. "
        f"De gekozen week telt niet mee. De band is gebaseerd op afstand.{goal}</p></details>"
    )
    return f'<div class="weekly-volume">{title}{expected}{result}{details}</div>'


def week_buckets(
    rows: list[sqlite3.Row], now: datetime, start: date | None = None
) -> tuple[list[date], dict[date, list[sqlite3.Row]]]:
    today = now.date()
    current = today - timedelta(days=today.weekday())
    first = start - timedelta(days=start.weekday()) if start else previous_date(current, 77)
    weeks = [first + timedelta(weeks=offset) for offset in range((current - first).days // 7 + 1)]
    bucket: dict[date, list[sqlite3.Row]] = {week: [] for week in weeks}
    for row in rows:
        day = datetime.fromtimestamp(row["started"], now.tzinfo).date()
        week = day - timedelta(days=day.weekday())
        if week in bucket:
            bucket[week].append(row)
    return weeks, bucket


def sport_charts(rows: list[sqlite3.Row], now: datetime) -> str:
    """Weekly development of one non-running sport, limited to the measured values."""
    weeks, bucket = week_buckets(rows, now)
    distances, hours, loads, days = [], [], [], []
    for week in weeks:
        group = [json.loads(row["metrics"] or "{}") for row in bucket[week]]
        measured = [metrics["distance_m"] for metrics in group if "distance_m" in metrics]
        timers = [metrics["timer_s"] for metrics in group if "timer_s" in metrics]
        distances.append(sum(measured) / 1000 if measured else None)
        hours.append(sum(timers) / 3600 if timers else None)
        loads.append(load_total(metrics.get("activity_training_load") for metrics in group).points)
        days.append(
            float(
                len(
                    {
                        datetime.fromtimestamp(row["started"], now.tzinfo).date()
                        for row in bucket[week]
                    }
                )
            )
        )
    charts = "".join(
        (
            chart_series("Afstand per week", "km", weeks, distances),
            chart_series("Tijd per week", "uur", weeks, hours),
            chart_series("Garmin-belasting per week", "punten", weeks, loads),
            chart_series("Trainingsdagen per week", "dagen", weeks, days) if rows else "",
        )
    )
    if not rows:
        return '<p class="muted">Er zijn nog geen activiteiten van deze sport in de afgelopen twaalf weken.</p>'
    return f'<div class="health-charts">{charts}</div><p class="muted chart-note">Grafieken uit opgeslagen gegevens van deze sport. De laatste week loopt nog.</p>'


def sport_volume(rows: list[sqlite3.Row], period_days: int, *, partial: bool) -> str:
    """Totals for one non-running sport, leaving out values Garmin did not measure."""
    if not rows:
        return '<p class="muted">Geen activiteiten van deze sport in deze periode.</p>'
    group = [json.loads(row["metrics"] or "{}") for row in rows]

    def total(key: str) -> float | None:
        values = [metrics[key] for metrics in group if key in metrics]
        return sum(values) if values else None

    seconds = total("timer_s")
    weekly = seconds * 7 / period_days if seconds is not None and period_days >= 7 else None
    longest = max((metrics["timer_s"] for metrics in group if "timer_s" in metrics), default=None)
    load = load_total(metrics.get("activity_training_load") for metrics in group)
    items = (
        ("Sessies", str(len(rows)), ""),
        ("Afstand", distance(total("distance_m")), ""),
        ("Tijd", duration(seconds), ""),
        ("Gem. tijd per 7 dagen", duration(weekly), "Tot nu toe" if partial else ""),
        ("Langste sessie", duration(longest), ""),
        ("Hoogtemeters stijgen", measure(total("elevation_gain_m"), "m"), ""),
        (
            "Garmin-belasting",
            measure(load.points, "punten", 1),
            f"{load.scored} van {load.activities} met score",
        ),
    )
    return kpi_strip(item for item in items if item[1] != "—")


def weekly_charts(
    rows: list[sqlite3.Row], now: datetime, start: date | None = None, *, ongoing: bool = True
) -> str:
    weeks, bucket = week_buckets(rows, now, start)
    totals = [running_totals(bucket[week]) for week in weeks]
    running_load = []
    all_load = []
    zone_share = []
    active_days = []
    for week in weeks:
        group = bucket[week]
        all_load.append(
            load_total(
                json.loads(row["metrics"] or "{}").get("activity_training_load") for row in group
            ).points
        )
        running_load.append(
            load_total(
                json.loads(row["metrics"] or "{}").get("activity_training_load")
                for row in group
                if row["is_run"]
            ).points
        )
        zone_share.append(distribution_for_rows(group).easy_pct)
        active_days.append(
            float(
                len(
                    {
                        datetime.fromtimestamp(row["started"], now.tzinfo).date()
                        for row in group
                        if row["is_run"]
                    }
                )
            )
        )
    charts = "".join(
        (
            chart_series(
                "Hardloopafstand per week",
                "km",
                weeks,
                [metres / 1000 if metres is not None else None for _, metres, _ in totals],
            ),
            chart_series(
                "Garmin-belasting per week",
                "punten",
                weeks,
                all_load,
                overlays=[running_load],
                overlay_labels=["Hardlopen"],
            ),
            chart_series("Rustige hardlooptijd per week", "%", weeks, zone_share),
            chart_series("Loopdagen per week", "dagen", weeks, active_days) if rows else "",
        )
    )
    if not charts:
        return '<p class="muted">Na de eerste import verschijnen hier je trainingstrends.</p>'
    partial = " De laatste week loopt nog." if ongoing else ""
    return f'<div class="health-charts">{charts}</div><p class="muted chart-note">Grafieken uit opgeslagen gegevens.{partial} Garmin-punten tellen mee voor activiteiten met een score.</p>'


def workload_charts(
    rows: list[sqlite3.Row], cutoff: datetime, scope: str = "Alle sporten samen."
) -> str:
    today = cutoff.date()
    days = list(calendar_days(previous_date(today, 27), today))
    dated: dict[date, list[float | None]] = {}
    for row in rows:
        day = datetime.fromtimestamp(row["started"], cutoff.tzinfo).date()
        dated.setdefault(day, []).append(row["activity_training_load"])

    def total(day: date, length: int) -> float | None:
        candidates = [
            score
            for when in calendar_days(previous_date(day, length - 1), day)
            for score in dated.get(when, [])
        ]
        return (
            sum(score for score in candidates if score is not None)
            if candidates and all(score is not None for score in candidates)
            else None
        )

    daily = [total(day, 1) for day in days]
    weekly = [total(day, 7) for day in days]
    normalized = [value / 4 if (value := total(day, 28)) is not None else None for day in days]
    charts = chart_series("Dagbelasting", "Garmin-punten", days, daily) + chart_series(
        "Voortschrijdende weekbelasting",
        "Garmin-punten per week",
        days,
        weekly,
        overlays=[normalized],
        overlay_labels=["28 dagen omgerekend per week"],
    )
    if not charts:
        return ""
    return f'<details class="panel"><summary>Dagelijkse en voortschrijdende belasting</summary><div class="health-charts">{charts}</div><p class="muted">{text(scope)} Dagen zonder scores zijn leeg. De 28-daagse lijn is omgerekend naar Garmin-punten per week.</p></details>'


def volume_comparison(
    rows: list[sqlite3.Row], current: LoadWindow, earlier: list[LoadWindow]
) -> str:
    if not earlier or not earlier[0].matches_elapsed:
        return ""

    def total(window: LoadWindow) -> float | None:
        distances = [
            row["running_distance_m"]
            for row in rows
            if row["is_run"] and window.start.timestamp() <= row["started"] < window.end.timestamp()
        ]
        return (
            sum(distances) if distances and all(value is not None for value in distances) else None
        )

    previous, actual = total(earlier[0]), total(current)
    if previous is None or actual is None:
        return ""
    delta = (actual - previous) / 1000
    change = (
        f"{format_number(abs(delta), 1)} km {'meer' if delta > 0 else 'minder'}"
        if delta
        else "Dezelfde afstand"
    )
    return f'<p class="insight">{change} dan in de voorafgaande vergelijkbare periode.</p>'


DASHBOARD_PERIOD_ALIASES = {"previous-week": "week", "previous-month": "month"}


def latest_activity_panel(
    latest: sqlite3.Row | None,
    zone: ZoneInfo,
    training: dict[str, Any] | None,
    analysed: bool,
    run_state: sqlite3.Row | None = None,
) -> str:
    """Show the most recent stored activity of any sport with its key measurements."""
    if latest is None:
        content = '<p class="muted">Er is nog geen activiteit opgeslagen.</p>'
    else:
        sport = stored_sport(latest)
        metrics = json.loads(latest["metrics"] or "{}")
        when = datetime.fromtimestamp(latest["started"], zone)
        href = f"/{'runs' if latest['is_run'] else 'activities'}/{latest['id']}"
        name = text(activity_name(latest["kind"]))
        title = f'<a href="{href}">{name}</a>'
        quality = ""
        if latest["is_run"]:
            kind = classify(latest["kind"], metrics, training)
            title = f'<a href="{href}">{CLASSIFICATIONS[kind.kind]}</a> · {name}'
            quality = run_quality(run_state) if run_state is not None else ""
        items = [(label, value, "") for label, value in activity_measurements(sport, metrics)]
        if sport == "cycling" and (cadence := metrics.get("cycling_cadence_rpm")) is not None:
            items.append(("Cadans", measure(cadence, "rpm"), ""))
        if (load := metrics.get("activity_training_load")) is not None:
            items.append(("Belasting", measure(load, "", 1), "Garmin-punten"))
        content = (
            f'<p class="insight">{title} · {display_date(when.date())}'
            + (analysis_link(href) if analysed else "")
            + "</p>"
            + (
                f'<p class="muted chart-note">{quality}</p>'
                if quality and quality != "Volledig rapport"
                else ""
            )
            + (kpi_strip(items) if items else '<p class="muted">Geen metingen beschikbaar.</p>')
        )
    return f'<section class="panel athlete-latest"><h2>Laatste activiteit</h2>{content}</section>'


def athlete_dashboard(
    config: Config,
    period: str,
    anchor: date,
    upcoming: str,
    queued: bool,
    today_view: str = "",
    progress: str = "",
) -> str:
    zone = ZoneInfo(config.timezone)
    now = utcnow().astimezone(zone)
    today = now.date()
    start_of_week = today - timedelta(days=today.weekday())
    start, end = period_bounds(period, anchor)
    windows, prior = load_windows(
        period, start, end, now, previous_date(start, max(35, (end - start).days * 6))
    )
    history_start = datetime.combine(start_of_week - timedelta(weeks=11), time.min, zone)
    rows: list[sqlite3.Row] = []
    daily: dict[date, dict[str, Any]] = {}
    latest = None
    latest_analysis = None
    run_state = None
    analysed = False
    update, relation = None, ""
    profile = config.athlete
    if (config.data / "analyzer.sqlite3").is_file():
        with open_store(config.data) as store:
            profile = training_profile(config, store)
            rows = store.activities_between(
                min(history_start, prior[-1].start if prior else windows.start).timestamp(),
                now.timestamp(),
            )
            daily = health_days(
                read_health_cache(store, config.timezone, previous_date(today, 41), today)
            )
            # Rows are ordered newest first across all sports.
            latest = rows[0] if rows else None
            latest = latest or next(iter(store.recent_activities(1, 0, include_other=True)), None)
            if latest is not None:
                if latest["is_run"]:
                    latest_analysis = store.training_analysis(latest["id"])
                    run_state = store.run_state(latest["id"])
                analysed = bool(store.activity_analysis_ids({latest["id"]}))
            update, relation = store.applicable_coaching_update(today)
    current = [
        row for row in rows if windows.start.timestamp() <= row["started"] < windows.end.timestamp()
    ]
    runs, metres, timer = running_totals(current)
    baseline = []
    for window in prior:
        earlier = [
            row
            for row in rows
            if row["is_run"] and window.start.timestamp() <= row["started"] < window.end.timestamp()
        ]
        total = load_total(
            json.loads(row["metrics"] or "{}").get("activity_training_load") for row in earlier
        )
        if window.matches_elapsed and total.complete and total.points is not None and earlier:
            baseline.append(total.points)
    current_load = load_total(run.get("activity_training_load") for run in runs)
    load_note = f"{current_load.scored} van {len(runs)} met score"
    if current_load.complete and current_load.points is not None and len(baseline) >= 2:
        load_note = load_difference(current_load.points, median(baseline))
    targets = ""
    if period == "week":
        targets = week_volume_view(start, zone, rows, profile, runs, partial=start <= today < end)
    sessions = (
        "Hardloopsessies",
        str(len(runs)),
        f"Voorkeur {profile.weekly_runs} per week" if period == "week" else "",
    )
    running_load = ("Garmin-loopbelasting", measure(current_load.points, "punten", 1), load_note)
    # The multisport progress already shows running distance against the actual plan.
    volume = kpi_strip(
        (sessions, running_load)
        if progress
        else (
            ("Hardloopafstand", distance(metres), ""),
            ("Hardlooptijd", duration(timer), ""),
            sessions,
            running_load,
        )
    )
    intensity = running_distribution(
        distribution_for_rows(current),
        profile,
        partial=start <= today < end,
        race=any(row["is_run"] and row_classification(row).kind == "race" for row in current),
    )
    picker = period_picker("/", period, anchor, today, (start, end))
    queued = queued or any((config.data / name).is_file() for name in (SYNC_REQUEST, SYNC_CLAIM))
    feedback = (
        '<p class="message" role="status">Garmin-synchronisatie staat in de wachtrij.</p>'
        if queued
        else ""
    )
    return layout(
        "Dashboard",
        f'''<div class="heading page-intro"><div><h1>Dashboard</h1>
<p class="muted">{text(weekday_name(today).capitalize())} {display_date(today)}</p></div></div>{feedback}
<h2 class="group-label">Actueel</h2>
{f'<div class="today-grid">{today_view}</div>' if today_view else ""}
{coaching_update_panel(update, zone, calendar_link=True, relation=relation, compact=True)}
<div class="current-grid"><section class="panel athlete-recovery"><div class="heading"><h2>Herstel</h2><a href="/health">Naar gezondheid</a></div>{recovery_overview(daily, today)}</section>
{latest_activity_panel(latest, zone, latest_analysis, analysed, run_state)}</div>
<h2 class="group-label">Gekozen periode</h2>
{picker}{progress}
<section class="panel athlete-training"><div class="heading"><h2>Hardlopen</h2><a href="{summary_url(period, anchor)}">Naar training</a></div>
<div class="athlete-training-grid"><div>{volume}{targets}</div><div><h3>Trainingsintensiteit</h3>{intensity}</div></div></section>
<section class="panel"><div class="heading"><h2>Trainingsontwikkeling</h2><a href="/performance">Naar prestaties</a></div>{weekly_charts(rows, now)}</section>{upcoming}''',
    )


AEROBIC_STATUS = {
    "improving": "verbetert",
    "stable": "stabiel",
    "declining": "neemt af",
    "mixed": "wisselend",
    "higher": "hoger",
    "lower": "lager",
    "insufficient": "onvoldoende gegevens voor een betrouwbare trend",
}
AEROBIC_EXCLUSIONS = {
    "no_recording": "geen opgeslagen meetreeks",
    "not_aerobic": "geen aerobe inspanning (wedstrijd, tempo of intervallen)",
    "terrain": "te veel hoogteverschil of onbekend hoogteprofiel",
    "heart_rate_coverage": "onvoldoende hartslagmetingen",
    "no_steady_segment": "geen constant deel van minstens 15 minuten",
}


def aerobic_value(metric: str, value: float) -> str:
    if metric == "pace":
        return per_km(value)
    if metric == "decoupling":
        return measure(value, "%", 1)
    return measure(value, "W" if metric == "power" else "bpm")


def observation_chart(
    values: list[tuple[date, float]],
    trend_report: dict[str, Any],
    dates: list[date],
    title: str,
    unit: str,
    note: str,
    digits: int,
    noun: str,
) -> str:
    """Individual observations as points with a rolling median when a trend can be assessed."""
    by_day: dict[date, list[float]] = {}
    for day, value in values:
        by_day.setdefault(day, []).append(value)
    points = [round(median(by_day[day]), digits) if day in by_day else None for day in dates]
    # Without a reliable trend assessment only the measured activities are shown.
    trend = (
        [
            round(value, digits + 1) if value is not None else None
            for value in rolling_median(values, dates)
        ]
        if trend_report["status"] != "insufficient"
        else []
    )
    chart = chart_series(
        title,
        unit,
        dates,
        points,
        overlays=[trend] if any(value is not None for value in trend) else [],
        overlay_labels=["Trend (lopende mediaan)"],
        scatter=True,
    )
    if not chart:
        return ""
    status = AEROBIC_STATUS[trend_report["status"]]
    return (
        f'<div>{chart}<p class="muted chart-note">'
        f"<span>{len(values)} {noun}</span> · <span>{note}</span> · <span>Trend: {status}</span></p></div>"
    )


def aerobic_section(report: dict[str, Any], dates: list[date]) -> str:
    """Aerobic efficiency charts with individual observations, a rolling median and counts."""
    counts, trends, basis = report["counts"], report["trends"], report["comparison_basis"]
    heart, pace_basis = basis["heart_rate_bpm"], basis["pace_s_per_km"]
    charts = [
        chart
        for metric, title, unit, note, digits in (
            ("pace", "Tempo bij vergelijkbare hartslag", "min/km", "lager is sneller", 0),
            ("heart_rate", "Hartslag bij vergelijkbaar tempo", "bpm", "lager is efficiënter", 0),
            (
                "power",
                "Vermogen bij vergelijkbaar tempo",
                "W",
                "gemeten belasting, geen efficiëntie",
                0,
            ),
            ("decoupling", "Aerobe ontkoppeling", "%", "lager is beter vol te houden", 1),
        )
        if (
            chart := observation_chart(
                report["series"][metric], trends[metric], dates, title, unit, note, digits, "lopen"
            )
        )
    ]
    status = AEROBIC_STATUS[report["assessment"]]
    lines = []
    for metric, label in (
        ("pace", f"Tempo bij {heart} bpm"),
        ("heart_rate", f"Hartslag bij {per_km(pace_basis)}" if pace_basis else ""),
    ):
        item = trends[metric]
        if item["status"] != "insufficient":
            lines.append(
                f"<li>{text(label)}: {aerobic_value(metric, item['earlier']['median'])} → "
                f"{aerobic_value(metric, item['recent']['median'])}</li>"
            )
    period = ""
    if lines:
        item = next(
            trends[key] for key in ("pace", "heart_rate") if trends[key]["status"] != "insufficient"
        )
        period = (
            f'<p class="muted chart-note">Eerste derde ({display_date(date.fromisoformat(item["earlier"]["from"]))} – '
            f"{display_date(date.fromisoformat(item['earlier']['to']))}) tegenover laatste derde "
            f"({display_date(date.fromisoformat(item['recent']['from']))} – "
            f"{display_date(date.fromisoformat(item['recent']['to']))}) van de gemeten lopen.</p>"
        )
    metric_counts = (
        f"<li>Tempo bij vergelijkbare hartslag: {counts['pace']}</li>"
        f"<li>Hartslag bij vergelijkbaar tempo: {counts['heart_rate']}</li>"
        f"<li>Vermogen bij vergelijkbaar tempo: {counts['power']}</li>"
        f"<li>Aerobe ontkoppeling: {counts['decoupling']}</li>"
    )
    exclusions = "".join(
        f"<li>{AEROBIC_EXCLUSIONS[reason]}: {count}</li>"
        for reason, count in sorted(report["exclusions"].items(), key=lambda item: -item[1])
    )
    summary = (
        f"<p>{counts['eligible_efficiency_activities']} vergelijkbare aerobe lopen"
        + (f" · vergeleken bij {heart} bpm en {per_km(pace_basis)}" if heart else "")
        + "</p>"
    )
    empty = (
        '<p class="muted">Nog geen vergelijkbare aerobe lopen in deze periode.</p>'
        if not charts
        else ""
    )
    return f"""<section class="panel"><h2>Aerobe efficiëntie</h2>
<p class="insight">Trend: {status}</p>{summary}{f'<ul class="aerobic-changes">{"".join(lines)}</ul>' if lines else ""}{period}
<div class="health-charts">{"".join(charts)}</div>{empty}
<details><summary>Hoe de vergelijking werkt</summary>
<p>Lopen beoordeeld: {counts["activities_evaluated"]} · geschikt voor aerobe efficiëntie: {counts["eligible_efficiency_activities"]}</p>
<ul>{metric_counts}</ul>
{f"<p>Niet meegeteld:</p><ul>{exclusions}</ul>" if exclusions else ""}
<p>Per loop telt één meting: het eerste constante, aerobe deel van 15 tot 30 minuten na de eerste 6 minuten. Korte stops tellen niet mee, net als de minuut erna. Lopen met veel hoogteverschil, wedstrijden, tempo- en intervaldelen vallen af. Buiten, binnen en trail worden apart vergeleken.</p>
<p>Tempo wordt vergeleken met de mediane hartslag van de periode (±7 bpm), hartslag en vermogen met het mediane tempo (±5%). Kleine verschillen binnen die marge worden omgerekend met de verhouding tussen snelheid en hartslag. Ontkoppeling gebruikt alleen ononderbroken, constante lopen van minstens 40 minuten.</p>
<p>De trend vergelijkt de mediaan van het eerste en laatste derde van de lopen. Daarvoor zijn minstens 8 lopen over 4 weken nodig. Een verschil kleiner dan de normale spreiding geldt als stabiel. Weer, terrein, vermoeidheid en materiaal kunnen meespelen. Vermogen toont gemeten belasting, geen fysiologische efficiëntie.</p>
</details></section>"""


PERFORMANCE_SPORTS = {"running": "Hardlopen", "cycling": "Fietsen", "rowing": "Roeien"}
ENVIRONMENT_LABELS = {
    "running": (("outdoor", "Buiten"), ("indoor", "Indoor en virtueel"), ("trail", "Trail")),
    "cycling": (
        ("outdoor", "Weg en gravel"),
        ("mountain", "Mountainbike en veld"),
        ("indoor", "Indoor en virtueel"),
    ),
    "rowing": (("indoor", "Roeimachine"), ("outdoor", "Op het water")),
}
SPORT_CHARTS = {
    "cycling": (
        ("power_at_heart_rate", "Vermogen bij vergelijkbare hartslag", "W", "hoger is beter", 0),
        (
            "heart_rate_at_power",
            "Hartslag bij vergelijkbaar vermogen",
            "bpm",
            "lager is efficiënter",
            0,
        ),
        ("decoupling", "Aerobe ontkoppeling", "%", "lager is beter vol te houden", 1),
    ),
    "rowing": (
        ("power_at_heart_rate", "Vermogen bij vergelijkbare hartslag", "W", "hoger is beter", 0),
        (
            "heart_rate_at_power",
            "Hartslag bij vergelijkbaar vermogen",
            "bpm",
            "lager is efficiënter",
            0,
        ),
        (
            "pace_at_heart_rate",
            "Tempo bij vergelijkbare hartslag",
            "min/500 m",
            "lager is sneller",
            0,
        ),
        (
            "heart_rate_at_pace",
            "Hartslag bij vergelijkbaar tempo",
            "bpm",
            "lager is efficiënter",
            0,
        ),
        (
            "pace_at_stroke_rate",
            "Tempo bij vergelijkbare slagfrequentie",
            "min/500 m",
            "lager is sneller",
            0,
        ),
        ("decoupling", "Aerobe ontkoppeling", "%", "lager is beter vol te houden", 1),
    ),
}
RECORD_SOURCES = {
    "garmin_record": "Garmin-record",
    "race_result": "Wedstrijd",
    "best_effort": "Berekend uit activiteit",
    "garmin_summary": "Garmin-activiteit",
}


def sport_value(metric: str, value: float) -> str:
    if metric.startswith("pace"):
        return f"{duration(value)} /500 m"
    if metric == "decoupling":
        return measure(value, "%", 1)
    return measure(value, "bpm" if metric.startswith("heart_rate") else "W")


def sport_section(report: dict[str, Any], dates: list[date], sport: str, extra: str = "") -> str:
    """Cycling or rowing development with the same charts and trend rules as running."""
    trends, counts, basis = report["trends"], report["counts"], report["comparison_basis"]
    charts = "".join(
        observation_chart(
            report["series"][metric],
            trends[metric],
            dates,
            title,
            unit,
            note,
            digits,
            "activiteiten",
        )
        for metric, title, unit, note, digits in SPORT_CHARTS[sport]
        if metric in report["series"]
    )
    lines = "".join(
        f"<li>{text(title)}: {sport_value(metric, trends[metric]['earlier']['median'])} → "
        f"{sport_value(metric, trends[metric]['recent']['median'])}</li>"
        for metric, title, *_ in SPORT_CHARTS[sport]
        if metric in trends
        and metric != "decoupling"
        and trends[metric]["status"] != "insufficient"
    )
    compared = [
        f"{basis['heart_rate_bpm']} bpm" if basis.get("heart_rate_bpm") else "",
        f"{basis['power_w']} W" if basis.get("power_w") else "",
        f"{duration(basis['pace_s_per_500_m'])} /500 m" if basis.get("pace_s_per_500_m") else "",
        f"{basis['stroke_rate_spm']} spm" if basis.get("stroke_rate_spm") else "",
    ]
    exclusions = "".join(
        f"<li>{AEROBIC_EXCLUSIONS[reason]}: {count}</li>"
        for reason, count in sorted(report["exclusions"].items(), key=lambda item: -item[1])
    )
    metric_counts = "".join(
        f"<li>{text(title)}: {counts[metric]}</li>"
        for metric, title, *_ in SPORT_CHARTS[sport]
        if metric in counts
    )
    source = (
        "<p>De roeimachine of app die de meting vastlegde is niet bekend. Afstand, tempo en vermogen kunnen per machine verschillen; vergelijk daarom bij voorkeur sessies op dezelfde machine.</p>"
        if sport == "rowing"
        else "<p>Snelheid buiten wordt niet vergeleken, omdat terrein, wind en verkeer die sterk bepalen. Elektrisch ondersteunde ritten tellen niet mee.</p>"
    )
    return f"""<section class="panel"><h2>Prestatieontwikkeling</h2>
<p class="insight">Trend: {AEROBIC_STATUS[report["assessment"]]}</p>
<p>{counts["eligible_efficiency_activities"]} vergelijkbare activiteiten{" · vergeleken bij " + " · ".join(part for part in compared if part) if any(compared) else ""}</p>
{f'<ul class="aerobic-changes">{lines}</ul>' if lines else ""}
<div class="health-charts">{charts}{extra}</div>{'<p class="muted">Nog geen vergelijkbare activiteiten in deze periode.</p>' if not charts and not extra else ""}
<details><summary>Hoe de vergelijking werkt</summary>
<p>Activiteiten beoordeeld: {counts["activities_evaluated"]} · geschikt: {counts["eligible_efficiency_activities"]}</p>
<ul>{metric_counts}</ul>{f"<p>Niet meegeteld:</p><ul>{exclusions}</ul>" if exclusions else ""}
<p>Per activiteit telt het eerste constante deel van 15 tot 30 minuten na de eerste 6 minuten, met hetzelfde trendcriterium als bij hardlopen. Vermogen en hartslag worden vergeleken met de mediane waarden van de periode (±7 bpm of ±10% vermogen). Ontkoppeling gebruikt alleen ononderbroken, constante delen van minstens 40 minuten.</p>{source}
</details></section>"""


def record_value(key: str, value: float) -> str:
    if key.startswith("distance_in") or key == "longest_distance":
        return distance(value)
    if key.startswith("distance_") or key == "longest_duration":
        return duration(value)
    if key == "elevation_gain":
        return measure(value, "m")
    return measure(value, "W")


def record_cell(key: str, item: dict[str, Any] | None) -> str:
    if not item:
        return "—"
    value = record_value(key, item["value"])
    if item.get("activity_id") and item.get("linked", True) and item.get("date"):
        path = f"/{'runs' if item['running'] else 'activities'}/{item['activity_id']}"
        return f'<a href="{path}">{value}</a> <span class="muted">· {display_date(date.fromisoformat(item["date"]))}</span>'
    return value


def records_section(records: dict[str, Any]) -> str:
    """Compact all-time and selected-period records with their source."""
    rows = []
    for entry in records["records"]:
        best = entry["all_time"]
        source = RECORD_SOURCES[best["source"]]
        calculated = entry.get("calculated")
        if calculated and (
            calculated["value"] < best["value"]
            if entry["lower_is_better"]
            else calculated["value"] > best["value"]
        ):
            source += f" · berekend {record_value(entry['key'], calculated['value'])}"
        rows.append(
            (
                text(entry["label"]),
                record_cell(entry["key"], best),
                record_cell(entry["key"], entry.get("period")),
                text(source),
            )
        )
    since = records.get("history_since")
    pending = records.get("pending_calculations")
    notes = []
    if since:
        notes.append(
            f"Gebaseerd op de geïmporteerde historie vanaf {display_date(date.fromisoformat(since))}."
        )
    if pending:
        notes.append(f"Records voor {pending} activiteiten worden nog berekend.")
    body = (
        table(("Record", "Beste ooit", "In gekozen periode", "Bron"), rows)
        if rows
        else '<p class="muted">Nog geen records voor deze sport en omgeving.</p>'
    )
    return f"""<section class="panel"><h2>Persoonlijke records</h2>{body}
<p class="muted chart-note">{" ".join(f"<span>{text(note)}</span>" for note in notes)}</p>
<details><summary>Hoe records worden bepaald</summary>
<p>Garmin-records komen uit Garmin Connect en gaan altijd voor. Overige records worden berekend uit de opgeslagen minuutgegevens van aaneengesloten delen zonder pauze van minstens 5 minuten; kortere afstanden zoals 1 km zijn daarmee niet betrouwbaar te bepalen. Een wedstrijd telt als wedstrijdresultaat wanneer de gemeten afstand binnen 1,5% van de standaardafstand ligt. Langste afstand, duur, hoogtemeters en FTP komen uit de Garmin-samenvatting van de activiteit. Records zijn historische referenties, geen maat voor je huidige vorm.</p>
</details></section>"""


def performance_view(
    config: Config, period: str | int, selected: date, surface: str, sport: str = "running"
) -> str:
    zone = ZoneInfo(config.timezone)
    now = utcnow().astimezone(zone)
    today = now.date()
    start, stop = period_bounds(period, selected)
    end = min(today, stop - timedelta(days=1))
    period_end = datetime.combine(stop, time.min, zone)
    cutoff = min(now, period_end)
    local_start = datetime.combine(start, time.min, zone)
    rows: list[sqlite3.Row] = []
    aerobic_rows: list[sqlite3.Row] = []
    record_rows: list[sqlite3.Row] = []
    garmin: dict[str, Any] = {}
    daily: dict[date, dict[str, Any]] = {}
    if (config.data / "analyzer.sqlite3").is_file():
        with open_store(config.data) as store:
            if sport == "running":
                rows = store.activities_between(local_start.timestamp(), cutoff.timestamp())
                daily = health_days(read_health_cache(store, config.timezone, start, end))
            aerobic_rows = period_rows(store, zone, start, end, sport)
            record_rows = store.record_rows()
            garmin = garmin_records(store)
    dates = list(calendar_days(start, end))
    records = personal_records(record_rows, zone, sport, surface, start, end, garmin)
    present = {record_sport(row) for row in record_rows} | {sport}
    sports = select_options(
        ((key, label) for key, label in PERFORMANCE_SPORTS.items() if key in present), sport
    )
    surfaces = select_options(ENVIRONMENT_LABELS[sport], surface)
    controls = period_picker(
        "/performance",
        period,
        selected,
        today,
        (start, stop),
        filters={"sport": "" if sport == "running" else sport, "surface": surface},
        fields={
            "sport": f'<label>Sport <select name="sport">{sports}</select></label>',
            "surface": f'<label>Omgeving <select name="surface">{surfaces}</select></label>',
        },
    )
    report = performance(aerobic_rows, zone, sport, surface)
    if sport != "running":
        extra = ""
        if sport == "cycling":
            ftp: dict[date, float] = {}
            for row in reversed(aerobic_rows):
                if environment("cycling", row["kind"]) != surface:
                    continue
                if (value := json.loads(row["metrics"] or "{}").get("ftp_w")) is not None:
                    ftp[datetime.fromtimestamp(row["started"], zone).date()] = value
            best: dict[date, float] = {}
            for row in record_rows:
                day = datetime.fromtimestamp(row["started"], zone).date()
                if (
                    start <= day <= end
                    and record_sport(row) == "cycling"
                    and environment("cycling", row["kind"]) == surface
                    and row["efforts_version"] == EFFORTS_VERSION
                    and (watts := json.loads(row["efforts"]).get("power_w", {}).get("1200"))
                ):
                    best[day] = max(watts, best.get(day, 0))
            if ftp:
                values = list(ftp.values())
                chart = chart_series(
                    "Vastgelegde FTP", "W", dates, [ftp.get(day) for day in dates], scatter=True
                )
                extra += (
                    f'<div>{chart}<p class="muted chart-note"><span>{len(ftp)} ritten</span> · '
                    f"<span>{measure(values[0], 'W')} → {measure(values[-1], 'W')}</span> · "
                    "<span>FTP zoals Garmin die bij de rit vastlegde</span></p></div>"
                )
            if best:
                chart = chart_series(
                    "Beste 20 minuten vermogen per rit",
                    "W",
                    dates,
                    [round(best[day]) if day in best else None for day in dates],
                    scatter=True,
                )
                extra += (
                    f'<div>{chart}<p class="muted chart-note"><span>{len(best)} ritten</span> · '
                    "<span>alleen aaneengesloten vermogensmetingen</span> · "
                    "<span>hangt af van de inspanning van de rit</span></p></div>"
                )
        return layout(
            "Prestaties",
            f"""<div class="heading page-intro"><div><h1>Prestaties</h1><p class="muted"><span>{text(PERFORMANCE_SPORTS[sport])}</span> · <span>{text(period_title(period, start, stop))}</span></p></div></div>{controls}
{sport_section(report, dates, sport, extra)}{records_section(records)}""",
        )
    runs = [row for row in rows if row["is_run"] and running_surface(row["kind"]) == surface]
    efficiency_view = aerobic_section(report, dates) + records_section(records)
    thresholds: dict[date, float] = {}
    threshold_pace: dict[date, float] = {}
    threshold_power: dict[date, float] = {}
    distances: dict[date, float] = {}
    race_rows = []
    for row in reversed(runs):
        when = datetime.fromtimestamp(row["started"], zone)
        metrics = json.loads(row["metrics"] or "{}")
        if (threshold := saved_friel(row)) and (
            threshold.get("confidence") in {"recorded", "configured"}
            or threshold.get("source") == "garmin_activity"
        ):
            thresholds[when.date()] = threshold["lthr_bpm"]
        if threshold_speed := row["threshold_speed_mps"]:
            threshold_pace[when.date()] = 1000 / threshold_speed
        if threshold_watts := row["threshold_power_w"]:
            threshold_power[when.date()] = threshold_watts
        if value := metrics.get("distance_m"):
            distances[when.date()] = max(value / 1000, distances.get(when.date(), 0))
        if classify(row["kind"], metrics, row_run_analysis(row)).kind == "race":
            race_rows.append(
                (
                    activity_link(row, display_date(when.date())),
                    distance(metrics.get("distance_m")),
                    duration(metrics.get("timer_s")),
                )
            )
    fitness = "".join(
        (
            chart_series(
                "Garmin VO₂max-schatting",
                "mL/kg/min",
                dates,
                [daily.get(day, {}).get("vo2_max_generic") for day in dates],
            ),
            chart_series(
                "Lactaatdrempelhartslag", "bpm", dates, [thresholds.get(day) for day in dates]
            ),
            chart_series(
                "Garmin-drempeltempo", "min/km", dates, [threshold_pace.get(day) for day in dates]
            ),
            chart_series(
                "Garmin-drempelvermogen", "W", dates, [threshold_power.get(day) for day in dates]
            ),
            chart_series(
                "Langste loop per dag", "km", dates, [distances.get(day) for day in dates]
            ),
        )
    )
    trends = weekly_charts(
        runs, min(now, period_end - timedelta(microseconds=1)), start, ongoing=stop > today
    )
    races = '<p class="muted">Geen expliciet gemarkeerde wedstrijden in deze selectie.</p>'
    if race_rows:
        races = table(("Datum", "Afstand", "Tijd"), race_rows[-15:])
    return layout(
        "Prestaties",
        f"""<div class="heading page-intro"><div><h1>Prestaties</h1><p class="muted">{text(period_title(period, start, stop))}</p></div></div>{controls}
{efficiency_view}
<section class="panel"><h2>Conditie en afstand</h2><div class="health-charts">{fitness}</div>{'<p class="muted">Nog geen prestatiemetingen in deze periode.</p>' if not fitness else ""}
<details><summary>Wedstrijden</summary>{races}</details></section>
<details class="panel"><summary>Loopvolume en regelmaat</summary>{trends}</details>""",
    )


def zone_summary(
    activities: list[sqlite3.Row],
    pending: int,
    csrf: str,
    period: str,
    start: date,
    backoff: str,
    initialized: bool,
    profile: AthleteProfile,
    partial: bool,
    selected_day: date,
    *,
    running: bool = True,
) -> str:
    groups: dict[tuple[str, tuple[int, ...]], list[float]] = {}
    total = [0.0] * len(ZONE_LABELS)
    covered = 0
    runs = [row for row in activities if row["is_run"]]
    refresh_needed = False
    for row in activities:
        result = activity_zones(row)
        if row["is_run"]:
            refresh_needed |= not has_friel_time(saved_friel(row))
        if result is None:
            refresh_needed = True
            continue
        covered += 1
        key = (result["sport"], tuple(result["floors"]))
        group = groups.setdefault(key, [0.0] * len(ZONE_LABELS))
        for index, seconds in enumerate(result["seconds"]):
            group[index] += seconds
            total[index] += seconds
    action = ""
    if initialized and not pending and refresh_needed:
        action = f'''<form method="post" action="/summary/zones"><input type="hidden" name="csrf" value="{text(csrf)}">
<input type="hidden" name="period" value="{period}"><input type="hidden" name="date" value="{selected_day.isoformat()}"><input type="hidden" name="from" value="{start.isoformat()}">
<button type="submit">Zonetijd ophalen</button></form>'''
    status = f"{covered} van {len(activities)} activiteiten met gemeten zonetijd · {duration(sum(total) if covered else None)} opgenomen."
    if pending:
        status += f" {pending} in de wachtrij. Vernieuw de pagina om de voortgang te zien."
        if backoff:
            status += f" Garmin-aanvragen worden hervat na {backoff}."
    coached = distribution_for_rows(runs)
    coach = (
        running_distribution(
            coached,
            profile if period != "day" else None,
            partial=partial,
            race=any(row_classification(row).kind == "race" for row in runs),
        )
        if running
        else ""
    )
    references = [report for row in runs if (report := saved_friel(row))]
    if references:
        coach += f"<details><summary>Gebruikte drempels en herkomst</summary>{friel_references(references)}</details>"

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
        '<p class="muted">Een Garmin-zoneprofiel en een activiteitsopname met hartslag zijn nodig.</p>'
        if activities
        else ""
    )
    if covered:
        profiles = [
            (
                text(SPORT_LABELS.get(sport, sport)),
                text(" / ".join(map(str, floors))),
                *(duration(seconds) for seconds in times),
            )
            for (sport, floors), times in sorted(groups.items())
        ]
        breakdown = f"""{table(("Zone", "Opgenomen tijd", "Aandeel"), rows)}
<details><summary>Per Garmin-zoneprofiel</summary>{table(("Profiel", "Zonegrenzen (bpm)", "Onder Z1", "Z1", "Z2", "Z3", "Z4", "Z5"), profiles)}</details>
<p class="muted">De totale zonetijd gebruikt de zonenummers uit het opgeslagen profiel per activiteit.</p>"""
    return f'<section class="panel" id="zone-time"><h2>Tijd per hartslagzone</h2>{coach}<details><summary>Garmin-zones en historische verwerking</summary>{action}<p class="muted" role="status">{text(status)}</p>{breakdown}</details></section>'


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
        label = HEALTH_LABELS[key]
        if key == "body_battery_latest":
            label = (
                "Body Battery (laatste waarde per dag)"
                if period != "day"
                else "Laatste Body Battery"
            )
        last = measured[-1][0]
        value, basis = period_health_value(key, unit, measured, daily=period == "day")
        formatted = health_value(value, unit)
        details.append(
            (text(label), text(basis), formatted, str(len(measured)), display_date(last))
        )
        if key not in featured:
            continue
        label = f"{label} ({basis.lower()})" if basis != "Gemeten" else label
        note = f"{len(measured)} dagen met metingen" if period != "day" else ""
        if basis == "Laatste":
            note = f"{display_date(last)} · {note}"
        note_html = f'<span class="muted summary-note">{text(note)}</span>' if note else ""
        items.append(f"<div><dt>{text(label)}</dt><dd>{formatted}{note_html}</dd></div>")
    content = f'<dl class="metrics">{"".join(items)}</dl>' if items else ""
    if details:
        content += f'<details class="summary-details"><summary>Alle gezondheidsmetingen</summary>{table(("Meting", "Berekening", "Waarde", "Meetdagen", "Laatste meetdag"), details)}</details>'
    else:
        content = '<p class="muted">Voor deze periode zijn geen gezondheidsmetingen opgeslagen.</p>'
    action = ""
    missing = any(
        (day, dataset) not in cache
        for day in calendar_days(start, end)
        for dataset in HISTORY_DATASETS
    ) or (period == "day" and any((end, dataset) not in cache for dataset in DATASETS))
    if (
        initialized
        and (missing or pending)
        and (end - start).days < max(HEALTH_WINDOWS)
        and period in CALENDAR_PERIODS
    ):
        action = f'''<form method="post" action="/summary/health"><input type="hidden" name="csrf" value="{text(csrf)}">
<input type="hidden" name="period" value="{period}"><input type="hidden" name="date" value="{start.isoformat()}">
<button type="submit"{" disabled" if pending else ""}>Gezondheidsgegevens aanvullen</button></form>'''
    status = (
        "Gezondheidssynchronisatie staat in de wachtrij. Vernieuw de pagina om de voortgang te zien."
        if pending
        else ""
    )
    if pending and backoff:
        status += f" Garmin-aanvragen worden hervat na {backoff}."
    if (
        sync_result
        and sync_result["date"] == end.isoformat()
        and sync_result["days"] == (end - start).days + 1
        and sync_result["warnings"]
    ):
        status += " Garmin-synchronisatie gaf " + ", ".join(sync_result["warnings"]) + "."
    status_view = f'<p class="muted" role="status">{text(status.strip())}</p>' if status else ""
    return f"""<section class="panel" id="period-health"><div class="heading"><h2>Gezondheid en herstel</h2>
<div class="summary-actions"><a href="{text(health_url(end, period))}">Gezondheidsdetails</a>{action}</div></div>{status_view}{content}</section>"""


def planned_workouts(report: dict[str, Any]) -> str:
    status = report["status"]
    notes = []
    if status == "unavailable":
        details = ", ".join(report["warnings"])
        notes.append(
            f"De Garmin-agenda kon niet worden opgehaald{f' ({details})' if details else ''}."
        )
    elif status == "stale":
        notes.append("Het verversen is mislukt. De laatst opgehaalde agenda wordt getoond.")
    if report["fetched_at"] and status in {"available", "stale"}:
        checked = clock_time(report["fetched_at"], ZoneInfo(report["timezone"]))
        notes.append(f"Agenda gecontroleerd op {checked}.")
    rows = []
    for entry in report["entries"]:
        day = date.fromisoformat(entry["date"])
        label = f"{weekday_name(day)} {display_date(day)}"
        rows.append((label, verbatim(entry["title"])))
    if not rows and status in {"available", "stale"}:
        notes.append("Garmin heeft voor deze periode niets gepubliceerd.")
    note = f'<p class="muted">{text(" ".join(notes))}</p>' if notes else ""
    first, last = (
        display_date(date.fromisoformat(report[key])) for key in ("start_date", "end_date")
    )
    dates = f"{first} t/m {last}"
    entries = table(("Datum", "Training of evenement"), rows) if rows else ""
    return f'<section class="panel"><div class="heading"><h2>Geplande Garmin-trainingen</h2><a href="/planner">Naar agenda</a></div><p class="muted">{text(dates)}</p>{entries}{note}</section>'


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
    load_history: list[ActivityScore],
    run_load_history: list[ActivityScore],
    load_view: str,
    profile: AthleteProfile,
    development: str,
    workload: str,
    volume_change: str,
    volume_reference: str,
    *,
    sport: str = "",
    sports: dict[str, tuple[str, ...]] | None = None,
) -> str:
    running_view = sport in {"", "running"}
    groups: dict[str, list[dict[str, Any]]] = {}
    sessions = []
    by_day: dict[date, list[dict[str, Any]]] = {}
    running_metrics = []
    kinds: dict[str, int] = {}
    for row in activities:
        metrics = json.loads(row["metrics"] or "{}")
        name = activity_name(row["kind"])
        groups.setdefault(sport_key(row), []).append(metrics)
        if row["is_run"]:
            running_metrics.append(metrics)
            category = row_classification(row).kind
            kinds[category] = kinds.get(category, 0) + 1
        when = datetime.fromtimestamp(row["started"], zone)
        by_day.setdefault(when.date(), []).append(metrics)
        load = metrics.get("activity_training_load")
        sessions.append(
            (
                activity_link(row, name),
                text(clock_time(when.isoformat(), zone)),
                distance(metrics.get("distance_m")),
                duration(metrics.get("timer_s")),
                activity_load_reading(
                    load, row["started"], run_load_history if row["is_run"] else load_history
                ),
                *(measure(metrics.get(key), "", 1) for key in EFFECT_LABELS),
            )
        )
    custom = f"&from={start.isoformat()}" if period == "custom" else ""
    sport_rows = [
        (
            f'<a href="{text(summary_url(period, selected, key) + custom)}">{text(sport_label(key))}</a>',
            str(len(group)),
            *training_totals(group),
        )
        for key, group in sorted(groups.items(), key=lambda item: sport_label(item[0]))
    ]
    summary = table(("Sport", "Activiteiten", "Afstand", "Tijd", "Trainingsbelasting"), sport_rows)
    details = table(
        *relevant_columns(
            (
                "Activiteit",
                "Start",
                "Afstand",
                "Tijd",
                "Trainingsbelasting",
                *EFFECT_LABELS.values(),
            ),
            sessions,
        )
    )
    all_metrics = [metrics for group in groups.values() for metrics in group]
    _, total_time, load = training_totals(all_metrics)
    running_distance, _, _ = training_totals(running_metrics)
    elevation = [
        metrics["elevation_gain_m"] for metrics in all_metrics if "elevation_gain_m" in metrics
    ]
    headline = (
        ("Activiteiten", len(activities)),
        ("Hardloopafstand", running_distance),
        ("Trainingstijd", total_time),
        ("Hoogtemeters stijgen", measure(sum(elevation) if elevation else None, "m")),
        ("Trainingsbelasting", load),
    )
    totals = "".join(
        f"<div><dt>{text(label)}</dt><dd>{text(value)}</dd></div>" for label, value in headline
    )
    by_sport = (
        f'<details class="panel"><summary>Alle sporten en trainingstotalen</summary><dl class="metrics">{totals}</dl>{summary}</details>'
        if sessions and not sport
        else ""
    )
    activity_details = (
        f'<section class="panel"><h2>Activiteiten</h2>{details}</section>' if sessions else ""
    )
    effects = ""
    if sessions:
        effect_rows = []
        for key, label in EFFECT_LABELS.items():
            values = [metrics[key] for metrics in all_metrics if key in metrics]
            effect_rows.append(
                (
                    label,
                    measure(mean(values), "/ 5", 1) if values else "—",
                    measure(max(values), "/ 5", 1) if values else "—",
                    f"{len(values)} van {len(activities)}",
                )
            )
        effects = (
            '<section class="panel"><h2>Trainingseffect</h2>'
            + table(("Garmin-score", "Gemiddeld", "Hoogste", "Activiteiten met score"), effect_rows)
            + '<p class="muted chart-note">Garmin geeft elke activiteit een score van 0 tot 5. '
            "Hier zie je het gemiddelde en de hoogste score van de gemeten activiteiten.</p></section>"
        )
    by_date = ""
    if period != "day":
        daily = []
        for day in calendar_days(start, min(today, end - timedelta(days=1))):
            metrics = by_day.get(day, [])
            daily.append(
                (
                    f'<a href="{text(summary_url("day", day, sport))}">{display_date(day)}</a>',
                    str(len(metrics)),
                    *training_totals(metrics),
                )
            )
        by_date = f'<details class="panel"><summary>Dagelijkse trainingstotalen</summary>{table(("Datum", "Activiteiten", "Afstand", "Tijd", "Trainingsbelasting"), daily)}</details>'
    period_label = period_title(period, start, end)
    partial = start <= today < end
    latest = min(today, end - timedelta(days=1))
    selected_days = (latest - start).days + 1
    fields = {"sport": sport_select(sports or {}, sport)}
    if period == "custom":
        fields["from"] = (
            f'<label>Vanaf <input type="date" name="from" value="{start.isoformat()}" max="{today.isoformat()}"></label>'
        )
    controls = period_picker(
        "/summary",
        period,
        selected,
        today,
        (start, end),
        filters={"sport": sport},
        fields=fields,
        actions=f'<a href="{text(comparison_url(period, selected))}">Periodes vergelijken</a>',
    )
    types = (
        '<section class="panel"><h2>Trainingstypen</h2>'
        + kpi_strip(
            (CLASSIFICATIONS[key], str(count), "")
            for key, count in sorted(kinds.items(), key=lambda item: -item[1])
        )
        + '<p class="muted chart-note">Trainingstypen komen uit Garmin-stappen of worden afgeleid uit gemeten zonetijd en duur.</p></section>'
        if kinds
        else ""
    )
    advanced = (
        f'<details class="panel"><summary>Gezondheid, trainingseffect en dagelijkse details</summary>{effects}'
        f"{summary_health(cache, period, start, latest, csrf, initialized, health_pending, backoff, sync_result)}{by_date}{weeks if running_view else ''}</details>"
    )
    label = sport_label(sport) if sport else ""
    volume = (
        f'<section class="panel"><h2>Hardloopvolume</h2>{volume_change}{volume_summary(activities, profile, selected_days, partial=partial)}{volume_reference}</section>'
        if running_view
        else f'<section class="panel"><h2>Volume {text(label.lower())}</h2>{sport_volume(activities, selected_days, partial=partial)}</section>'
    )
    return layout(
        "Trainingsoverzicht",
        f'<div class="heading"><div><h1>Training</h1><p class="muted">{text(period_label)}{f" · {text(label)}" if label else ""}{" · Lopende periode" if partial else ""}</p></div><a href="/planner">Naar agenda</a></div>{controls}'
        f"{volume}"
        f"{zone_summary(activities, pending, csrf, period, start, backoff, initialized, profile, partial, selected, running=running_view)}"
        f'{load_view}{workload}<section class="panel"><h2>Volume en regelmaat</h2>{development}</section>'
        f"{types}{activity_details}{by_sport}{planned}{advanced}",
    )


def similar_runs(
    payload: dict[str, Any],
    entries: list[sqlite3.Row],
    zone: ZoneInfo,
    classification: Classification,
) -> str:
    target = {
        key: item["value"] for key, item in payload["metrics"].items() if item["value"] is not None
    }
    match_rows = []
    for row in reversed(entries):
        if not row["is_run"] or not row["report_ready"]:
            continue
        metrics = json.loads(row["metrics"] or "{}")
        if row_classification(row).kind != classification.kind or not comparable(
            target, metrics, payload["activity_type"], row["kind"]
        ):
            continue
        when = datetime.fromtimestamp(row["started"], zone)
        match_rows.append(
            (
                activity_link(row, clock_time(when.isoformat(), zone)),
                distance(metrics.get("distance_m")),
                per_km(pace(metrics.get("speed_mps"))),
                measure(metrics.get("heart_rate_bpm"), "bpm"),
                measure(metrics.get("elevation_gain_m"), "m"),
                f'<a href="/health?date={when.date().isoformat()}">Gezondheid</a>',
            )
        )
    current = f'<p class="muted">Deze hardlooptraining {per_km(payload["average_pace_s_per_km"]["value"])} · {measure(target.get("heart_rate_bpm"), "bpm")}</p>'
    content = (
        table(
            (
                "Datum hardlooptraining",
                "Afstand",
                "Tempo",
                "Gem. hartslag",
                "Hoogtemeters stijgen",
                "Herstel",
            ),
            match_rows,
        )
        if match_rows
        else '<p class="muted">Geen vergelijkbare hardlooptrainingen in de afgelopen 42 dagen.</p>'
    )
    return f'<section class="panel" id="similar-runs"><h2>Vergelijkbare hardlooptrainingen</h2>{current}{content}<p class="muted">Selectie op omgeving, herkend trainingstype, afstand, duur, hartslag en waar beschikbaar hoogtemeters.</p></section>'


def planned_duration(step: dict[str, Any]) -> str:
    value = step["duration"]
    match step["duration_type"]:
        case "TIME":
            return duration(value)
        case "DISTANCE":
            return measure(value, "m")
        case "REPS":
            return health_value(value, "herhalingen")
        case "REPEAT_UNTIL_STEPS_CMPLT" if value is not None and step["target"] is not None:
            return f"Herhaal vanaf stap {int(value) + 1} × {int(step['target'])}"
        case _:
            return "—"


def planned_target(step: dict[str, Any], running: bool) -> str:
    low, high = step["low"], step["high"]
    target = step["target"]
    label = step["target_type"]
    if not label or label == "OPEN" or step["duration_type"] == "REPEAT_UNTIL_STEPS_CMPLT":
        return "—"
    target_label = WORKOUT_TARGETS.get(label, "Overig doel")
    if target:
        return f"{target_label} zone {int(target)}"
    if label == "SPEED" and low is not None and high is not None and 0.1 <= low <= high <= 20:
        if running:
            return f"{duration(1000 / high)} – {duration(1000 / low)} /km"
        return f"{format_number(low * 3.6, 1)} – {format_number(high * 3.6, 1)} km/h"
    return target_label


def friel_detail(report: dict[str, Any] | None) -> str:
    heading = "<h3>Tijd per hartslagzone</h3>"
    if report is None:
        return f'{heading}<p class="muted">Er is nog geen bruikbare Garmin-lactaatdrempel beschikbaar voor deze analyse.</p>'
    seconds = report["seconds"] if has_friel_time(report) else [None] * len(FRIEL_ZONE_LABELS)
    rows = [
        (label, bounds, duration(time_s))
        for label, bounds, time_s in zip(
            FRIEL_ZONE_LABELS, heart_rate_ranges(report["floors"]), seconds, strict=True
        )
    ]
    primary = running_distribution(
        distribution([(report, report.get("timer_s"))]), floors=report["floors"]
    )
    return (
        heading
        + primary
        + "<details><summary>Drempel en Friel-subzones</summary>"
        + friel_references([report])
        + table(("Zone", "Bereik", "Gemeten tijd"), rows)
        + "</details>"
    )


def workout_execution(steps: dict[int, dict[str, Any]], laps: list[dict[str, Any]]) -> str:
    work = [
        (steps[lap["step"]], lap)
        for lap in laps
        if steps[lap["step"]]["intensity"] in {"ACTIVE", "INTERVAL"}
    ]
    speed_targets = [
        (step, lap)
        for step, lap in work
        if step["target_type"] == "SPEED"
        and step["low"]
        and step["high"]
        and step["low"] <= step["high"]
        and lap["speed_mps"] is not None
    ]
    findings = []
    if speed_targets:
        hits = sum(step["low"] <= lap["speed_mps"] <= step["high"] for step, lap in speed_targets)
        findings.append(
            f"{hits} van {len(speed_targets)} gekoppelde werkintervallen met expliciete tempoband haalden hun doel"
        )
    for step_index in {lap["step"] for _, lap in work}:
        repeated = [lap for _, lap in work if lap["step"] == step_index and lap["pace_s_per_km"]]
        if len(repeated) < 3:
            continue
        speeds = [lap["pace_s_per_km"] for lap in repeated]
        findings.append(
            f"stap {step_index + 1} had {format_number(max(speeds) - min(speeds), 0)} s/km tempospreiding"
        )
        first, last = repeated[0], repeated[-1]
        pace_delta = last["pace_s_per_km"] - first["pace_s_per_km"]
        findings.append(f"laatste t.o.v. eerste herhaling {pace_delta:+.0f} s/km")
        if first["heart_rate_bpm"] is not None and last["heart_rate_bpm"] is not None:
            findings.append(f"hartslag {last['heart_rate_bpm'] - first['heart_rate_bpm']:+.0f} bpm")
    recoveries = [lap for lap in laps if steps[lap["step"]]["intensity"] in {"RECOVERY", "REST"}]
    recovery_timer = [lap["timer_s"] for lap in recoveries if lap["timer_s"] is not None]
    if recovery_timer:
        findings.append(
            f"{len(recoveries)} herstelrondes · mediaan {duration(median(recovery_timer))}"
        )
    if not findings:
        return ""
    return f'<p class="insight">{text(" · ".join(findings))}.</p>'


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
    state = (report or {}).get("status")
    action = ""
    notes = []
    if pending:
        notes.append("Analyse wordt verwerkt. Vernieuw de pagina om de voortgang te zien.")
    elif state == "retry" and report:
        notes.append("Garmin-gegevens konden tijdelijk niet worden opgehaald.")
        if retry := retry_time(report["retry_at"], zone):
            notes.append(f"Automatische nieuwe poging na {retry}.")
        action = f'''<form method="post" action="/{base}/{activity_id}/analysis">
<input type="hidden" name="csrf" value="{text(csrf)}"><button class="secondary" type="submit">Nu opnieuw proberen</button></form>'''
    elif state != "complete":
        notes.append("Analyse wacht op automatische verwerking.")
    elif report and report["errors"]:
        notes.append("Niet alle gegevens zijn beschikbaar bij Garmin.")
    if state != "complete" and (retry := retry_time(retry_at, zone)):
        notes.append(f"Garmin-aanvragen worden hervat na {retry}.")
    header = f'<div class="heading"><h2>Trainingsanalyse</h2>{action}</div>'
    if notes:
        header += f'<p class="muted" role="status">{text(" ".join(notes))}</p>'
    if not report:
        return f'<section class="panel" id="training-analysis">{header}<p class="muted">Tijd per hartslagzone en eventuele trainingsstappen verschijnen hier na de automatische analyse.</p></section>'
    body = ""
    zones = report["zones"]
    if zones and zones["seconds"] is not None and sum(zones["seconds"]) > 0:
        floors, seconds = zones["floors"], zones["seconds"]
        total = sum(seconds)
        labels = heart_rate_ranges(floors)
        rows = [
            (
                "Onder zone 1" if index == 0 else f"Zone {index}",
                text(label),
                duration(seconds[index]),
                zone_meter(
                    "Onder zone 1" if index == 0 else f"Zone {index}", seconds[index], total
                ),
            )
            for index, label in enumerate(labels)
        ]
        as_of = clock_time(datetime.fromtimestamp(zones["fetched"], UTC).isoformat(), zone)
        sport = SPORT_LABELS.get(zones["sport"], "Overig")
        body += f'<h3>Garmin-hartslagzones</h3><p class="muted">Zoneprofiel {text(sport)} gecontroleerd op {text(as_of)}. Hartslag gemeten tijdens {duration(total)} van {duration(zones["timer_s"])} timertijd.</p>'
        body += table(("Zone", "Bereik", "Opgenomen tijd", "Aandeel van de opgenomen tijd"), rows)
    else:
        body += '<h3>Garmin-hartslagzones</h3><p class="muted">Garmin-zone-instellingen of bruikbare hartslagmetingen ontbreken.</p>'
    zone_details = body
    body = "<h3>Gepland en uitgevoerd</h3>"
    if not report["workouts"]:
        body += '<p class="muted">Garmin leverde geen bijbehorende trainingsstappen.</p>'
    for workout in report["workouts"]:
        steps = workout["steps"]
        plan = {step["index"]: step for step in steps}
        rows = [
            (
                str(step["index"] + 1),
                WORKOUT_INTENSITIES.get(step["intensity"], "—"),
                planned_duration(step),
                planned_target(step, running),
            )
            for step in steps
        ]
        body += table(("Stap", "Inspanning", "Geplande duur", "Doel"), rows)
        if report["matched_laps"]:
            body += workout_execution(plan, report["matched_laps"])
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
                        "Binnen bereik"
                        if step["target_type"] == "SPEED"
                        and step["low"]
                        and step["high"]
                        and step["low"] <= step["high"]
                        and lap["speed_mps"] is not None
                        and step["low"] <= lap["speed_mps"] <= step["high"]
                        else "Buiten bereik"
                        if step["target_type"] == "SPEED"
                        and step["low"]
                        and step["high"]
                        and step["low"] <= step["high"]
                        and lap["speed_mps"] is not None
                        else "—",
                    )
                )
            body += table(
                (
                    "FIT-ronde",
                    "Trainingsstap",
                    "Geplande duur",
                    "Doel",
                    "Werkelijke tijd",
                    "Afstand",
                    "Werkelijk tempo" if running else "Werkelijke snelheid",
                    "Gem. hartslag",
                    "Gem. vermogen",
                    "Tempodoel",
                ),
                actual,
            )
        else:
            body += '<p class="muted">De FIT-rondes konden niet worden gekoppeld aan deze trainingsstappen.</p>'
    if report["errors"]:
        zone_details += (
            '<p class="muted">Importdiagnose '
            + text(", ".join(f"{key} {code}" for key, code in report["errors"].items()))
            + ".</p>"
        )
    if running:
        body += friel_detail(report.get("friel"))
    body += f'<details><summary>Garmin-zones en diagnose</summary>{zone_details}<p class="muted">Gecontroleerd op {text(clock_time(report["checked_at"], zone))}.</p></details>'
    return f'<section class="panel" id="training-analysis">{header}{body}</section>'


def chatgpt_analysis_panel(
    analysis: sqlite3.Row | None, zone: ZoneInfo, csrf: str, *, running: bool
) -> str:
    if analysis is None:
        return ""
    saved_at = datetime.fromtimestamp(analysis["updated_at"], UTC).isoformat()
    path = f"/{'runs' if running else 'activities'}/{analysis['activity_id']}"
    return f"""<section class="panel" id="chatgpt-analysis"><h2>ChatGPT-analyse</h2>
<p class="muted">Laatst opgeslagen <time datetime="{saved_at}">{text(clock_time(saved_at, zone))}</time></p>
<div class="chatgpt-analysis-content" translate="no">{ANALYSIS_MARKDOWN.render(analysis["markdown"])}</div>
<form method="post" action="{path}/chatgpt-analysis/remove">
<input type="hidden" name="csrf" value="{text(csrf)}">
<button class="secondary" data-confirm="Deze ChatGPT-analyse verwijderen?">Analyse verwijderen</button></form></section>"""


def analysis_shortcut(analysis: sqlite3.Row | None, zone: ZoneInfo) -> str:
    if analysis is None:
        return ""
    saved_at = datetime.fromtimestamp(analysis["updated_at"], UTC).isoformat()
    return (
        '<p class="analysis-shortcut"><a href="#chatgpt-analysis">ChatGPT-analyse lezen</a> '
        f'<span class="muted">· opgeslagen {text(clock_time(saved_at, zone))}</span></p>'
    )


# Essential measurements per sport; other available values stay under "Meer metingen".
PRIMARY_MEASUREMENTS = {
    "cycling": frozenset(
        {
            "distance_m",
            "timer_s",
            "speed_mps",
            "heart_rate_bpm",
            "cycling_cadence_rpm",
            "power_w",
            "normalized_power_w",
            "elevation_gain_m",
            "activity_training_load",
        }
    ),
    "rowing": frozenset(
        {
            "distance_m",
            "timer_s",
            "rowing_pace_s_per_500_m",
            "stroke_rate_spm",
            "heart_rate_bpm",
            "power_w",
            "activity_training_load",
        }
    ),
    "walking": frozenset(
        {
            "distance_m",
            "timer_s",
            "speed_mps",
            "heart_rate_bpm",
            "elevation_gain_m",
            "activity_training_load",
        }
    ),
    "other": frozenset(
        {
            "distance_m",
            "timer_s",
            "speed_mps",
            "heart_rate_bpm",
            "power_w",
            "activity_training_load",
        }
    ),
}
PRIMARY_MEASUREMENTS["hiking"] = PRIMARY_MEASUREMENTS["walking"]


def activity_detail(
    activity: sqlite3.Row,
    zone: ZoneInfo,
    import_status: str,
    training: str,
    load_history: list[ActivityScore],
    shortcut: str = "",
    analysis: dict[str, Any] | None = None,
) -> str:
    activity_id = activity["id"]
    title = activity_name(activity["kind"])
    sport = stored_sport(activity)
    start = datetime.fromtimestamp(activity["started"], UTC).isoformat()
    report = json.loads(activity["payload"]) if activity["payload"] else None
    metrics = (
        {**json.loads(activity["metrics"]), **report["metrics"]}
        if report
        else json.loads(activity["metrics"])
    )
    if report:
        metrics.update(report.get("derived_metrics", {}))
    if sport == "rowing" and "rowing_pace_s_per_500_m" not in metrics:
        speed = metrics.get("speed_mps", 0)
        if speed < 0.1 and metrics.get("timer_s", 0) > 0:
            speed = metrics.get("distance_m", 0) / metrics["timer_s"]
        if speed >= 0.1:
            metrics["rowing_pace_s_per_500_m"] = 500 / speed
    if activity["kind"] in INDOOR_TYPES:
        metrics = {
            key: value
            for key, value in metrics.items()
            if value or key not in {"elevation_gain_m", "elevation_loss_m"}
        }
    fields = (
        ("Afstand", "distance_m", distance),
        ("Timertijd", "timer_s", duration),
        ("Tijd in beweging", "moving_s", duration),
        ("Verstreken tijd", "elapsed_s", duration),
        *(
            (
                ("Gemiddelde snelheid", "speed_mps", lambda n: activity_rate(n, sport)),
                ("Hoogste snelheid", "max_speed_mps", lambda n: activity_rate(n, sport)),
                ("Gemiddelde cadans", "cycling_cadence_rpm", lambda n: measure(n, "rpm")),
                ("Hoogste cadans", "max_cycling_cadence_rpm", lambda n: measure(n, "rpm")),
                ("Genormaliseerd vermogen", "normalized_power_w", lambda n: measure(n, "W")),
                ("FTP bij activiteit", "ftp_w", lambda n: measure(n, "W")),
                ("Intensiteitsfactor", "intensity_factor", lambda n: measure(n, "", 2)),
                ("Trainingsstress (TSS)", "training_stress_score", lambda n: measure(n, "", 1)),
                ("Geleverd werk", "total_work_kj", lambda n: measure(n, "kJ", 1)),
                (
                    "Vermogensbalans links / rechts",
                    "left_power_balance_pct",
                    lambda n: f"{measure(n, '%', 1)} / {measure(100 - n, '%', 1)}",
                ),
            )
            if sport == "cycling"
            else (
                ("Gemiddeld tempo", "rowing_pace_s_per_500_m", lambda n: f"{duration(n)} /500 m"),
                ("Slagfrequentie", "stroke_rate_spm", lambda n: measure(n, "spm")),
                ("Hoogste slagfrequentie", "max_stroke_rate_spm", lambda n: measure(n, "spm")),
                ("Aantal slagen", "stroke_count", lambda n: measure(n, "")),
                ("Afstand per slag", "distance_per_stroke_m", lambda n: measure(n, "m", 2)),
            )
            if sport == "rowing"
            else (
                ("Gemiddeld tempo", "speed_mps", lambda n: activity_rate(n, sport)),
                ("Stappen", "steps", lambda n: measure(n, "")),
                ("Cadans", "cadence_spm", lambda n: measure(n, "spm")),
            )
            if sport in {"walking", "hiking"}
            else (("Gemiddelde snelheid", "speed_mps", lambda n: activity_rate(n, sport)),)
        ),
        ("Gemiddelde hartslag", "heart_rate_bpm", lambda n: measure(n, "bpm")),
        ("Hoogste hartslag", "max_heart_rate_bpm", lambda n: measure(n, "bpm")),
        ("Gemiddeld vermogen", "power_w", lambda n: measure(n, "W")),
        ("Hoogste vermogen", "max_power_w", lambda n: measure(n, "W")),
        ("Hoogtemeters stijgen", "elevation_gain_m", lambda n: measure(n, "m")),
        ("Hoogtemeters dalen", "elevation_loss_m", lambda n: measure(n, "m")),
        ("Calorieën", "calories_kcal", lambda n: measure(n, "kcal")),
        (
            "Trainingsbelasting",
            "activity_training_load",
            lambda value: activity_load_reading(
                value, activity["started"], load_history, detail=True
            ),
        ),
        *((label, key, lambda n: measure(n, "/ 5", 1)) for key, label in EFFECT_LABELS.items()),
    )
    available = [
        (label, key, formatter)
        for label, key, formatter in fields
        if key in metrics and (key not in {"speed_mps", "max_speed_mps"} or metrics[key] >= 0.1)
    ]
    primary_keys = PRIMARY_MEASUREMENTS.get(sport, PRIMARY_MEASUREMENTS["other"])

    def values(primary: bool) -> str:
        return "".join(
            f"<div><dt>{text(label)}</dt><dd>{formatter(metrics[key])}</dd></div>"
            for label, key, formatter in available
            if (key in primary_keys) == primary
        )

    primary, secondary = values(True), values(False)
    measurements = (
        (f'<dl class="metrics metrics-primary">{primary}</dl>' if primary else "")
        + (
            f'<details class="more-measurements"{"" if primary else " open"}>'
            f'<summary>Meer metingen</summary><dl class="metrics">{secondary}</dl></details>'
            if secondary
            else ""
        )
        if available
        else '<p class="muted">Geen metingen beschikbaar.</p>'
    )
    recordings = charts = ""
    if report:
        charts = timeline(
            report,
            start,
            zone,
            sport=sport,
            analysis=None if activity["kind"] in INDOOR_TYPES else analysis,
        )
        recordings = charts + lap_panel(report, sport=sport) + recording_table(report, sport=sport)
        if "no_fit_records" in report["warnings"]:
            recordings = (
                '<p class="message">Het FIT-bestand bevat geen bruikbare rondes of meetpunten.</p>'
                + recordings
            )
    technical = f'<p class="muted">Garmin-activiteit {activity_id}</p>'
    top_status, bottom_status = (
        (
            "",
            f'<details class="panel"><summary>Importstatus</summary>{import_status}{technical}</details>',
        )
        if report
        else (import_status, technical)
    )
    return layout(
        title,
        f"""<a class="back" href="/activities">Alle activiteiten</a><div class="heading"><div><h1>{text(title)}</h1>
<p class="muted">{text(clock_time(start, zone))}</p>{shortcut}</div>
<div class="form-actions"><a class="button secondary" href="/activities/{activity_id}">Vernieuwen</a>
<a class="button secondary" href="/health?date={parse_time(start).astimezone(zone).date().isoformat()}">Gezondheid op deze dag</a>{timeline_link(charts)}</div></div>{top_status}
<section class="panel"><h2>Metingen</h2>{measurements}</section>{training}{recordings}{bottom_status}""",
    )


def timeline_link(charts: str) -> str:
    return (
        '<a class="button secondary" href="#activity-timeline">Naar grafieken</a>' if charts else ""
    )


def timeline(
    payload: dict[str, Any],
    start: str,
    zone: ZoneInfo,
    *,
    sport: str = "running",
    analysis: dict[str, Any] | None = None,
) -> str:
    series = payload["time_series"]
    analysis = analysis or {}
    elevation = (
        analysis.get("elevation", {}) if analysis.get("elevation_bin_s") == series["bin_s"] else {}
    )
    pace_unit = "/500 m" if sport == "rowing" else "/km"
    cadence = (
        ("Slagfrequentie", "spm", 0)
        if sport == "rowing"
        else ("Cadans", "rpm" if sport == "cycling" else "spm", 0)
    )
    cadence_key = cadence_metric(sport) if sport in {"running", "cycling", "rowing"} else None
    dynamics = (
        (
            ("step_length_m", "Paslengte", "m", 2),
            ("ground_contact_ms", "Grondcontacttijd", "ms", 0),
            ("vertical_oscillation_mm", "Verticale oscillatie", "mm", 1),
            ("vertical_ratio_pct", "Verticale ratio", "%", 1),
        )
        if sport == "running"
        else ()
    )
    points = []
    for row in series["bins"]:
        values = row["values"]
        speed = values.get("speed_mps")
        rate = None
        if speed is not None:
            if sport == "cycling":
                rate = speed * 3.6
            elif sport in {"running", "rowing", "walking", "hiking"} and speed >= 0.1:
                rate = (500 if sport == "rowing" else 1000) / speed
        points.append(
            [
                row["offset_s"],
                rate,
                values.get("heart_rate_bpm"),
                values.get("power_w"),
                values.get("elevation_m", elevation.get(str(int(row["offset_s"])))),
                values.get(cadence_key) if cadence_key else None,
                *(values.get(key) for key, *_ in dynamics),
            ]
        )
    tracks = (
        (
            "Snelheid" if sport == "cycling" else "Tempo",
            "km/u" if sport == "cycling" else pace_unit,
            1 if sport == "cycling" else 0,
        ),
        ("Hartslag", "bpm", 0),
        ("Vermogen", "W", 0),
        ("Hoogte", "m", 0),
        cadence,
    )
    plots: list[str] = []
    dynamics_plots: list[str] = []
    for index, (label, unit, decimals) in enumerate(
        (*tracks, *(entry[1:] for entry in dynamics)), 1
    ):
        if index == 3 and sport in {"walking", "hiking"}:
            continue
        minimum = 1 if sport == "running" and index < 5 else 2
        if sum(point[index] is not None for point in points) < minimum:
            continue
        group = plots if index <= len(tracks) else dynamics_plots
        group.append(
            f'<div class="chart"><h3>{label} <span class="muted">{unit}</span></h3><div class="chart-frame">'
            f'<canvas data-track="{index}" data-label="{label}" data-unit="{unit}" data-decimals="{decimals}" tabindex="0" aria-label="{label} in de tijd, gebruik de pijltjestoetsen"></canvas>'
            '<output class="chart-tooltip" aria-hidden="true" hidden></output></div></div>'
        )
    if not (plots or dynamics_plots):
        return ""
    chart_count = len(dynamics_plots)
    chart_noun = "grafiek" if chart_count == 1 else "grafieken"
    dynamics_group = (
        f'<details class="timeline-dynamics"><summary>Loopdynamiek ({chart_count} {chart_noun})</summary>{"".join(dynamics_plots)}</details>'
        if dynamics_plots
        else ""
    )
    intervals = []
    workouts = analysis.get("workouts", [])
    if len(workouts) == 1:
        steps = {step["index"]: step["intensity"] for step in workouts[0]["steps"]}
        for lap in analysis.get("matched_laps", []):
            effort = steps.get(lap["step"])
            if (
                effort in {"INTERVAL", "ACTIVE", "RECOVERY", "REST"}
                and lap.get("offset_s") is not None
                and lap.get("elapsed_s")
            ):
                intervals.append(
                    (
                        lap["offset_s"],
                        lap["offset_s"] + lap["elapsed_s"],
                        effort in {"INTERVAL", "ACTIVE"},
                    )
                )
    data = text(
        compact(
            {
                "interval": series["bin_s"],
                "start": start,
                "timezone": zone.key,
                "points": points,
                "laps": [lap["offset_s"] for lap in payload["laps"]],
                "intervals": intervals,
            }
        )
    )
    lap_note = " Stippellijnen markeren het begin van een ronde." if payload["laps"] else ""
    if intervals:
        lap_note += " Gearceerde vakken markeren gekoppelde werk- en herstelstappen."
    title = "Tijdlijn hardlooptraining" if sport == "running" else "Tijdlijn activiteit"
    return f'''<section class="panel timeline" id="activity-timeline" data-timeline="{data}" hidden>
<h2>{title}</h2><p class="muted">Meetintervallen van {series["bin_s"]} seconden.{lap_note}</p>
<output class="timeline-value" aria-live="polite">Wijs een meetpunt aan, tik erop of gebruik de pijltjestoetsen.</output>
{"".join(plots)}{dynamics_group}</section>'''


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
        status = "Details in wachtrij"
    elif run["payload"] is None:
        status = "Alleen samenvatting"
    else:
        status = "Gedeeltelijke gegevens" if run["retryable"] else "Volledig rapport"
    notes = []
    if requested:
        status = "Nieuwe poging aangevraagd"
    elif pending and (not running or run["exported"]):
        notes.append(
            "Oudere details staan in de wachtrij. De samenvatting blijft beschikbaar tijdens de import."
        )
    if run["import_error"]:
        stage = {"fit": "FIT", "details": "Garmin-details"}.get(run["import_stage"], "Import")
        notes.append(f"Fout bij {stage}: {run['import_error']}.")
    if requested or pending:
        if retry := retry_time(max(run["details_retry_at"] or 0, garmin_retry_at), zone):
            notes.append(f"Volgende poging na {retry}.")
        if listing_error and listing_error != run["import_error"]:
            notes.append(f"Laatste fout bij het ophalen van Garmin-activiteiten {listing_error}.")
    action = ""
    if run["retryable"] and not requested and (running or not pending):
        path = "runs" if running else "activities"
        label = "Loopimport opnieuw proberen" if running else "Activiteitsdetails ophalen"
        action = f'''<form method="post" action="/{path}/{run["id"]}/retry">
<input type="hidden" name="csrf" value="{text(csrf)}"><button type="submit">{label}</button></form>'''
    return f"""<section class="panel import-state"><div class="heading"><div><h2>Importstatus</h2>
<p>{text(status)}</p></div>{action}</div><p class="muted">{text(" ".join(notes))}</p></section>"""


def lap_panel(payload: dict[str, Any], *, sport: str = "running") -> str:
    rate, cadence, unit = recording_columns(sport)
    headers = ("Ronde", "Start", "Afstand", "Tijd", rate, "Hartslag", "Vermogen", cadence)
    laps = []
    for lap in payload["laps"]:
        metrics = lap["metrics"]
        speed = metrics.get("speed_mps")
        if speed is None and metrics.get("timer_s") and metrics.get("distance_m"):
            speed = metrics["distance_m"] / metrics["timer_s"]
        laps.append(
            (
                text(lap["index"]),
                duration(lap["offset_s"]),
                distance(metrics.get("distance_m")),
                duration(metrics.get("timer_s")),
                activity_rate(speed, sport),
                measure(metrics.get("heart_rate_bpm"), "bpm"),
                measure(metrics.get("power_w"), "W"),
                measure(metrics.get(cadence_metric(sport)), unit),
            )
        )
    view = (
        table(*relevant_columns(headers, laps))
        if laps
        else '<p class="muted">Geen rondegegevens.</p>'
    )
    return f'<details class="panel"><summary>Rondes ({len(laps)})</summary>{view}</details>'


def cadence_metric(sport: str) -> str:
    return {"cycling": "cycling_cadence_rpm", "rowing": "stroke_rate_spm"}.get(sport, "cadence_spm")


def recording_columns(sport: str) -> tuple[str, str, str]:
    rate = "Tempo" if sport in {"running", "rowing", "walking", "hiking"} else "Snelheid"
    cadence = "Slagfrequentie" if sport == "rowing" else "Cadans"
    return rate, cadence, "rpm" if sport == "cycling" else "spm"


def recording_table(payload: dict[str, Any], *, sport: str = "running") -> str:
    series = payload["time_series"]["bins"]
    rate, cadence, unit = recording_columns(sport)
    fields = ("Verstreken tijd", rate, "Hartslag", "Vermogen", cadence)
    bins = []
    for row in series[:300]:
        values = row["values"]
        bins.append(
            (
                duration(row["offset_s"]),
                activity_rate(values.get("speed_mps"), sport),
                measure(values.get("heart_rate_bpm"), "bpm"),
                measure(values.get("power_w"), "W"),
                measure(values.get(cadence_metric(sport)), unit),
            )
        )
    view = (
        table(*relevant_columns(fields, bins)) if bins else '<p class="muted">Geen meetpunten.</p>'
    )
    if len(series) > len(bins):
        note = (
            " Download het JSON-bestand voor de volledige meetreeks." if sport == "running" else ""
        )
        view += f'<p class="muted">{len(bins)} van {len(series)} meetintervallen getoond.{note}</p>'
    return f'<details class="panel"><summary>Meetreeks ({len(series)} intervallen)</summary>{view}</details>'


RUN_PRIMARY = frozenset(
    {"distance_m", "timer_s", "heart_rate_bpm", "cadence_spm", "power_w", "elevation_gain_m"}
)


def run_detail(
    payload: dict[str, Any],
    zone: ZoneInfo,
    import_status: str,
    comparisons: str = "",
    training: str = "",
    load: str = "",
    classification: Classification | None = None,
    analysis: dict[str, Any] | None = None,
    shortcut: str = "",
) -> str:
    run_id = payload["activity_id"]
    classification = classification or Classification()
    title = RUN_NAMES.get(payload["activity_type"], "Hardlopen")
    metrics = payload["metrics"]
    speed = payload["average_pace_s_per_km"]["value"]
    specifications = (
        ("Afstand", "distance_m", distance),
        ("Timertijd", "timer_s", duration),
        ("Tijd in beweging", "moving_s", duration),
        ("Verstreken tijd", "elapsed_s", duration),
        ("Gemiddelde hartslag", "heart_rate_bpm", lambda n: measure(n, "bpm")),
        ("Gemiddeld vermogen", "power_w", lambda n: measure(n, "W")),
        ("Cadans", "cadence_spm", lambda n: measure(n, "spm")),
        ("Hoogtemeters stijgen", "elevation_gain_m", lambda n: measure(n, "m")),
        ("Hoogtemeters dalen", "elevation_loss_m", lambda n: measure(n, "m")),
        ("Paslengte", "step_length_m", lambda n: measure(n, "m", 2)),
        ("Grondcontacttijd", "ground_contact_ms", lambda n: measure(n, "ms")),
        ("Verticale oscillatie", "vertical_oscillation_mm", lambda n: measure(n, "mm", 1)),
        ("Verticale ratio", "vertical_ratio_pct", lambda n: measure(n, "%", 1)),
        ("Aeroob trainingseffect", "aerobic_training_effect", lambda n: measure(n, "", 1)),
        ("Anaeroob trainingseffect", "anaerobic_training_effect", lambda n: measure(n, "", 1)),
    )
    summary = f"<div><dt>Gemiddeld tempo</dt><dd>{per_km(speed)}</dd></div>"
    summary += "".join(
        f"<div><dt>{text(label)}</dt><dd>{formatter(metrics[key]['value'])}</dd></div>"
        for label, key, formatter in specifications
        if key in metrics and key in RUN_PRIMARY
    )
    if load:
        summary += f"<div><dt>Trainingsbelasting</dt><dd>{load}</dd></div>"
    dynamics = "".join(
        f"<div><dt>{text(label)}</dt><dd>{formatter(metrics[key]['value'])}</dd></div>"
        for label, key, formatter in specifications
        if key in metrics and key not in RUN_PRIMARY
    )
    dynamics_panel = (
        f'<section class="panel"><h2>Loopdynamiek en trainingseffect</h2><dl class="metrics">{dynamics}</dl></section>'
        if dynamics
        else ""
    )
    confidence = {
        "recorded": "Uit Garmin",
        "inferred": "Afgeleid uit de opname",
        "unknown": "Te weinig aanwijzingen voor een type",
    }[classification.confidence]
    notes = []
    if "bootstrap_summary" in payload["warnings"]:
        notes.append(
            "Deze oudere hardlooptraining is opgeslagen als samenvatting. Start de import opnieuw om beschikbare rondes en meetpunten op te halen."
        )
    elif payload["partial"]:
        notes.append("Voor deze hardlooptraining zijn deels gegevens beschikbaar.")
    notes.extend(
        text(RUN_WARNINGS.get(warning, f"Waarschuwing: {warning}"))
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
            for label, key in (("Eerste helft", "first_half"), ("Tweede helft", "second_half"))
        ]
        trend_view = f'<section class="panel"><h2>Tempo en hartslag</h2>{table(("Segment", "Tempo", "Hartslag"), halves)}'
        trend_view += f'<p class="muted">Ontkoppeling snelheid en hartslag {measure(trend["speed_hr_decoupling_pct"], "%", 1)} · Ontkoppeling vermogen en hartslag {measure(trend["power_hr_decoupling_pct"], "%", 1)}</p></section>'
    comparison = payload["history"]["comparison"]
    comparison_view = ""
    if comparison and comparison["sample_count"]:
        comparison_view = f'<p class="muted">{text(comparison["sample_count"])} vergelijkbare hardlooptrainingen · Mediaan tempo {per_km(comparison["median_pace_s_per_km"])} · Mediaan hartslag {measure(comparison["median_hr_bpm"], "bpm")}</p>'
    charts = timeline(payload, payload["start_time"], zone, analysis=analysis)
    return layout(
        title,
        f"""<a class="back" href="/activities">Alle activiteiten</a><div class="heading"><div><h1>{text(title)}</h1>
<p class="insight">{CLASSIFICATIONS[classification.kind]} <span class="muted">· {confidence}</span></p>
<p class="muted">{text(clock_time(payload["start_time"], zone))}</p>{shortcut}</div>
<div class="form-actions"><a class="button secondary" href="/runs/{run_id}">Vernieuwen</a>
<a class="button secondary" href="/health?date={parse_time(payload["start_time"]).astimezone(zone).date().isoformat()}">Gezondheid op deze dag</a>
<a class="button secondary" href="/runs/{run_id}.json">JSON downloaden</a>{timeline_link(charts)}</div></div>
<section class="panel"><h2>Metingen</h2><dl class="metrics">{summary}</dl></section>
{training}{charts}{trend_view}{lap_panel(payload)}{dynamics_panel}{comparisons}{recording_table(payload)}
<details class="panel"><summary>Importstatus en eerder trainingsvolume</summary>{warnings}{import_status}{table(("Dagen", "Hardlooptrainingen", "Afstand", "Tijd"), history)}{comparison_view}<p class="muted">Garmin-activiteit {text(run_id)}</p></details>""",
    )


class Dashboard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], config: Config, status: Callable[[], dict[str, Any]]
    ):
        self.config = config
        self.status = status
        self.calendar = CalendarFeed(config, utcnow)
        self.workouts = WorkoutManager(config, lambda: utcnow())
        self.csrf = secrets.token_hex(32)
        self.css = files(__package__).joinpath("dashboard.css").read_bytes()
        self.script = files(__package__).joinpath("dashboard.js").read_bytes()
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: Dashboard

    def handle_one_request(self) -> None:
        token = language.set("nl")
        path_token = request_path.set("/")
        self.saved_language: str | None = None
        try:
            super().handle_one_request()
        finally:
            request_path.reset(path_token)
            language.reset(token)

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        selected, self.saved_language = select_language(
            self.path, self.headers.get("Cookie", ""), get=self.command == "GET"
        )
        language.set(selected)
        request_path.set(self.path)
        return True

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
        html = content_type.startswith("text/html")
        if isinstance(body, str):
            if html:
                body = translate_page(body)
            body = body.encode("utf-8")
        self.send_response_only(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if html:
            self.send_header("Content-Language", language.get())
            if self.saved_language:
                self.send_header(
                    "Set-Cookie",
                    f"{COOKIE_NAME}={self.saved_language}; Path=/; Max-Age=31536000; SameSite=Lax; HttpOnly",
                )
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

    def valid_request(self) -> bool:
        if not HOST.fullmatch(self.headers.get("Host", "")):
            self.reply("Ongeldige dashboardhost.", status=HTTPStatus.BAD_REQUEST)
            return False
        # A local reverse proxy can forward a public hostname and client IP.
        if not private_peer(self.client_address[0]):
            self.reply(HTTPStatus.FORBIDDEN.phrase, status=HTTPStatus.FORBIDDEN)
            return False
        return True

    def do_GET(self) -> None:
        if not self.valid_request():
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
                today = self.summary_today()
                day_value = query.get("date", [today.isoformat()])[0]
                metric = query.get("metric", [""])[0]
                view = query.get("view", [""])[0]
                period: str | int
                try:
                    if metric and metric != BODY_COMPOSITION_VIEW and metric not in HEALTH_LABELS:
                        raise ValueError("invalid_health_metric")
                    if view not in {"", "recovery", "sleep"} or (metric and view):
                        raise ValueError("invalid_health_view")
                    if "days" in query and "period" not in query:
                        day, period = health_window(
                            day_value, query["days"][0], today, allow_any_window=True
                        )
                    else:
                        day = date.fromisoformat(day_value)
                        default = "day" if "date" in query or metric else "week"
                        period = query.get("period", [default])[0]
                        if (
                            day.isoformat() != day_value
                            or day > today
                            or period not in {*PERIOD_CHOICES, *ROLLING_DAYS, "archive"}
                        ):
                            raise ValueError("invalid_health_period")
                except ValueError:
                    self.reply("Kies een geldige datum en periode.", status=HTTPStatus.BAD_REQUEST)
                    return
                self.reply(
                    health_archive(config, day, today, metric)
                    if period == "archive"
                    else health_overview(config, day, period, self.server.csrf, metric, view)
                )
            elif match := WEEK_PATH.fullmatch(route.path):
                self.show_week(match[1], parse_qs(route.query).get("sport", [""])[0])
            elif route.path == "/summary":
                query = parse_qs(route.query, keep_blank_values=True)
                today = self.summary_today()
                self.show_summary(
                    query.get("period", ["week"])[0],
                    query.get("date", [today.isoformat()])[0],
                    query.get("from", [""])[0],
                    query.get("sport", [""])[0],
                )
            elif route.path == "/performance":
                query = parse_qs(route.query)
                today = self.summary_today()
                day_value = query.get("date", [today.isoformat()])[0]
                sport = query.get("sport", ["running"])[0]
                surface = query.get("surface", [""])[0]
                try:
                    performance_day = date.fromisoformat(day_value)
                    if sport not in ENVIRONMENTS:
                        raise ValueError("invalid_performance_sport")
                    if surface not in ENVIRONMENTS[sport]:
                        if surface and "sport" not in query:
                            raise ValueError("invalid_performance_view")
                        # Switching sport keeps a previous environment; use the sport's default.
                        surface = ENVIRONMENTS[sport][0]
                    if performance_day.isoformat() != day_value or performance_day > today:
                        raise ValueError("invalid_performance_view")
                    performance_period: str | int = query.get("period", ["rolling90"])[0]
                    if "days" in query and "period" not in query:
                        span = query["days"][0]
                        if span not in {"90", "180", "365", "1096"}:
                            raise ValueError("invalid_performance_period")
                        performance_period = int(span)
                    if (
                        isinstance(performance_period, str)
                        and performance_period not in PERIOD_CHOICES
                    ):
                        raise ValueError("invalid_performance_period")
                except ValueError:
                    self.reply(
                        "Kies een geldige periode en omgeving.", status=HTTPStatus.BAD_REQUEST
                    )
                    return
                self.reply(
                    performance_view(
                        self.server.config, performance_period, performance_day, surface, sport
                    )
                )
            elif route.path == "/compare":
                query = parse_qs(route.query, keep_blank_values=True)
                try:
                    view = period_comparison(
                        self.server.config,
                        query.get("period", ["week"])[0],
                        query.get("date", [self.summary_today().isoformat()])[0],
                    )
                except ValueError:
                    self.reply("Kies een geldige datum en periode.", status=HTTPStatus.BAD_REQUEST)
                    return
                self.reply(view)
            elif route.path in {
                "/planner",
                "/planner/request",
                "/planner/workout",
                "/planner/builder",
                "/planner/preferences",
                "/planner/events",
                "/planner/library",
                "/planner/local-workout",
                "/planner/reconcile",
                "/planner/execution",
            }:
                try:
                    self.reply(
                        workout_web.handle_get(
                            self.server.workouts, route.path, route.query, self.server.csrf
                        )
                    )
                except (AppError, ValueError) as exc:
                    self.planner_error(exc)
            elif route.path == "/status":
                query = parse_qs(route.query)
                feedback = ""
                if query.get("details") == ["queued"]:
                    feedback = "Details in wachtrij. Vernieuw de pagina om de voortgang te zien."
                elif query.get("history") == ["queued"]:
                    feedback = "Import van geschiedenis aangevraagd. Vernieuw de pagina om de voortgang te zien."
                self.reply(
                    system_status(
                        self.server.config,
                        self.server.status(),
                        self.server.csrf,
                        feedback,
                        workout_web.status_panel(self.server.workouts.status()),
                    )
                )
            elif route.path in {"/", "/activities"}:
                query = parse_qs(route.query)
                if route.path == "/" and not {"page", "size", "quality"}.intersection(query):
                    selected = query.get("period", ["week"])[0]
                    today = self.summary_today()
                    day_value = query.get("date", [today.isoformat()])[0]
                    period = DASHBOARD_PERIOD_ALIASES.get(selected, selected)
                    try:
                        anchor = date.fromisoformat(day_value)
                        if (
                            anchor.isoformat() != day_value
                            or anchor > today
                            or period not in {*PERIOD_CHOICES, "rolling28"}
                        ):
                            raise ValueError("invalid_dashboard_period")
                        if selected in DASHBOARD_PERIOD_ALIASES:
                            first, _ = period_bounds(period, anchor)
                            anchor = previous_date(first, 1)
                    except ValueError:
                        self.reply(
                            "Kies een geldige datum en periode.", status=HTTPStatus.BAD_REQUEST
                        )
                        return
                    config = self.server.config
                    upcoming = (
                        planned_workouts(self.server.calendar.upcoming())
                        if config.calendar_url
                        else ""
                    )
                    workouts = self.server.workouts
                    try:
                        today_view = workout_web.today_panel(workouts)
                    except (AppError, OSError, sqlite3.Error, ValueError) as exc:
                        LOG.warning(
                            "dashboard today panel unavailable (%s)", operational_error_code(exc)
                        )
                        today_view = (
                            '<section class="panel today-training"><h2>Vandaag</h2>'
                            '<p class="muted">De training van vandaag kan nu niet worden geladen. '
                            '<a href="/planner">Open de agenda</a>.</p></section>'
                        )
                    try:
                        progress = workout_web.dashboard_progress(workouts, period, anchor)
                    except (AppError, OSError, sqlite3.Error, ValueError) as exc:
                        LOG.warning(
                            "dashboard progress unavailable (%s)", operational_error_code(exc)
                        )
                        progress = ""
                    self.reply(
                        athlete_dashboard(
                            config,
                            period,
                            anchor,
                            upcoming,
                            query.get("sync") == ["queued"],
                            today_view + workout_web.next_event_panel(workouts),
                            progress,
                        )
                    )
                    return
                page = query.get("page", ["1"])[0]
                size = query.get("size", [str(PAGE_SIZES[0])])[0]
                quality = query.get("quality", ["all"])[0]
                sport = query.get("sport", [""])[0]
                sports = history_sports(self.server.config)
                if (
                    not re.fullmatch(r"[1-9][0-9]{0,4}", page)
                    or int(page) > 10000
                    or size not in {str(value) for value in PAGE_SIZES}
                    or quality not in DATA_FILTERS
                    or (sport and sport not in sports)
                ):
                    self.not_found()
                    return
                feedback = (
                    "Garmin-synchronisatie aangevraagd. Vernieuw de pagina om de voortgang te zien."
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
                        sport=sport,
                        sports=sports,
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
            planned_match = ""
            if run is not None and not download and self.server.config.workouts.enabled:
                coach = self.server.workouts
                day = datetime.fromtimestamp(run["started"], coach.zone).date()
                planned_match = workout_web.comparisons(
                    compare_period(store, coach.zone, day, day, utcnow()),
                    activity_id=activity_id,
                )
            listing_error = store.meta("listing_error")
            garmin_retry_at = store.garmin_retry_at()
            analyses = (
                store.training_analysis(activity_id) if run is not None and not download else None
            )
            chatgpt_analysis = (
                store.activity_analysis(activity_id) if run is not None and not download else None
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
                activity_scores(
                    [
                        row
                        for row in store.training_activities(
                            run["started"] - ACTIVITY_LOAD_DAYS * 86400, run["started"]
                        )
                        if row["is_run"]
                    ]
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
            load_summary = (
                activity_load_reading(load, run["started"], scores, detail=True)
                if load is not None
                else ""
            )
            now = utcnow().astimezone(zone).date()
            monday = now - timedelta(days=now.weekday())
            if load_summary and datetime.fromtimestamp(run["started"], zone).date() >= monday:
                load_summary += (
                    f'<span class="summary-note"><a href="{text(summary_url("week", now))}#hersteladvies">'
                    "Bekijk je weekbelasting en hersteladvies</a></span>"
                )
            stored_analysis = chatgpt_analysis_panel(
                chatgpt_analysis, zone, self.server.csrf, running=True
            )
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
                classification = classify(
                    run["kind"],
                    {
                        key: item["value"]
                        for key, item in payload["metrics"].items()
                        if item["value"] is not None
                    },
                    analyses,
                )
                self.reply(
                    run_detail(
                        payload,
                        zone,
                        status,
                        similar_runs(payload, previous, zone, classification),
                        stored_analysis + planned_match + training,
                        load_summary,
                        classification,
                        analyses,
                        analysis_shortcut(chatgpt_analysis, zone),
                    )
                )
            else:
                title = RUN_NAMES.get(run["kind"], "Hardlopen")
                started = datetime.fromtimestamp(run["started"], UTC).isoformat()
                load_view = (
                    '<section class="panel"><h2>Trainingsbelasting</h2>'
                    f"<p>{load_summary}</p></section>"
                    if load_summary
                    else ""
                )
                self.reply(
                    layout(
                        title,
                        f"""<a class="back" href="/activities">Alle activiteiten</a><div class="heading">
<div><h1>{text(title)}</h1><p class="muted">{text(clock_time(started, zone))} · Garmin-activiteit {activity_id}</p>{analysis_shortcut(chatgpt_analysis, zone)}</div>
<a class="button secondary" href="/runs/{activity_id}">Vernieuwen</a></div>{status}{load_view}{stored_analysis}{training}""",
                    )
                )

    def show_week(self, value: str, sport: str = "") -> None:
        try:
            monday = date.fromisoformat(value)
        except ValueError:
            self.not_found()
            return
        if monday.weekday() != 0 or monday > self.summary_today():
            self.not_found()
            return
        self.show_summary("week", value, sport=sport)

    def summary_today(self) -> date:
        return utcnow().astimezone(ZoneInfo(self.server.config.timezone)).date()

    def show_summary(
        self, period: str, selected: str, from_value: str = "", sport: str = ""
    ) -> None:
        config = self.server.config
        zone = ZoneInfo(config.timezone)
        now = utcnow().astimezone(zone)
        today = now.date()
        try:
            start, end = summary_window(period, selected, today, from_value)
        except ValueError:
            self.reply("Kies een geldige datum en periode.", status=HTTPStatus.BAD_REQUEST)
            return
        sports = history_sports(config)
        if sport and sport not in sports:
            self.not_found()
            return
        rows = []
        cache: Cache = {}
        recovery_cache: Cache | None = {} if period == "week" and start <= today < end else None
        backoff = ""
        sync_result = None
        initialized = False
        weeks = ""
        planned_match = ""
        development_rows: list[sqlite3.Row] = []
        loads: list[sqlite3.Row] = []
        history_start: date | None = None
        current_window, previous_windows = load_windows(period, start, end, now)
        last_day = min(today, end - timedelta(days=1))
        profile = config.athlete
        if (config.data / "analyzer.sqlite3").is_file():
            with open_store(config.data) as store:
                profile = training_profile(config, store)
                first_activity = store.training_history_start()
                if first_activity is not None:
                    history_start = datetime.fromtimestamp(first_activity, zone).date()
                    current_window, previous_windows = load_windows(
                        period, start, end, now, history_start
                    )
                rows = store.activities_between(
                    current_window.start.timestamp(),
                    current_window.end.timestamp(),
                )
                if config.workouts.enabled and period in {"week", "month"}:
                    coach = self.server.workouts
                    planned_match = workout_web.comparisons(
                        compare_period(store, coach.zone, start, end - timedelta(days=1), now)
                    )
                if recovery_cache is None:
                    cache = read_health_cache(store, config.timezone, start, last_day)
                else:
                    recovery_cache = read_health_cache(
                        store, config.timezone, previous_date(today, RECOVERY_BASELINE_DAYS), today
                    )
                    cache = {key: entry for key, entry in recovery_cache.items() if key[0] >= start}
                backoff = retry_time(store.garmin_retry_at(), zone)
                sync_result = json.loads(store.meta("health_sync_result") or "null")
                initialized = store.meta("initialized") is not None
                first = current_window.start.timestamp() - ACTIVITY_LOAD_DAYS * 86400
                if previous_windows:
                    first = min(first, previous_windows[-1].start.timestamp())
                loads = store.training_activities(first, current_window.end.timestamp())
                if initialized and period == "week":
                    weeks = weekly_overview(store, zone)
                development_end = current_window.end - timedelta(microseconds=1)
                monday = development_end.date() - timedelta(days=development_end.weekday())
                development_rows = store.activities_between(
                    datetime.combine(previous_date(monday, 77), time.min, zone).timestamp(),
                    current_window.end.timestamp(),
                )
        # Personal load references keep all sports; the selected sport limits the shown totals.
        load_history = activity_scores(loads)
        run_load_history = activity_scores([row for row in loads if row["is_run"]])
        if sport:
            rows = [row for row in rows if in_sport(row, sport)]
            development_rows = [row for row in development_rows if in_sport(row, sport)]
            loads = [row for row in loads if in_sport(row, sport)]
            recovery_cache = None
        development_end = current_window.end - timedelta(microseconds=1)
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
        planned += planned_match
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
                load_history,
                run_load_history,
                training_load_panel(
                    period,
                    current_window,
                    previous_windows,
                    loads,
                    history_start,
                    start <= today < end,
                    recovery_cache,
                    sport,
                ),
                profile,
                weekly_charts(development_rows, development_end)
                if sport in {"", "running"}
                else sport_charts(development_rows, development_end),
                workload_charts(
                    loads,
                    development_end,
                    f"Alleen {sport_label(sport).lower()}." if sport else "Alle sporten samen.",
                ),
                volume_comparison(loads, current_window, previous_windows),
                week_volume_view(
                    start,
                    zone,
                    development_rows,
                    profile,
                    running_totals(rows)[0],
                    partial=start <= today < end,
                )
                if period == "week" and sport in {"", "running"}
                else "",
                sport=sport,
                sports=sports,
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
            chatgpt_analysis = (
                store.activity_analysis(activity_id) if activity is not None else None
            )
            scores = (
                activity_scores(
                    store.training_activities(
                        activity["started"] - ACTIVITY_LOAD_DAYS * 86400, activity["started"]
                    )
                )
                if activity is not None
                else []
            )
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
        training = chatgpt_analysis_panel(chatgpt_analysis, zone, self.server.csrf, running=False)
        training += training_panel(
            activity_id,
            analyses,
            training_request_path(config.data, activity_id).is_file()
            or zone_request_path(config.data, activity_id).is_file(),
            self.server.csrf,
            zone,
            running=False,
            retry_at=garmin_retry_at,
        )
        self.reply(
            activity_detail(
                activity,
                zone,
                status,
                training,
                scores,
                analysis_shortcut(chatgpt_analysis, zone),
                analyses,
            )
        )

    def do_POST(self) -> None:
        if not self.valid_request():
            return
        retry = RETRY_PATH.fullmatch(self.path)
        analysis = ANALYSIS_PATH.fullmatch(self.path)
        remove_analysis = REMOVE_CHATGPT_ANALYSIS_PATH.fullmatch(self.path)
        planner = self.path in {
            "/planner/preview",
            "/planner/change",
            "/planner/approve",
            "/planner/publish",
            "/planner/retry",
            "/planner/replacement-retry",
            "/planner/continue",
            "/planner/preferences",
            "/planner/weekday",
            "/planner/availability",
            "/planner/events-refresh",
            "/planner/calendar-reconcile",
            "/planner/calendar-accept",
            "/planner/association",
            "/planner/remove-occurrence",
            "/planner/delete-workouts",
        }
        if (
            self.path
            not in {
                "/sync",
                "/enrich",
                "/history",
                "/archive",
                "/health/update",
                "/health/sync",
                "/summary/zones",
                "/summary/health",
            }
            and retry is None
            and analysis is None
            and remove_analysis is None
            and not planner
        ):
            self.not_found()
            return
        # A reverse proxy can terminate HTTPS before reaching the local HTTP dashboard.
        if not same_dashboard_origin(self.headers["Host"], self.headers.get_all("Origin", [])):
            self.reply("Het verzoek komt niet van dit dashboard.", status=HTTPStatus.FORBIDDEN)
            return
        if (
            self.headers.get_content_type() != "application/x-www-form-urlencoded"
            or self.headers.get("Transfer-Encoding")
        ):
            self.reply(
                "Verstuur het formulier vanaf het dashboard.",
                status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= (80 * 1024 if planner else FORM_BYTES):
                self.reply(
                    "Het formulier is te groot of leeg.",
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return
            form = parse_qs(
                self.rfile.read(length).decode("ascii"),
                strict_parsing=True,
                max_num_fields=48
                if self.path in {"/planner/preferences", "/planner/weekday"}
                else workout_web.WORKOUT_LIBRARY_LIMIT + 1
                if self.path == "/planner/delete-workouts"
                else 12
                if planner
                else 4
                if self.path in {"/health/sync", "/summary/zones"}
                else 3
                if self.path.startswith("/summary/")
                else 2,
                errors="strict",
                keep_blank_values=True,
            )
            if not hmac.compare_digest(
                form.get("csrf", [""])[0].encode("utf-8"), self.server.csrf.encode("ascii")
            ):
                self.reply(
                    "Vernieuw de pagina voordat je het formulier verstuurt.",
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            if planner:
                try:
                    destination = workout_web.handle_post(self.server.workouts, self.path, form)
                except (AppError, ValueError) as exc:
                    self.planner_error(exc)
                else:
                    self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": destination})
                return
            if self.path == "/enrich":
                self.enrich()
                return
            if self.path == "/history":
                self.request_history(form.get("days", [""])[0])
                return
            if self.path == "/archive":
                self.request_archive()
                return
            if self.path == "/health/update":
                self.request_health(self.summary_today().isoformat(), str(RECENT_HEALTH_DAYS), "")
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
                    from_value=form.get("from", [""])[0],
                )
                return
            if analysis:
                self.request_analysis(int(analysis[2]), running=analysis[1] == "runs")
                return
            if remove_analysis:
                self.remove_chatgpt_analysis(
                    int(remove_analysis[2]), running=remove_analysis[1] == "runs"
                )
                return
            if retry:
                self.request_retry(int(retry[2]), running=retry[1] == "runs")
            else:
                self.request_sync()
        except (KeyError, UnicodeError, ValueError):
            self.reply("Ongeldig formulier.", status=HTTPStatus.BAD_REQUEST)
        except (AppError, OSError, sqlite3.Error) as exc:
            self.unavailable(exc)

    def planner_error(self, error: Exception) -> None:
        code = error.code if isinstance(error, AppError) else "invalid_workout_definition"
        message = text(code)
        if self.path == "/planner/remove-occurrence":
            message = (
                "Deze geplande workout kan niet worden verwijderd."
                if code in {"workout_occurrence_not_managed", "workout_occurrence_not_removable"}
                else f"Verwijderen uit de agenda kon niet worden bevestigd ({text(code)})."
            )
        self.reply(
            workout_web.page(
                f'<h1>Agenda</h1><p class="message" role="alert">{message}</p><a href="/planner">Terug naar de agenda</a>'
            ),
            status=HTTPStatus.BAD_REQUEST,
        )

    def remove_chatgpt_analysis(self, activity_id: int, *, running: bool) -> None:
        data = self.server.config.data
        if activity_id >= 2**63 or not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(data, write=True) as store, store.db:
            activity = (
                store.run_state(activity_id) if running else store.activity_summary(activity_id)
            )
            if activity is None:
                self.not_found()
                return
            store.remove_activity_analysis(activity_id)
        self.reply(
            "",
            status=HTTPStatus.SEE_OTHER,
            headers={"Location": f"/{'runs' if running else 'activities'}/{activity_id}"},
        )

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
            self.reply("Kies een beschikbare periode.", status=HTTPStatus.BAD_REQUEST)
            return
        data = self.server.config.data
        if not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(data) as store:
            if store.meta("initialized") is None:
                self.reply("Wacht tot de eerste import klaar is.", status=HTTPStatus.CONFLICT)
                return
        request = history_request_path(data, int(days))
        if not request.is_file():
            atomic_write(request, "")
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/status?history=queued"})

    def request_archive(self) -> None:
        data = self.server.config.data
        if not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(data) as store:
            if store.meta("initialized") is None:
                self.reply("Wacht tot de eerste import klaar is.", status=HTTPStatus.CONFLICT)
                return
            finished = json.loads(store.meta("archive_result") or "{}").get("state") == "complete"
        if not finished:
            try:
                (data / ARCHIVE_REQUEST).touch(exist_ok=False)
            except FileExistsError:
                pass
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/status#archive"})

    def request_sync(self) -> None:
        data = self.server.config.data
        if not (data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(data) as store:
            if store.meta("initialized") is None:
                self.reply("Wacht tot de eerste import klaar is.", status=HTTPStatus.CONFLICT)
                return
        if not any((data / name).is_file() for name in (SYNC_REQUEST, SYNC_CLAIM)):
            atomic_write(data / SYNC_REQUEST, "")
        self.reply("", status=HTTPStatus.SEE_OTHER, headers={"Location": "/?sync=queued"})

    def request_health(self, day: str, period: str, metric: str) -> None:
        config = self.server.config
        today = utcnow().astimezone(ZoneInfo(config.timezone)).date()
        end, view_days = health_window(
            day, str(RECENT_HEALTH_DAYS) if period == "1" else period, today
        )
        if metric and metric not in HEALTH_LABELS:
            raise ValueError("invalid_health_metric")
        days = 1 if period == "1" else view_days
        if not (config.data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(config.data) as store:
            if store.meta("initialized") is None:
                self.reply("Wacht tot de eerste import klaar is.", status=HTTPStatus.CONFLICT)
                return
        marker = health_request_path(config.data, end, days)
        if not marker.is_file():
            atomic_write(marker, "")
        self.reply(
            "",
            status=HTTPStatus.SEE_OTHER,
            headers={"Location": health_url(end, "day" if days == 1 else view_days, metric)},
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

    def request_period(
        self, period: str, selected: str, *, zones: bool, from_value: str = ""
    ) -> None:
        today = self.summary_today()
        start, end = summary_window(period, selected, today, from_value)
        config = self.server.config
        if not (config.data / "analyzer.sqlite3").is_file():
            self.not_found()
            return
        with open_store(config.data) as store:
            if store.meta("initialized") is None:
                self.reply("Wacht tot de eerste import klaar is.", status=HTTPStatus.CONFLICT)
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
                missing_friel = row["is_run"] and not has_friel_time(saved_friel(row))
                if (
                    (activity_zones(row) is None or missing_friel)
                    and not marker.exists()
                    and not training_request_path(config.data, row["id"]).exists()
                ):
                    atomic_write(marker, "")
        else:
            last_day = min(today, end - timedelta(days=1))
            if (last_day - start).days + 1 > max(HEALTH_WINDOWS):
                raise ValueError("invalid_health_window")
            marker = health_request_path(config.data, last_day, (last_day - start).days + 1)
            if not marker.is_file():
                atomic_write(marker, "missing")
        fragment = "#zone-time" if zones else "#period-health"
        self.reply(
            "",
            status=HTTPStatus.SEE_OTHER,
            headers={
                "Location": summary_url(
                    period, start if period in CALENDAR_PERIODS else date.fromisoformat(selected)
                )
                + (f"&from={start.isoformat()}" if period == "custom" else "")
                + fragment
            },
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
            layout(
                "Pagina niet gevonden",
                '<h1>Pagina niet gevonden</h1><a href="/">Terug naar het overzicht</a>',
            ),
            status=HTTPStatus.NOT_FOUND,
        )

    def unavailable(self, error: Exception) -> None:
        code = operational_error_code(error)
        LOG.warning("dashboard %s data unavailable (%s)", self.command, code)
        self.reply(
            layout(
                "Gegevens niet beschikbaar",
                f'<h1>Gegevens tijdelijk niet beschikbaar</h1><p>Fout <code>{text(code)}</code></p><a href="/">Terug naar het overzicht</a>',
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
