from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

from .config import AppError
from .dashboard_language import translate
from .planner_events import event_context, refresh_events
from .planner_preferences import WEEKDAYS, AvailabilityException, PlanningPreferences, rule_for_day
from .planner_reconciliation import accept_calendar_change, reconcile, reconciliation_status
from .store import open_store
from .util import iso_timestamp
from .web_components import (
    COACHING_RELATIONS,
    activity_name,
    clock_time,
    coaching_period,
    days_until,
    display_date,
    distance,
    duration,
    layout,
    measure,
    per_km,
    table,
    text,
    verbatim,
)
from .workout_model import (
    SPORT_TARGETS,
    StructuredWorkout,
    local_day,
    parse_model,
    workout_reuse_key,
    workout_summary,
)
from .workout_service import WorkoutManager, positive_id

WORKOUT_LIBRARY_LIMIT = 80

SPORT_LABELS = {
    "running": "Hardlopen",
    "cycling": "Fietsen",
    "rowing": "Roeien",
    "walking": "Wandelen",
    "hiking": "Trektocht",
    "swimming": "Zwemmen",
    "strength_training": "Krachttraining",
    "other": "Overig",
}
WORKOUT_ENVIRONMENTS = {
    "outdoor": "Buiten",
    "indoor": "Binnen",
    "treadmill": "Loopband",
    "virtual": "Virtueel",
    "trail": "Trail",
}
DAY_LABELS: dict[str, str] = dict(
    zip(
        WEEKDAYS,
        ("Maandag", "Dinsdag", "Woensdag", "Donderdag", "Vrijdag", "Zaterdag", "Zondag"),
        strict=True,
    )
)


def href(path: str, **values: Any) -> str:
    return text(f"{path}?{urlencode(values)}")


def workout_sport_label(sport: str, activity_type: str | None) -> str:
    if activity_type is None:
        return translate(SPORT_LABELS[sport])
    if activity_type in WORKOUT_ENVIRONMENTS:
        return (
            f"{translate(SPORT_LABELS[sport])} · {translate(WORKOUT_ENVIRONMENTS[activity_type])}"
        )
    return translate(activity_name(activity_type))


def page(body: str, title: str = "Agenda", *, active: str = "/planner") -> str:
    links = (
        ("/planner", "Agenda"),
        ("/planner/events", "Evenementen"),
        ("/planner/library", "Workoutbibliotheek"),
        ("/planner/preferences", "Trainingsvoorkeuren"),
    )
    nav = "".join(
        f'<a href="{path}"{" aria-current=page" if path == active else ""}>{label}</a>'
        for path, label in links
    )
    return layout(
        title,
        f'<nav class="tabs planner-nav" aria-label="Agenda en planning">{nav}</nav>{body}',
        section="/planner",
    )


def control(csrf: str, fields: dict[str, Any], action: str) -> str:
    return (
        f'<form class="controls" method="post" action="/planner/{action}"><input type="hidden" name="csrf" value="{text(csrf)}">'
        + "".join(
            f'<input type="hidden" name="{key}" value="{text(value)}">'
            for key, value in fields.items()
        )
    )


def input_field(
    name: str, label: str, value: Any = "", *, kind: str = "text", attributes: str = ""
) -> str:
    return f'<label>{label} <input class="planner-input" name="{name}" type="{kind}" value="{text(value if value is not None else "")}" {attributes}></label>'


def options(
    name: str, label: str, labels: dict[str, str], selected: Any = "", *, multiple: bool = False
) -> str:
    values = selected if isinstance(selected, (list, tuple)) else [selected]
    if multiple:
        choices = "".join(
            f'<label><input type="checkbox" name="{name}" value="{key}"{" checked" if key in values else ""}> {text(label)}</label>'
            for key, label in labels.items()
        )
        return f'<fieldset class="planner-options"><legend>{label}</legend>{choices}</fieldset>'
    choices = "".join(
        f'<option value="{key}"{" selected" if key in values else ""}>{text(value)}</option>'
        for key, value in labels.items()
    )
    return f'<label>{label} <select name="{name}">{choices}</select></label>'


