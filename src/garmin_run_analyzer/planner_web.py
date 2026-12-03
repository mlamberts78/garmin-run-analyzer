from __future__ import annotations

import json
from typing import Any, cast
from urllib.parse import urlencode

from .config import AppError
from .planner_events import event_context, refresh_events
from .planner_preferences import WEEKDAYS, AvailabilityException, PlanningPreferences, rule_for_day
from .planner_reconciliation import accept_calendar_change, reconcile, reconciliation_status
from .planner_strategy import TRANSITIONS, Status, Strategy, save_strategy, strategies
from .web_components import distance, duration, layout, per_km, table, text
from .workout_model import StructuredWorkout, local_day, parse_model, workout_summary
from .workout_service import WorkoutManager, positive_id

SPORT_LABELS = {"running": "Hardlopen", "cycling": "Fietsen", "rowing": "Roeien", "other": "Overig"}
DAY_LABELS: dict[str, str] = dict(
    zip(
        WEEKDAYS,
        ("Maandag", "Dinsdag", "Woensdag", "Donderdag", "Vrijdag", "Zaterdag", "Zondag"),
        strict=True,
    )
)
PLAN_LABELS = {
    "draft": "Concept",
    "active": "Actief",
    "paused": "Gepauzeerd",
    "completed": "Afgerond",
    "archived": "Gearchiveerd",
    "cancelled": "Geannuleerd",
}


def href(path: str, **values: Any) -> str:
    return text(f"{path}?{urlencode(values)}")


