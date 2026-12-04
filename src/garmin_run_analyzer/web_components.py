from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from html import escape
from itertools import pairwise
from sqlite3 import Row
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from markdown_it import MarkdownIt

from .config import AthleteProfile
from .dashboard_language import language, language_url, translate
from .intelligence import Distribution, assess_distribution
from .util import calendar_period_start, compact, iso_timestamp

NUMBER_SEPARATORS = str.maketrans(",.", ".,")
ANALYSIS_MARKDOWN = MarkdownIt("js-default").disable(["link", "autolink", "image"])
PERIOD_CHOICES = {
    "day": "Dag",
    "week": "Week",
    "month": "Maand",
    "year": "Jaar",
    "rolling7": "Laatste 7 dagen",
    "rolling30": "Laatste 30 dagen",
    "rolling90": "Laatste 90 dagen",
}
ROLLING_DAYS = {"rolling7": 7, "rolling30": 30, "rolling90": 90, "rolling28": 28, "weeks12": 84}


ZONE_NAMES = ("Herstel", "Duur", "Tempo", "Drempel", "Hoge intensiteit")


DISTRIBUTION_STATUS = {
    "insufficient": (
        "Onvoldoende gegevens voor advies",
        "unrated",
        "Controleer de meetdekking en de gebruikte drempels.",
    ),
    "race": (
        "Wedstrijd in deze periode",
        "low",
        "Wedstrijdinspanning kan de verdeling van deze periode vertekenen.",
    ),
    "provisional": (
        "Voorlopige verdeling",
        "low",
        "Deze periode loopt nog. Bekijk de verdeling opnieuw zodra de periode is afgerond.",
    ),
    "estimated": (
        "Verdeling op basis van geschatte drempels",
        "low",
        "Interpreteer deze verdeling voorzichtig. Een gedateerde Garmin-waarde of ingestelde drempel geeft meer zekerheid.",
    ),
    "mostly_easy": (
        "Overwegend rustig",
        "low",
        "Het gemeten rustige aandeel ligt boven je richtbereik.",
    ),
    "balanced": (
        "In balans met je doel",
        "typical",
        "Het gemeten rustige aandeel ligt binnen je doelbereik.",
    ),
    "more_easy": (
        "Meer rustige training aanbevolen",
        "high",
        "Een groot deel van de intensievere tijd ligt in tempozone Z3. Houd geplande rustige lopen in Z1–Z2.",
    ),
    "higher": (
        "Intensiever dan gepland",
        "high",
        "Er is meer tijd in Z4–Z5 opgenomen. Bekijk of dat past bij je geplande kwaliteitstrainingen.",
    ),
}


def text(value: object) -> str:
    return escape(str(value))


def verbatim(value: object) -> str:
    escaped = text(value)
    return f'<span translate="no">{escaped}</span>' if language.get() == "en" else escaped