CLASSIFICATION_LABELS = {
    "": "Vrij",
    "easy": "Rustig",
    "long": "Lange duur",
    "tempo": "Tempo",
    "threshold": "Drempel",
    "interval": "Intervallen",
    "recovery": "Herstel",
    "race": "Wedstrijd",
    "other": "Overig",
}
STRENGTH_LABELS = {
    "flexible": "Flexibel",
    "preferred": "Voorkeur",
    "required": "Verplicht",
    "rest": "Verplichte rust",
}
EXCEPTION_LABELS = {
    "unavailable": "Niet beschikbaar",
    "rest": "Rust",
    "available": "Beschikbaar",
    "modified": "Andere training",
}
AMBITION_LEVELS = (
    ("Ontspannen", "Richt je op plezier, gezondheid en behoud van conditie."),
    ("Behoedzaam", "Verbeter geleidelijk met ruime marges voor herstel."),
    ("Gebalanceerd", "Breng prestatieverbetering, trainingsbelasting en herstel in balans."),
    ("Ambitieus", "Train uitdagend en doelgericht met een geleidelijke opbouw."),
    (
        "Prestatiegericht",
        "Streef naar maximale, duurzame prestatieverbetering binnen je beschikbare tijd en herstelvermogen.",
    ),
)


def weekday_summary(day: str, rule: dict[str, Any], rest_days: list[str]) -> tuple[str, str]:
    """Return a short status class and readable summary of one weekly routine day."""
    if rule.get("strength") == "rest" or day in rest_days:
        return "rest", "Verplichte rust"
    if rule.get("availability") == "unavailable":
        return "rest", "Niet beschikbaar"
    parts = []
    if sport := rule.get("sport"):
        main = SPORT_LABELS[sport]
        if rule.get("strength") in {"preferred", "required"}:
            main += f" ({STRENGTH_LABELS[rule['strength']].lower()})"
        parts.append(main)
    if rule.get("alternatives"):
        parts.append("of " + " / ".join(SPORT_LABELS[item] for item in rule["alternatives"]))
    if rule.get("classification"):
        parts.append(CLASSIFICATION_LABELS[rule["classification"]])
    if rule.get("duration_minutes"):
        parts.append(f"{rule['duration_minutes']} min")
    if rule.get("optional_sports"):
        parts.append(
            "optioneel " + " / ".join(SPORT_LABELS[item] for item in rule["optional_sports"])
        )
    return ("planned" if sport else "free"), " · ".join(parts) or "Geen vaste invulling"