def page(body: str, title: str = "Trainingsplanner", *, active: str = "/planner") -> str:
    links = (
        ("/planner", "Agenda"),
        ("/planner/plans", "Trainingsplannen"),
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
        f'<nav class="tabs planner-nav" aria-label="Trainingsplanner">{nav}</nav>{body}',
        section="/summary",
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


def preferences_page(service: WorkoutManager, csrf: str, exception_id: str = "") -> str:
    profile = service.preferences()
    configured = profile["configured"]
    defaults = profile["preferences"]
    legacy = profile["legacy_routine"]
    sport_options = {
        "": "Geen voorkeur",
        **{key: SPORT_LABELS[key] for key in ("running", "cycling", "rowing")},
    }
    strength = {
        "flexible": "Flexibel",
        "preferred": "Voorkeur",
        "required": "Verplicht",
        "rest": "Verplichte rust",
    }
    daily = []
    for day, label in DAY_LABELS.items():
        rule = configured.get("weekly_days", {}).get(day, {})
        current = (
            f'<p class="muted">Eerder opgeslagen · {text(legacy[day])}</p>' if day in legacy else ""
        )
        daily.append(
            f'<section class="panel"><h2>{label}</h2>{current}'
            + control(csrf, {"weekday": day}, "weekday")
            + options("strength", "Indeling", strength, rule.get("strength", "flexible"))
            + options(
                "availability",
                "Beschikbaarheid",
                {"available": "Beschikbaar", "unavailable": "Niet beschikbaar"},
                rule.get("availability", "available"),
            )
            + options("sport", "Hoofdsport", sport_options, rule.get("sport"))
            + options(
                "alternatives",
                "Alternatieve sporten",
                {key: value for key, value in sport_options.items() if key},
                rule.get("alternatives"),
                multiple=True,
            )
            + options(
                "optional_sports",
                "Extra sporten (optioneel)",
                {key: value for key, value in sport_options.items() if key},
                rule.get("optional_sports"),
                multiple=True,
            )
            + options(
                "classification",
                "Trainingstype",
                {
                    "": "Vrij",
                    "easy": "Rustig",
                    "long": "Lange duur",
                    "tempo": "Tempo",
                    "threshold": "Drempel",
                    "interval": "Intervallen",
                    "recovery": "Herstel",
                    "race": "Wedstrijd",
                    "other": "Overig",
                },
                rule.get("classification"),
            )
            + input_field(
                "max_sessions",
                "Max. sessies",
                rule.get("max_sessions"),
                kind="number",
                attributes='min="0" max="5"',
            )
            + input_field(
                "duration_minutes",
                "Voorkeursduur (min)",
                rule.get("duration_minutes"),
                kind="number",
                attributes='min="1" max="1440"',
            )
            + options(
                "intensity",
                "Intensiteit",
                {"": "Vrij", "easy": "Rustig", "moderate": "Matig", "high": "Intensief"},
                rule.get("intensity"),
            )
            + input_field("notes", "Notitie", rule.get("notes"), attributes='maxlength="400"')
            + "<button>Dag opslaan</button></form></section>"
        )
    km = configured.get("running_distance_km") or [None, None]
    easy = configured.get("easy_time_percent") or [None, None]
    general = (
        control(csrf, {}, "preferences")
        + options("primary_sport", "Hoofdsport", sport_options, defaults.get("primary_sport"))
        + options(
            "secondary_sports",
            "Andere sporten",
            {key: value for key, value in sport_options.items() if key},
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
        + input_field(
            "max_sessions_per_day",
            "Max. sessies per dag",
            configured.get("max_sessions_per_day"),
            kind="number",
            attributes='min="1" max="5"',
        )
        + options(
            "long_run_day",
            "Lange duurloop",
            {"": "Vrij", **DAY_LABELS},
            configured.get("long_run_day"),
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
        + options(
            "mandatory_rest_days",
            "Verplichte rustdagen",
            DAY_LABELS,
            configured.get("mandatory_rest_days"),
            multiple=True,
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
        + "<button>Voorkeuren opslaan</button></form>"
    )
    exceptions = (
        table(
            ("Van", "Tot", "Afspraak", "Reden", "Actie"),
            [
                (
                    text(item["start_date"]),
                    text(item["end_date"]),
                    text(item["availability"]),
                    text(item["reason"]),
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
        control(csrf, {"id": exception["id"]} if exception else {}, "availability")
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
            {
                "unavailable": "Niet beschikbaar",
                "rest": "Rust",
                "available": "Beschikbaar",
                "modified": "Andere training",
            },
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
        + "<button>Uitzondering opslaan</button></form>"
    )
    conflicts = (
        '<p class="message">Sommige voorkeuren overlappen met een rustdag of beschikbare sessies. Controleer je weekindeling.</p>'
        if profile["conflicts"]
        else ""
    )
    return page(
        f'<div class="planner-settings"><h1>Trainingsvoorkeuren</h1>{conflicts}<section class="panel"><h2>Algemeen</h2>{general}</section>'
        f"<h2>Vaste trainingsweek</h2>{''.join(daily)}"
        f'<section class="panel" id="beschikbaarheid"><h2>Tijdelijke uitzonderingen</h2>{exceptions}{exception_form}</section></div>',
        "Trainingsvoorkeuren",
        active="/planner/preferences",
    )


def plans_page(service: WorkoutManager, query: dict[str, list[str]], csrf: str) -> str:
    identifier = query.get("id", [""])[0]
    data = strategies(service, identifier or None)
    active = data.get("active_plan", {}) or {}
    plan = data.get("plan", {})
    listing = (
        table(
            ("Plan", "Start", "Einde", "Status"),
            [
                (
                    f'<a href="{href("/planner/plans", id=item["id"])}">{text(item["name"])}</a>',
                    text(item["start_date"]),
                    text(item["end_date"]),
                    PLAN_LABELS[item["status"]],
                )
                for item in data.get("plans", [])
            ],
        )
        if data.get("plans")
        else ("" if identifier else '<p class="muted">Er zijn nog geen trainingsplannen.</p>')
    )
    form = control(csrf, {"id": identifier, "revision": plan.get("revision", "")}, "plan")
    for key, label in (
        ("name", "Naam"),
        ("start_date", "Start"),
        ("end_date", "Einde"),
        ("objective", "Doel"),
        ("focus", "Huidige focus"),
        ("notes", "Coachnotitie"),
    ):
        form += input_field(
            key,
            label,
            plan.get(key),
            kind="date" if key.endswith("date") else "text",
            attributes="required"
            if key in {"name", "start_date", "end_date"}
            else 'maxlength="400"',
        )
    if plan:
        form += options(
            "status",
            "Status",
            {
                key: PLAN_LABELS[key]
                for key in (plan["status"], *sorted(TRANSITIONS[plan["status"]]))
            },
            plan["status"],
        )
    form += "<button>Plan opslaan</button></form>"
    weekly = ""
    if plan:
        weeks = plan.get("weeks", {})
        weekly = (
            '<section class="panel"><h2>Weekdoelen</h2>'
            + (
                table(
                    ("Week vanaf", "Doel", "Afstand", "Notitie"),
                    [
                        (
                            text(day),
                            text(item.get("objective")),
                            text(item.get("running_distance_km")),
                            text(item.get("notes")),
                        )
                        for day, item in sorted(weeks.items())
                    ],
                )
                if weeks
                else ""
            )
            + control(csrf, {"id": identifier, "revision": plan["revision"]}, "plan-week")
            + input_field("week", "Maandag", kind="date", attributes="required")
            + input_field("objective", "Doel", attributes='maxlength="400"')
            + input_field("notes", "Notitie", attributes='maxlength="400"')
            + "<button>Weekdoel opslaan</button></form></section>"
        )
        if data["revisions"]:
            weekly += (
                '<details class="panel"><summary>Wijzigingen</summary>'
                + table(
                    ("Datum", "Status", "Reden"),
                    [
                        (
                            text(revision["changed"][:10]),
                            PLAN_LABELS[revision["status"]],
                            text(revision["reason"]),
                        )
                        for revision in data["revisions"]
                    ],
                )
                + "</details>"
            )
        associated = [str(identifier) for identifier in plan.get("event_ids", [])]
        primary = str(plan.get("primary_event_id") or "")
        choices = {
            str(event["event_id"]): f"{event['date']} · {event['name']}"
            for event in event_context(service, limit=30)["upcoming_events"]
        }
        for event_id in set(associated + ([primary] if primary else [])) - choices.keys():
            stored = event_context(service, event_id=int(event_id)).get("event")
            choices[event_id] = (
                f"{stored['date']} · {stored['name']}"
                if stored
                else "Garmin-evenement niet beschikbaar"
            )
        if choices:
            weekly += (
                '<section class="panel"><h2>Evenementen bij dit plan</h2>'
                + control(csrf, {"id": identifier, "revision": plan["revision"]}, "plan-events")
                + options("events", "Relevante evenementen", choices, associated, multiple=True)
                + options(
                    "primary_event", "Hoofddoel van dit plan", {"": "Geen", **choices}, primary
                )
                + "<button>Evenementen koppelen</button></form></section>"
            )
        if data["linked_workouts"]:
            weekly += (
                '<section class="panel"><h2>Workouts in dit plan</h2>'
                + table(
                    ("Datum", "Workout", "Sport"),
                    [
                        (
                            text(item["date"]),
                            f'<a href="{href("/planner/execution" if item["source"] == "garmin" else "/planner/local-workout", id=item["id"])}">{text(item["name"])}</a>',
                            SPORT_LABELS[item["sport"]],
                        )
                        for item in data["linked_workouts"]
                    ],
                )
                + "</section>"
            )
    heading = text(plan.get("name") or "Trainingsplannen")
    focus = f"<p>Actief · {text(active['name'])}</p>" if active else ""
    return page(
        f'<h1>{heading}</h1>{focus}{listing}<section class="panel"><h2>{"Plan bewerken" if plan else "Nieuw concept"}</h2>{form}</section>{weekly}',
        "Trainingsplannen",
        active="/planner/plans",
    )


def event_card(event: dict[str, Any], service: WorkoutManager) -> str:
    day = event["date"]
    rule = rule_for_day(service.preferences(day, day), local_day(day))
    conflict = '<span class="pill">Botst met beschikbaarheid</span>' if rule["blocked"] else ""
    primary = '<span class="pill">Primair in Garmin</span>' if event.get("primary") else ""
    section = [text(day)]
    if event["sport"]:
        section.append(SPORT_LABELS[event["sport"]])
    if event["distance_m"] is not None:
        section.append(distance(event["distance_m"]))
    if event["days_remaining"] >= 0:
        section.append(
            f"over {event['days_remaining']} dagen" if event["days_remaining"] else "vandaag"
        )
    target = "Doeltijd niet beschikbaar"
    if event["target_time_s"] is not None:
        target = f"Doel {duration(event['target_time_s'])}"
        if event["target_pace_s_per_km"] is not None:
            target += f" · {per_km(event['target_pace_s_per_km'])}"
        elif event["target_speed_mps"] is not None:
            target += f" · {event['target_speed_mps'] * 3.6:.1f} km/u"
    return (
        f'<article class="planner-event-detail"><h2><a href="{href("/planner/events", id=event["event_id"])}">{text(event["name"])}</a></h2>'
        f'<p class="muted">{" · ".join(section)}</p><p>{target}</p>{primary}{conflict}</article>'
    )


def events_page(service: WorkoutManager, query: dict[str, list[str]], csrf: str) -> str:
    identifier = positive_id(int(query.get("id", ["0"])[0]))
    data = event_context(service, event_id=identifier, limit=30)
    fresher = (
        "Nog niet gesynchroniseerd"
        if data["last_successful_sync"] is None
        else "Laatst gesynchroniseerd " + data["last_successful_sync"][:10]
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
        warning += f"<p>{text(event.get('location') or '')} {text(event.get('start_local_time') or '')}</p>"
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
        f'<div class="heading"><h1>Garmin-evenementen</h1>{form}</div><section class="panel"><p>{text(fresher)}</p>{warning}{cards}</section>',
        "Evenementen",
        active="/planner/events",
    )


def library_page(service: WorkoutManager, query: dict[str, list[str]]) -> str:
    sport = query.get("sport", [""])[0]
    name = query.get("name", [""])[0].strip().casefold()
    classification = query.get("classification", [""])[0].strip()
    ownership = query.get("ownership", [""])[0]
    duration_min = int(query.get("duration", [""])[0] or 0) * 60
    distance_min = float(query.get("distance", [""])[0] or 0) * 1000
    workouts = []
    if ownership != "external":
        for row in service.rows(
            "SELECT garmin_id,definition FROM workout_library WHERE state='verified' ORDER BY updated DESC LIMIT 200"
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
            workouts.append(
                (
                    f'<a href="{href("/planner/workout", id=row["garmin_id"])}">{text(workout.name)}</a>',
                    SPORT_LABELS[workout.sport_type],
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
                    f'<a href="{href("/planner/workout", id=workout["workout_id"], live=1)}">{text(workout["name"])}</a>',
                    text(SPORT_LABELS.get(workout["sport"], workout["sport"])),
                    "Extern",
                )
            )
    filters = (
        '<form class="controls" method="get" action="/planner/library">'
        + input_field("name", "Naam", name)
        + options("sport", "Sport", {"": "Alle sporten", **SPORT_LABELS}, sport)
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
    return page(
        f'<div class="heading"><h1>Workoutbibliotheek</h1><a class="button" href="/planner/builder">Workout maken</a></div><section class="panel">{filters}'
        + (
            table(("Workout", "Sport", "Beheer"), workouts[:80])
            if workouts
            else '<p class="muted">Geen workouts voor deze selectie.</p>'
        )
        + "</section>",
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
    if path in {"/planner/plan", "/planner/plan-week", "/planner/plan-events"}:
        patch: dict[str, Any]
        if path == "/planner/plan":
            patch = {
                key: field(key) or None
                for key in ("name", "start_date", "end_date", "objective", "focus", "notes")
            }
        elif path == "/planner/plan-week":
            patch = {
                "weeks": {field("week"): {"objective": field("objective"), "notes": field("notes")}}
            }
        else:
            patch = {
                "event_ids": [int(value) for value in form.get("events", ())],
                "primary_event_id": integer("primary_event"),
            }
        status = field("status") or None
        if status and status not in PLAN_LABELS:
            raise AppError("invalid_training_plan_transition")
        result = save_strategy(
            service,
            parse_model(Strategy, patch),
            identifier=field("id") or None,
            status=cast(Status | None, status),
            expected_revision=integer("revision"),
            source="website",
        )
        return f"/planner/plans?id={result['plan']['id']}"
    if path == "/planner/events-refresh":
        refresh_events(service)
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