def duration(value: float | None) -> str:
    if value is None:
        return "—"
    hours, seconds = divmod(round(value), 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def format_number(value: float, decimals: int = 0) -> str:
    formatted = f"{value:,.{decimals}f}"
    return formatted.translate(NUMBER_SEPARATORS) if language.get() == "nl" else formatted


def measure(value: float | None, unit: str, decimals: int = 0) -> str:
    return "—" if value is None else f"{format_number(value, decimals)} {translate(unit)}".rstrip()


def distance(value: float | None) -> str:
    return measure(value / 1000 if value is not None else None, "km", 2)


def per_km(value: float | None) -> str:
    return "—" if value is None else f"{duration(value)} /km"


RUN_NAMES = {
    "running": "Hardlopen",
    "road_running": "Hardlopen op de weg",
    "trail_running": "Trailrun",
    "treadmill_running": "Hardlopen op de loopband",
    "track_running": "Hardlopen op de atletiekbaan",
    "indoor_track_running": "Hardlopen op een indoorbaan",
    "virtual_run": "Virtueel hardlopen",
    "ultra_run": "Ultrahardlopen",
}
ACTIVITY_NAMES = {
    "walking": "Wandelen",
    "indoor_walking": "Binnen wandelen",
    "hiking": "Trektocht",
    "cycling": "Fietsen",
    "road_biking": "Wielrennen",
    "gravel_cycling": "Gravelfietsen",
    "mountain_biking": "Mountainbiken",
    "indoor_cycling": "Binnen fietsen",
    "virtual_ride": "Virtueel fietsen",
    "e_bike_fitness": "Elektrisch fietsen",
    "e_bike_mountain": "Elektrisch mountainbiken",
    "cyclocross": "Veldrijden",
    "bmx": "BMX",
    "downhill_biking": "Downhill mountainbiken",
    "recumbent_cycling": "Ligfietsen",
    "track_cycling": "Baanwielrennen",
    "swimming": "Zwemmen",
    "lap_swimming": "Zwembadzwemmen",
    "open_water_swimming": "Openwaterzwemmen",
    "rowing": "Roeien",
    "indoor_rowing": "Binnen roeien",
    "outdoor_rowing": "Buiten roeien",
    "speed_walking": "Snelwandelen",
    "strength_training": "Krachttraining",
    "fitness_equipment": "Fitness",
    "indoor_cardio": "Cardiotraining",
    "yoga": "Yoga",
    "pilates": "Pilates",
    "elliptical": "Crosstrainer",
    "stair_climbing": "Traplopen",
    "hiit": "Intervaltraining",
    "training": "Training",
    "multisport": "Multisport",
    "triathlon": "Triatlon",
    "skiing": "Skiën",
    "resort_skiing": "Skiën op de piste",
    "snowboarding": "Snowboarden",
    "golf": "Golf",
    "tennis": "Tennis",
    "paddling": "Peddelen",
    "kayaking": "Kajakken",
    "stand_up_paddleboarding": "Suppen",
    "other": "Overige activiteit",
}


def activity_name(kind: str) -> str:
    return RUN_NAMES.get(kind) or ACTIVITY_NAMES.get(kind) or f"Overige activiteit ({kind})"


MONTHS = (
    "januari",
    "februari",
    "maart",
    "april",
    "mei",
    "juni",
    "juli",
    "augustus",
    "september",
    "oktober",
    "november",
    "december",
)
WEEKDAYS = ("maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag")
ENGLISH_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
ENGLISH_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def weekday_name(day: date) -> str:
    return (ENGLISH_WEEKDAYS if language.get() == "en" else WEEKDAYS)[day.weekday()]


def display_date(day: date, *, include_year: bool = True) -> str:
    month = ENGLISH_MONTHS if language.get() == "en" else MONTHS
    label = f"{day.day} {month[day.month - 1]}"
    return f"{label} {day.year}" if include_year else label


def display_range(start: date, end: date) -> str:
    first = display_date(start, include_year=start.year != end.year)
    return f"{first} – {display_date(end)}"


def period_bounds(period: str | int, day: date) -> tuple[date, date]:
    """Return local calendar bounds with an exclusive end date."""
    days = period if isinstance(period, int) else ROLLING_DAYS.get(period)
    if days is not None:
        start = date.fromordinal(max(1, day.toordinal() - days + 1))
        return start, day + timedelta(days=1)
    if period == "day":
        return day, day + timedelta(days=1)
    if period == "week":
        start = calendar_period_start(day, period)
        return start, start + timedelta(days=7)
    if period == "month":
        start = calendar_period_start(day, period)
        return start, (start + timedelta(days=32)).replace(day=1)
    if period == "year":
        return date(day.year, 1, 1), date(day.year + 1, 1, 1)
    raise ValueError("invalid_period")


def period_picker(
    path: str,
    period: str | int,
    selected: date,
    today: date,
    bounds: tuple[date, date] | None,
    *,
    filters: Mapping[str, str] | None = None,
    fields: Mapping[str, str] | None = None,
    actions: str = "",
    allow_future: bool = False,
) -> str:
    filters = {name: value for name, value in (filters or {}).items() if value}
    fields = fields or {}

    def url(key: str | int, day: date | None) -> str:
        params = {"date": day.isoformat()} if day else {}
        params["days" if isinstance(key, int) else "period"] = str(key)
        params.update(filters)
        return text(f"{path}?{urlencode(params)}")

    active = next((key for key, days in ROLLING_DAYS.items() if days == period), period)
    tabs = "".join(
        f'<a href="{url(key, selected)}"{' aria-current="page"' if key == active else ""}>{label}</a>'
        for key, label in PERIOD_CHOICES.items()
    )
    line = ""
    if bounds is not None:
        start, stop = bounds
        previous = start - timedelta(days=1) if start > date.min else None
        next_day = stop
        if isinstance(period, int) or period in ROLLING_DAYS:
            next_day = selected + (stop - start)
        if not allow_future and stop <= today:
            next_day = min(next_day, today)

        def link(label: str, day: date | None, *, available: bool = True) -> str:
            if not available:
                return f'<button type="button" class="secondary" disabled>{label}</button>'
            return f'<a class="button secondary" href="{url(period, day)}">{label}</a>'

        navigation = (
            link("Vorige", previous, available=previous is not None and period != "custom")
            + link("Vandaag", None)
            + link(
                "Volgende",
                next_day,
                available=(allow_future or stop <= today) and period != "custom",
            )
        )
        parameter = "days" if isinstance(period, int) else "period"
        latest = "" if allow_future else f' max="{today.isoformat()}"'
        hidden = "".join(
            f'<input type="hidden" name="{text(name)}" value="{text(value)}">'
            for name, value in filters.items()
            if name not in fields
        )
        line = f'''<div class="period-picker-line">
<nav class="period-navigation" aria-label="Periodenavigatie">{navigation}</nav>
<form class="controls" action="{text(path)}"><input type="hidden" name="{parameter}" value="{text(period)}">{hidden}
<label>Datum <input type="date" name="date" value="{selected.isoformat()}"{latest} required></label>{"".join(fields.values())}
<button class="secondary" type="submit">Tonen</button></form></div>'''
    extra = f'<div class="period-picker-actions">{actions}</div>' if actions else ""
    return f"""<section class="panel period-picker" aria-labelledby="period-picker-title">
<h2 id="period-picker-title">Periode en datum kiezen</h2>
<nav class="tabs" aria-label="Periode">{tabs}</nav>{line}{extra}</section>"""


def display_month(day: date) -> str:
    months = ENGLISH_MONTHS if language.get() == "en" else MONTHS
    return f"{months[day.month - 1].capitalize()} {day.year}"


def clock_time(value: str | None, zone: ZoneInfo) -> str:
    if not value:
        return "—"
    when = datetime.fromisoformat(value).astimezone(zone)
    return f"{display_date(when.date())}, {when:%H:%M %Z}"


def coaching_update_panel(
    update: Row | None, zone: ZoneInfo, *, calendar_link: bool = False
) -> str:
    if update is None:
        return ""
    day = datetime.fromtimestamp(update["updated_at"], zone).date()
    link = ""
    if calendar_link:
        url = text(f"/planner?period={update['period']}&date={update['period_start']}")
        link = f'<a href="{url}">Naar agenda</a>'
    return f"""<section class="panel coaching-update">
<div class="heading"><div><h2>Coachupdate</h2>
<time class="muted" datetime="{iso_timestamp(update["updated_at"])}">{display_date(day)}</time></div>{link}</div>
<div class="chatgpt-analysis-content" translate="no">{ANALYSIS_MARKDOWN.render(update["markdown"])}</div>
</section>"""


def days_until(days: int) -> str:
    if days == 0:
        return "vandaag"
    if days == 1:
        return "morgen"
    weeks = f" · {days // 7} wk" if days >= 14 else ""
    return f"over {days} dagen{weeks}"


def activity_rate(speed: float | None, sport: str) -> str:
    if speed is None or speed < 0.1:
        return "—"
    if sport in {"running", "walking", "hiking"}:
        return per_km(1000 / speed)
    if sport == "rowing":
        return f"{duration(500 / speed)} /500 m"
    return measure(speed * 3.6, "km/u", 1)


def activity_metrics(sport: str, metrics: dict[str, Any]) -> list[str]:
    """Return the available summary values for one stored activity, by sport."""
    seconds = metrics.get("timer_s")
    metres = metrics.get("distance_m")
    speed = metrics.get("speed_mps")
    if speed is None and seconds and metres:
        speed = metres / seconds
    values = (
        [duration(seconds) if seconds else "", distance(metres) if metres else ""]
        if sport == "rowing"
        else [distance(metres) if metres else "", duration(seconds) if seconds else ""]
    )
    heart = metrics.get("heart_rate_bpm")
    if sport != "other":
        values.append(activity_rate(speed, sport))
    values.append(measure(heart, "bpm") if heart else "")
    if sport == "cycling":
        values.append(measure(metrics.get("power_w"), "W"))
    elif sport == "rowing":
        values.append(measure(metrics.get("stroke_rate_spm"), "spm"))
    return [value for value in values if value and value != "—"]


def analysis_link(path: str) -> str:
    return (
        f' <a class="analysis-link" href="{path}#chatgpt-analysis" '
        'title="Opgeslagen ChatGPT-analyse openen">Analyse</a>'
    )


def layout(title: str, body: str, *, section: str = "") -> str:
    navigation = (
        ("/", "Dashboard"),
        ("/planner", "Agenda"),
        ("/summary", "Training"),
        ("/activities", "Activiteiten"),
        ("/performance", "Prestaties"),
        ("/health", "Gezondheid"),
        ("/status", "Systeem"),
    )
    section = section or {
        "Dashboard": "/",
        "Trainingsoverzicht": "/summary",
        "Periodes vergelijken": "/summary",
        "Activiteiten": "/activities",
        "Prestaties": "/performance",
        "Gezondheid": "/health",
        "Gezondheidsarchief": "/health",
        "Status": "/status",
    }.get(title, "/activities")
    links = "".join(
        f'<a href="{href}"{" aria-current=page" if href == section else ""}>{name}</a>'
        for href, name in navigation
    )
    selected = language.get()
    languages = "".join(
        f'<option value="{text(language_url(code))}" lang="{code}" aria-label="{name}"'
        f"{' selected' if code == selected else ''}>{short}</option>"
        for code, name, short in (("nl", "Nederlands", "NLD"), ("en", "English", "ENG"))
    )
    return f"""<!doctype html>
<html lang="{selected}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{text(translate(title))} · Garmin Training Hub</title><link rel="stylesheet" href="/dashboard.css"></head>
<body><a class="skip" href="#main">Naar de inhoud</a><header class="top"><div class="shell">
<a class="brand" href="/"><span class="mark" aria-hidden="true">G</span> Garmin Training Hub</a>
<nav aria-label="Hoofdnavigatie">{links}</nav>
<select class="language-switch" aria-label="Taal">{languages}</select>
</div></header>
<main id="main" class="shell">{body}</main><footer class="shell">Gegevens van Garmin. Afgeleide waarden worden lokaal berekend.</footer>
<script src="/dashboard.js" defer></script></body></html>"""


def table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    headings = "".join(f'<th scope="col">{text(label)}</th>' for label in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="table-scroll"><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>'


def health_chart(label: str, unit: str, data: dict[str, Any], link: str = "") -> str:
    title = f'<a href="{text(link)}">{text(label)}</a>' if link else text(label)
    chart_data = {"label": translate(label), "unit": translate(unit), **data}
    if "overlayLabels" in data:
        chart_data["overlayLabels"] = [translate(item) for item in data["overlayLabels"]]
    chart = text(compact(chart_data))
    instruction = "Gebruik de pijltjestoetsen om metingen te bekijken."
    if data.get("links"):
        instruction += " Druk op Enter om de gekozen datum te openen."
    return f'''<div class="chart" data-health-chart="{chart}" hidden><h3>{title} <span class="muted">{text(unit)}</span></h3>
<div class="chart-frame"><canvas tabindex="0" aria-label="{text(label)}. {instruction}"></canvas>
<output class="chart-tooltip" aria-live="polite" hidden></output></div></div>'''


def heart_rate_ranges(floors: Sequence[int]) -> list[str]:
    return [
        f"Onder {floors[0]} bpm",
        *(f"{lo}–{hi - 1} bpm" for lo, hi in pairwise(floors)),
        f"{floors[-1]} bpm en hoger",
    ]


def running_distribution(
    data: Distribution,
    profile: AthleteProfile | None = None,
    *,
    partial: bool = False,
    race: bool = False,
    floors: Sequence[int] = (),
) -> str:
    coverage = (
        "Dekking onbekend"
        if data.coverage is None
        else f"{format_number(data.coverage, 1)}% dekking"
    )
    quality = {"high": "Hoog", "good": "Goed", "limited": "Beperkt", "missing": "Onvoldoende"}[
        data.quality
    ]
    if data.coverage is not None:
        coverage += f" · {quality}"
    easy = data.easy_pct
    intervals = heart_rate_ranges(floors[:4]) if floors else [""] * 5
    rows = "".join(
        f'<li class="zone-row z{index}" title="{text(bounds)}"><span>Z{index} {name}</span>'
        + (
            f'<meter min="0" max="100" value="{100 * elapsed / data.valid_s:.3f}" aria-label="Z{index} {name}"></meter>'
            f"<strong>{format_number(100 * elapsed / data.valid_s, 1)}%</strong><small>{duration(elapsed)}</small>"
            if easy is not None
            else '<span class="zone-missing">—</span>'
        )
        + "</li>"
        for index, (name, elapsed, bounds) in enumerate(
            zip(ZONE_NAMES, data.seconds, intervals, strict=True), 1
        )
    )
    verdict = ""
    if profile:
        assessment = assess_distribution(data, profile, partial=partial, race=race)
        status, tone, explanation = DISTRIBUTION_STATUS[assessment]
        if assessment == "provisional" and easy is not None:
            relative = (
                "onder"
                if easy < profile.easy_min
                else "boven"
                if easy > profile.easy_max
                else "binnen"
            )
            explanation = f"Het rustige aandeel ligt tot nu toe {relative} het richtbereik."
        verdict = (
            f'<p class="zone-verdict"><strong class="load-level load-{tone}">{status}</strong> {explanation}</p>'
            f'<p class="muted chart-note">Richtbereik {profile.easy_min}–{profile.easy_max}% rustig</p>'
        )
    share = (
        f"<p><strong>{format_number(easy, 1)}% rustig</strong> · {format_number(100 - easy, 1)}% intensiever</p>"
        if easy is not None
        else "<p>Geen gemeten zonetijd beschikbaar.</p>"
    )
    missing = (
        duration(max(0, data.eligible_s - data.valid_s)) if data.eligible_s is not None else "—"
    )
    estimated = f" · {data.estimated} met geschatte drempel" if data.estimated else ""
    return f"""<div class="zone-distribution">{verdict}{share}<ul class="zone-list">{rows}</ul>
<p class="muted chart-note">{data.included} van {data.activities} hardloopsessies · {coverage}{estimated}</p>
<details><summary>Meetdekking</summary><p class="muted">Totale hardlooptijd {duration(data.eligible_s)} · geanalyseerd {duration(data.analyzed_s) if data.included else "—"} · geldige hartslag {duration(data.valid_s) if data.included else "—"} · zonder geldige zonetijd {missing} · {data.activities - data.included} sessies zonder zonetijd.</p></details></div>"""


def chart_series(
    label: str,
    unit: str,
    days: Sequence[date],
    values: Sequence[float | None],
    *,
    overlays: Sequence[Sequence[float | None]] = (),
    overlay_labels: Sequence[str] = (),
) -> str:
    if not any(value is not None for value in values):
        return ""
    dates = [day.isoformat() for day in days]
    return health_chart(
        label,
        unit,
        {
            "points": list(values),
            "start": dates[0],
            "end": dates[-1],
            "dates": dates,
            "overlays": list(overlays),
            "overlayLabels": list(overlay_labels),
        },
    )


def kpi_strip(items: Iterable[tuple[str, str, str]]) -> str:
    return (
        '<dl class="kpi-strip">'
        + "".join(
            f"<div><dt>{text(label)}</dt><dd>{text(value)}</dd><small>{text(note)}</small></div>"
            for label, value, note in items
        )
        + "</dl>"
    )