def preferences_page(service: WorkoutManager, csrf: str, exception_id: str = "") -> str:
    profile = service.preferences()
    configured = profile["configured"]
    defaults = profile["preferences"]
    legacy = profile["legacy_routine"]
    rest_days = configured.get("mandatory_rest_days") or []
    sport_options = {
        "": "Geen voorkeur",
        **{key: SPORT_LABELS[key] for key in SPORT_TARGETS},
    }
    sports = {key: value for key, value in sport_options.items() if key}
    daily = []
    for day, label in DAY_LABELS.items():
        rule = configured.get("weekly_days", {}).get(day, {})
        current = (
            f'<p class="muted">Eerder opgeslagen · {verbatim(legacy[day])}</p>'
            if day in legacy
            else ""
        )
        status, summary = weekday_summary(day, rule, rest_days)
        daily.append(
            f'<details class="weekday-rule weekday-{status}"><summary><span class="weekday-name">{label}</span>'
            f'<span class="weekday-summary">{text(summary)}</span></summary>{current}'
            + control(csrf, {"weekday": day}, "weekday")
            + options("strength", "Dagtype", STRENGTH_LABELS, rule.get("strength", "flexible"))
            + options(
                "availability",
                "Beschikbaarheid",
                {"available": "Beschikbaar", "unavailable": "Niet beschikbaar"},
                rule.get("availability", "available"),
            )
            + options("sport", "Voorkeursactiviteit", sport_options, rule.get("sport"))
            + options(
                "alternatives",
                "Alternatieve sporten",
                sports,
                rule.get("alternatives"),
                multiple=True,
            )
            + options(
                "optional_sports",
                "Optionele tweede training",
                sports,
                rule.get("optional_sports"),
                multiple=True,
            )
            + options(
                "classification", "Trainingstype", CLASSIFICATION_LABELS, rule.get("classification")
            )
            + input_field(
                "duration_minutes",
                "Voorkeursduur (min)",
                rule.get("duration_minutes"),
                kind="number",
                attributes='min="1" max="1440"',
            )
            + input_field(
                "max_sessions",
                "Max. sessies",
                rule.get("max_sessions"),
                kind="number",
                attributes='min="0" max="5"',
            )
            + options(
                "intensity",
                "Intensiteit",
                {"": "Vrij", "easy": "Rustig", "moderate": "Matig", "high": "Intensief"},
                rule.get("intensity"),
            )
            + input_field("notes", "Notitie", rule.get("notes"), attributes='maxlength="400"')
            + f"<button>{label} opslaan</button></form></details>"
        )
    km = configured.get("running_distance_km") or [None, None]
    easy = configured.get("easy_time_percent") or [None, None]
    advanced = (
        '<details class="settings-more"><summary>Meer instellingen</summary><div class="controls">'
        + input_field(
            "max_sessions_per_day",
            "Max. sessies per dag",
            configured.get("max_sessions_per_day"),
            kind="number",
            attributes='min="1" max="5"',
        )
        + input_field(
            "easy_low",
            "Rustige tijd vanaf (%)",
            easy[0],
            kind="number",
            attributes='min="0" max="100"',
        )
        + input_field(
            "easy_high",
            "Rustige tijd tot (%)",
            easy[1],
            kind="number",
            attributes='min="0" max="100"',
        )
        + options(
            "running_target",
            "Standaarddoel hardlopen",
            {
                "": "Vrij",
                "pace": "Tempo",
                "heart_rate": "Hartslag",
                "power": "Vermogen",
                "cadence": "Cadans",
            },
            configured.get("sport_references", {}).get("running", {}).get("preferred_target"),
        )
        + input_field(
            "cross_training",
            "Crosstraining",
            configured.get("cross_training"),
            attributes='maxlength="400"',
        )
        + input_field(
            "availability_notes",
            "Beschikbaarheid",
            configured.get("availability_notes"),
            attributes='maxlength="400"',
        )
        + "</div></details>"
    )
    ambition_levels = "".join(
        f"<li><strong>{text(label)}</strong> {text(description)}</li>"
        for label, description in AMBITION_LEVELS
    )
    general = (
        control(csrf, {}, "preferences")
        + options(
            "training_ambition",
            "Trainingsambitie",
            {
                str(level): f"{level}. {translate(label)}"
                for level, (label, _) in enumerate(AMBITION_LEVELS, 1)
            },
            str(defaults["training_ambition"]),
        )
        + options("primary_sport", "Hoofdsport", sport_options, defaults.get("primary_sport"))
        + options(
            "secondary_sports",
            "Andere sporten",
            sports,
            configured.get("secondary_sports"),
            multiple=True,
        )
        + input_field(
            "km_low",
            "Weekafstand vanaf (km)",
            km[0],
            kind="number",
            attributes='min="0" max="500" step="0.1"',
        )
        + input_field(
            "km_high",
            "Weekafstand tot (km)",
            km[1],
            kind="number",
            attributes='min="0" max="500" step="0.1"',
        )
        + input_field(
            "running_sessions",
            "Loopsessies per week",
            configured.get("running_sessions"),
            kind="number",
            attributes='min="0" max="21"',
        )
        + input_field(
            "total_sessions",
            "Alle sessies per week",
            configured.get("total_sessions"),
            kind="number",
            attributes='min="0" max="21"',
        )
        + options(
            "long_run_day",
            "Lange duurloop",
            {"": "Vrij", **DAY_LABELS},
            configured.get("long_run_day"),
        )
        + options(
            "mandatory_rest_days",
            "Verplichte rustdagen",
            DAY_LABELS,
            rest_days,
            multiple=True,
        )
        + options(
            "preferred_days",
            "Voorkeursdagen",
            DAY_LABELS,
            configured.get("preferred_days"),
            multiple=True,
        )
        + options(
            "quality_days",
            "Dagen voor intensieve training",
            DAY_LABELS,
            configured.get("quality_days"),
            multiple=True,
        )
        + '<details class="settings-more"><summary>Wat betekenen de ambitieniveaus?</summary>'
        + f'<ol class="muted">{ambition_levels}</ol></details>'
        + advanced
        + "<button>Algemene voorkeuren opslaan</button></form>"
    )

    def readable_day(value: str | None) -> str:
        return display_date(local_day(value)) if value else "—"

    exceptions = (
        table(
            ("Van", "Tot", "Afspraak", "Reden", "Actie"),
            [
                (
                    readable_day(item["start_date"]),
                    readable_day(item["end_date"]),
                    text(EXCEPTION_LABELS.get(item["availability"], item["availability"])),
                    verbatim(item["reason"]),
                    f'<a href="{href("/planner/preferences", exception=item["id"])}#beschikbaarheid">Bewerken</a>',
                )
                for item in profile["exceptions"]
            ],
        )
        if profile["exceptions"]
        else '<p class="muted">Geen uitzonderingen in de komende vier weken.</p>'
    )
    exception: dict[str, Any] = next(
        (item for item in profile["exceptions"] if item["id"] == exception_id), {}
    )
    exception_form = (
        f'<details class="settings-more"{" open" if exception else ""}><summary>'
        f"{'Uitzondering bewerken' if exception else 'Uitzondering toevoegen'}</summary>"
        + control(csrf, {"id": exception["id"]} if exception else {}, "availability")
        + input_field(
            "start_date",
            "Van",
            exception.get("start_date", service.today().isoformat()),
            kind="date",
            attributes="required",
        )
        + input_field("end_date", "Tot", exception.get("end_date"), kind="date")
        + options(
            "availability",
            "Afspraak",
            EXCEPTION_LABELS,
            exception.get("availability", "unavailable"),
        )
        + options(
            "sport",
            "Vervangende sport",
            sport_options,
            (exception.get("preference") or {}).get("sport"),
        )
        + input_field("expires_on", "Vervalt op", exception.get("expires_on"), kind="date")
        + input_field("reason", "Reden", exception.get("reason"), attributes='maxlength="400"')
        + "<button>Uitzondering opslaan</button></form></details>"
    )
    conflicts = (
        '<p class="message">Sommige voorkeuren overlappen met een rustdag of beschikbare sessies. Controleer je weekindeling.</p>'
        if profile["conflicts"]
        else ""
    )
    return page(
        f'<div class="planner-settings"><h1>Trainingsvoorkeuren</h1>{conflicts}'
        '<section class="panel"><h2>Vaste trainingsweek</h2>'
        '<p class="muted">Open een dag om rust, voorkeursactiviteit, alternatieven of een optionele tweede training aan te passen.</p>'
        f'<div class="weekday-rules">{"".join(daily)}</div></section>'
        f'<section class="panel"><h2>Algemeen</h2>{general}</section>'
        f'<section class="panel" id="beschikbaarheid"><h2>Tijdelijke uitzonderingen</h2>{exceptions}{exception_form}</section></div>',
        "Trainingsvoorkeuren",
        active="/planner/preferences",
    )


def event_goal_label(event: dict[str, Any]) -> str:
    if event["target_time_s"] is None:
        return (
            "Geen doeltijd ingesteld"
            if event.get("target_time_status") == "no_goal"
            else "Doeltijd niet beschikbaar"
        )
    target = f"Doel {duration(event['target_time_s'])}"
    if event["target_pace_s_per_km"] is not None:
        target += f" · {per_km(event['target_pace_s_per_km'])}"
    elif event["target_speed_mps"] is not None:
        target += f" · {measure(event['target_speed_mps'] * 3.6, 'km/u', 1)}"
    if event.get("target_time_stale"):
        target += " · Laatst bekende doeltijd"
    return target


def event_facts(event: dict[str, Any], *, sport: bool = True) -> str:
    facts = [display_date(local_day(event["date"]))]
    if sport and event.get("sport") in SPORT_LABELS:
        facts.append(SPORT_LABELS[event["sport"]])
    if event.get("distance_m") is not None:
        facts.append(distance(event["distance_m"]))
    if event["days_remaining"] >= 0:
        facts.append(days_until(event["days_remaining"]))
    return " · ".join(facts)


def event_card(event: dict[str, Any], service: WorkoutManager) -> str:
    day = event["date"]
    rule = rule_for_day(service.preferences(day, day), local_day(day))
    conflict = '<span class="pill">Botst met beschikbaarheid</span>' if rule["blocked"] else ""
    primary = '<span class="pill">Primair in Garmin</span>' if event.get("primary") else ""
    return (
        f'<article class="planner-event-detail"><h2><a href="{href("/planner/events", id=event["event_id"])}">{verbatim(event["name"])}</a></h2>'
        f'<p class="muted">{event_facts(event)}</p><p>{event_goal_label(event)}</p>{primary}{conflict}</article>'
    )


def coaching_assessment_link(service: WorkoutManager) -> str:
    """Link to the stored coaching update that holds ChatGPT's race goal assessment."""
    if not (service.cfg.data / "analyzer.sqlite3").is_file():
        return ""
    with open_store(service.cfg.data) as store:
        update, relation = store.applicable_coaching_update(service.today())
    if update is None:
        return (
            '<p class="muted chart-note">Er is nog geen coachupdate met een beoordeling '
            "van je wedstrijddoelen opgeslagen.</p>"
        )
    context = COACHING_RELATIONS.get(relation, "")
    label = f'<span class="pill">{context}</span> ' if context else ""
    updated = iso_timestamp(update["updated_at"])
    url = href("/planner", period=update["period"], date=update["period_start"])
    return (
        '<div class="coaching-assessment"><div><p class="label">Laatste beoordeling van je wedstrijddoelen</p>'
        f"<p>{label}Coachupdate · {coaching_period(update)}</p>"
        f'<p class="muted chart-note">Bijgewerkt <time datetime="{updated}">{clock_time(updated, service.zone)}</time>. '
        "Een momentopname van je coach, geen voorspelling.</p></div>"
        f'<a href="{url}">Beoordeling bekijken</a></div>'
    )


def events_page(service: WorkoutManager, query: dict[str, list[str]], csrf: str) -> str:
    identifier = positive_id(int(query.get("id", ["0"])[0]))
    data = event_context(service, event_id=identifier, limit=30)
    fresher = (
        "Nog niet gesynchroniseerd"
        if data["last_successful_sync"] is None
        else "Laatst gesynchroniseerd " + clock_time(data["last_successful_sync"], service.zone)
    )
    warning = (
        '<p class="message">Garmin kon de agenda momenteel niet bijwerken. Laatst opgeslagen gegevens worden getoond.</p>'
        if data["status"] == "stale"
        else ""
    )
    form = control(csrf, {}, "events-refresh") + "<button>Evenementen bijwerken</button></form>"
    items = data["upcoming_events"]
    event = data.get("event")
    if identifier and event is None:
        raise AppError("garmin_event_not_found")
    if event:
        items = [event]
        warning += f"<p>{verbatim(event.get('location') or '')} {text(event.get('start_local_time') or '')}</p>"
        if event["state"] == "removed" or event.get("garmin_status") in {"cancelled", "canceled"}:
            warning += '<p class="message">Dit evenement is verwijderd of geannuleerd in Garmin Connect.</p>'
    cards = (
        '<div class="planner-events">'
        + "".join(event_card(item, service) for item in items)
        + "</div>"
        if items
        else "<p>Geen aankomende Garmin-evenementen opgeslagen.</p>"
    )
    return page(
        f'<div class="heading"><h1>Garmin-evenementen</h1>{form}</div><section class="panel"><p>{text(fresher)}</p>{warning}{cards}{coaching_assessment_link(service)}</section>',
        "Evenementen",
        active="/planner/events",
    )


def delete_workouts_button(label: str) -> str:
    return (
        '<button class="secondary danger" type="submit" '
        'data-confirm="Deze selectie definitief uit de bibliotheek en Garmin Connect verwijderen?">'
        f"{label}</button>"
    )


def library_page(service: WorkoutManager, query: dict[str, list[str]], csrf: str) -> str:
    sport = query.get("sport", [""])[0]
    name = query.get("name", [""])[0].strip().casefold()
    classification = query.get("classification", [""])[0].strip()
    ownership = query.get("ownership", [""])[0]
    duration_min = int(query.get("duration", [""])[0] or 0) * 60
    distance_min = float(query.get("distance", [""])[0] or 0) * 1000
    workouts = []
    if ownership != "external":
        seen: set[str] = set()
        for row in service.rows(
            """SELECT garmin_id,definition FROM workout_library WHERE state='verified'
               ORDER BY updated DESC, local_id LIMIT 200"""
        ):
            workout = StructuredWorkout.model_validate_json(row["definition"])
            amount = workout_summary(workout)
            if (
                sport
                and workout.sport_type != sport
                or name
                and name not in workout.name.casefold()
                or classification
                and workout.classification != classification
                or duration_min
                and (amount["calculable_duration_s"] or 0) < duration_min
                or distance_min
                and (amount["calculable_distance_m"] or 0) < distance_min
            ):
                continue
            key = workout_reuse_key(workout)
            if key in seen:
                continue
            seen.add(key)
            workout_id = row["garmin_id"]
            workouts.append(
                (
                    f'<input type="checkbox" name="workout_id" value="{workout_id}" aria-label="Selecteer workout {text(workout.name)}">',
                    f'<a href="{href("/planner/workout", id=workout_id)}">{verbatim(workout.name)}</a>',
                    workout_sport_label(workout.sport_type, workout.activity_type),
                    "Beheerd",
                )
            )
    if ownership == "external" or query.get("live") == ["1"]:
        for workout in service.list_workouts()["workouts"]:
            if (
                workout["managed"]
                or sport
                and sport != workout["sport"]
                or name
                and name not in workout["name"].casefold()
                or classification
                or duration_min
                or distance_min
            ):
                continue
            workouts.append(
                (
                    "",
                    f'<a href="{href("/planner/workout", id=workout["workout_id"], live=1)}">{verbatim(workout["name"])}</a>',
                    text(SPORT_LABELS.get(workout["sport"], workout["sport"])),
                    "Extern",
                )
            )
    filters = (
        '<form class="controls" method="get" action="/planner/library">'
        + input_field("name", "Naam", name)
        + options(
            "sport",
            "Sport",
            {
                "": "Alle sporten",
                **SPORT_LABELS,
            },
            sport,
        )
        + options(
            "ownership",
            "Beheer",
            {"": "Beheerde workouts", "external": "Externe Garmin-workouts"},
            ownership,
        )
        + options(
            "classification",
            "Type",
            {
                "": "Alle types",
                "easy": "Rustig",
                "long": "Lange duur",
                "threshold": "Drempel",
                "interval": "Intervallen",
                "tempo": "Tempo",
                "recovery": "Herstel",
                "race": "Wedstrijd",
                "other": "Overig",
            },
            classification,
        )
        + input_field(
            "duration",
            "Min. minuten",
            duration_min // 60 or "",
            kind="number",
            attributes='min="0"',
        )
        + input_field(
            "distance",
            "Min. km",
            distance_min / 1000 or "",
            kind="number",
            attributes='min="0" step="0.1"',
        )
        + "<button>Filter</button></form>"
    )
    workouts = workouts[:WORKOUT_LIBRARY_LIMIT]
    headers = ("Workout", "Sport", "Beheer")
    if any(row[0] for row in workouts):
        listing = (
            '<form method="post" action="/planner/delete-workouts">'
            f'<input type="hidden" name="csrf" value="{text(csrf)}"><div class="controls">'
            + delete_workouts_button("Geselecteerde workouts verwijderen")
            + "</div>"
            + table(("Selecteren", *headers), workouts)
            + "</form>"
        )
    elif workouts:
        listing = table(headers, [row[1:] for row in workouts])
    else:
        listing = '<p class="muted">Geen workouts voor deze selectie.</p>'
    outcomes = (
        ("deleted", "Verwijderd uit de workoutbibliotheek: {0}."),
        ("scheduled", "Nog ingepland, verwijder eerst de agendavermeldingen: {0}."),
        ("unresolved", "Onbevestigde agendavermeldingen, controleer eerst de agenda: {0}."),
        ("protected", "Niet meer in beheer of gewijzigd in Garmin Connect: {0}."),
        ("unconfirmed", "Garmin Connect kon de verwijdering niet bevestigen: {0}."),
    )
    notices = [
        text(message.format(count))
        for key, message in outcomes
        if (count := query.get(key, [""])[0]).isascii() and count.isdecimal() and len(count) <= 2
    ]
    if query.get("delete_selection") == ["invalid"]:
        notices.append("Selecteer minstens één beheerde workout.")
    feedback = "".join(f'<p class="message" role="status">{notice}</p>' for notice in notices)
    return page(
        f'<div class="heading"><h1>Workoutbibliotheek</h1><a class="button" href="/planner/builder">Workout maken</a></div><section class="panel">{filters}'
        f"{feedback}{listing}</section>",
        "Workoutbibliotheek",
        active="/planner/library",
    )


def reconciliation_page(service: WorkoutManager, csrf: str) -> str:
    data = reconciliation_status(service)
    labels = {
        "moved_externally": "Verplaatst in Garmin",
        "missing_from_observed_window": "Ontbreekt in bekeken agenda",
        "different_workout": "Andere workout",
        "duplicate_calendar_occurrence": "Meer dan één agendavermelding",
        "missing_workout_definition": "Workout ontbreekt in Garmin",
        "workout_definition_changed_in_garmin": "Garmin-definitie gewijzigd",
        "workout_ownership_changed": "Eigendom niet bevestigd",
    }
    rows = []
    for item in data.get("discrepancies", ()):
        action = ""
        if item["kind"] in {"moved_externally", "missing_from_observed_window"}:
            moved = item["kind"] == "moved_externally"
            action = (
                control(
                    csrf,
                    {
                        "occurrence_id": item["occurrence_id"],
                        "decision": "accept_move" if moved else "accept_cancellation",
                    },
                    "calendar-accept",
                )
                + '<button class="secondary">'
                + ("Verplaatsing accepteren" if moved else "Verwijdering verifiëren en accepteren")
                + "</button></form>"
            )
        rows.append(
            (
                text(item["intended_date"]),
                text(item["observed_date"] or "—"),
                labels.get(item["kind"], "Controleren"),
                action,
            )
        )
    form = (
        control(csrf, {}, "calendar-reconcile")
        + "<button>Garmin-agenda controleren</button></form>"
    )
    checks = (
        table(("Gepland", "Aangetroffen", "Verschil", "Actie"), rows)
        if rows
        else "<p>Geen verschillen in de opgeslagen controle.</p>"
    )
    operations = "".join(
        f'<li><a href="{href("/planner/request", id=entry["id"])}">Openstaande publicatie</a></li>'
        for entry in data["incomplete_operations"]
    )
    return page(
        f'<h1>Garmin-agendacontrole</h1><section class="panel">{form}<p>Laatste controle {text(data["last_successful_sync"] or "—")}</p>{checks}<ul>{operations}</ul></section>',
        "Garmin-agendacontrole",
    )


def handle_planner_form(service: WorkoutManager, path: str, form: dict[str, list[str]]) -> str:
    def field(name: str) -> str:
        return form.get(name, [""])[0]

    def integer(name: str) -> int | None:
        value = field(name)
        return int(value) if value else None

    def range_fields(low: str, high: str, convert):
        values = (field(low), field(high))
        if not any(values):
            return None
        if not all(values):
            raise AppError("training_preference_range_requires_both_bounds")
        return tuple(convert(value) for value in values)

    if path == "/planner/preferences":
        update: dict[str, Any] = {
            key: field(key) or None
            for key in ("primary_sport", "long_run_day", "cross_training", "availability_notes")
        }
        update |= {
            key: integer(key)
            for key in ("running_sessions", "total_sessions", "max_sessions_per_day")
        }
        update |= {
            key: form.get(key, [])
            for key in ("secondary_sports", "preferred_days", "quality_days", "mandatory_rest_days")
        }
        update |= {
            "running_distance_km": range_fields("km_low", "km_high", float),
            "easy_time_percent": range_fields("easy_low", "easy_high", int),
            "sport_references": {"running": {"preferred_target": field("running_target") or None}},
        }
        if "training_ambition" in form:
            update["training_ambition"] = integer("training_ambition")
        service.save_preferences(parse_model(PlanningPreferences, update))
        return "/planner/preferences"
    if path == "/planner/weekday":
        service.save_preferences(
            parse_model(
                PlanningPreferences,
                {
                    "weekly_days": {
                        field("weekday"): {
                            "strength": field("strength"),
                            "availability": field("availability"),
                            "sport": field("sport") or None,
                            "alternatives": form.get("alternatives", []),
                            "optional_sports": form.get("optional_sports", []),
                            "classification": field("classification") or None,
                            "duration_minutes": integer("duration_minutes"),
                            "max_sessions": integer("max_sessions"),
                            "intensity": field("intensity") or None,
                            "notes": field("notes"),
                        }
                    }
                },
            )
        )
        return "/planner/preferences"
    if path == "/planner/availability":
        identifier = field("id") or None
        saved = (
            service.rows("SELECT definition FROM training_exceptions WHERE id=?", identifier)
            if identifier
            else []
        )
        preference = (json.loads(saved[0]["definition"]).get("preference") or {}) if saved else {}
        if field("sport"):
            preference["sport"] = field("sport")
        else:
            preference.pop("sport", None)
        service.save_availability(
            parse_model(
                AvailabilityException,
                {
                    "start_date": field("start_date"),
                    "end_date": field("end_date") or field("start_date"),
                    "availability": field("availability"),
                    "preference": preference or None,
                    "expires_on": field("expires_on") or None,
                    "reason": field("reason"),
                },
            ),
            identifier,
        )
        return "/planner/preferences"
    if path == "/planner/events-refresh":
        refresh_events(service, force_details=True)
        return "/planner/events"
    if path == "/planner/calendar-reconcile":
        reconcile(service)
        return "/planner/reconcile"
    if path == "/planner/calendar-accept":
        accept_calendar_change(service, int(field("occurrence_id")), field("decision"))
        return "/planner/reconcile"
    if path == "/planner/association":
        identifier = field("occurrence_id")
        occurrence_id = identifier if len(identifier) == 32 else int(identifier)
        service.associate(
            occurrence_id,
            integer("activity_id"),
            field("reason")[:400],
            substitution=field("substitution") == "1",
        )
        return f"/planner/execution?id={occurrence_id}"
    raise AppError("workout_invalid_operation")
