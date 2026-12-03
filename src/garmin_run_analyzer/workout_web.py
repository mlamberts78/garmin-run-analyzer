from __future__ import annotations

import json
from calendar import monthrange
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qs

from .config import AppError
from .planner_events import event_context
from .planner_preferences import rule_for_day
from .planner_reconciliation import reconciliation_status
from .planner_review import review_period
from .planner_web import (
    SPORT_LABELS,
    control,
    event_goal_label,
    events_page,
    handle_planner_form,
    href,
    input_field,
    library_page,
    page,
    preferences_page,
    reconciliation_page,
)
from .store import open_store
from .util import compact
from .web_components import distance, duration, per_km, table, text
from .workout_completion import compare_period
from .workout_model import Repeat, Step, StructuredWorkout, local_day, parse_model, workout_summary
from .workout_service import WorkoutManager, positive_id

CLASSIFICATIONS = {
    "easy": "Rustige duur",
    "recovery": "Herstel",
    "long": "Lange duur",
    "tempo": "Tempo",
    "threshold": "Drempel",
    "interval": "Intervallen",
    "race": "Wedstrijd",
    "other": "Overig",
}
KINDS = {
    "warmup": "Inlopen",
    "run": "Hardlopen",
    "recovery": "Herstel",
    "rest": "Rust",
    "cooldown": "Uitlopen",
}
STATES = {
    "pending": "Wacht op goedkeuring",
    "approved": "Goedgekeurd",
    "in_progress": "In uitvoering",
    "published": "Gepland in Garmin",
    "completed": "Uitgevoerd",
    "partially_completed": "Deels uitgevoerd",
    "missed": "Geen run geregistreerd",
    "unmatched": "Geen betrouwbare match",
    "cancelled": "Verwijderd uit agenda",
    "succeeded": "Geverifieerd",
    "failed": "Mislukt",
    "partial": "Deels voltooid",
    "expired": "Verlopen",
}
ACTIONS = {
    "create": "Workout publiceren",
    "create_schedule": "Workout publiceren en plannen",
    "schedule": "Inplannen",
    "reschedule": "Verplaatsen",
    "unschedule": "Uit agenda verwijderen",
    "delete": "Workout verwijderen",
    "update": "Workout bijwerken",
    "plan": "Planning publiceren",
    "replace": "Dagtraining vervangen",
}


def status_panel(summary: dict[str, Any]) -> str:
    enabled = summary.get("enabled")
    state = {
        "authenticated": "Aangemeld",
        "token_saved": "Sessie opgeslagen",
        "workout_authentication_required": "Aanmelden via de CLI",
        "workout_reauthentication_required": "Opnieuw aanmelden via de CLI",
        "workout_token_storage_unsafe": "Beveiliging van tokenopslag controleren",
        "workout_status_unavailable": "Status tijdelijk niet beschikbaar",
    }.get(summary.get("session_status", ""), "Gereed voor configuratie")
    versions = f'<p class="muted">garminconnect {text(summary.get("library_version") or "—")}</p>'
    details = (
        f"<p>{state} · {summary.get('pending_approvals', 0)} wachtend op goedkeuring · {summary.get('incomplete_operations', 0)} onvolledige acties</p>"
        f'<p class="muted">Laatste actie {text(summary.get("last_successful_operation") or "—")} · publicatie {text(summary.get("last_publication") or "—")} · agendacontrole {text(summary.get("last_calendar_verification") or "—")}</p>'
        if enabled and not summary.get("configuration_error")
        else "<p>Workoutbeheer is uitgeschakeld.</p>"
        if not enabled
        else "<p>Controleer de configuratie van workoutbeheer.</p>"
    )
    return f'<section class="panel" id="workout-management"><div class="heading"><h2>Workoutbeheer</h2><a href="/planner">Naar agenda</a></div>{details}{versions}<a href="/planner/reconcile">Garmin-agendacontrole</a> · <a href="/planner/events">Evenementensynchronisatie</a></section>'


def next_event_panel(service: WorkoutManager) -> str:
    if not service.cfg.workouts.enabled or service.cfg.workouts.error:
        return ""
    snapshot = event_context(service, limit=1)
    upcoming = snapshot["upcoming_events"]
    primary = snapshot["primary_event"]
    if not upcoming and not primary:
        return ""
    next_event = upcoming[0] if upcoming else None
    labels = []
    for label, item in (("Eerstvolgend", next_event), ("Primair in Garmin", primary)):
        if item and (
            label == "Eerstvolgend"
            or next_event is None
            or item["event_id"] != next_event["event_id"]
        ):
            display_label = (
                "Eerstvolgend · Primair in Garmin"
                if label == "Eerstvolgend" and item.get("primary")
                else label
            )
            labels.append(
                f'<p><strong>{display_label}</strong> · <a href="{href("/planner/events", id=item["event_id"])}">{text(item["name"])}</a> · {text(item["date"])}'
                f"{' · ' + distance(item['distance_m']) if item['distance_m'] is not None else ''}<br>{event_goal_label(item)}</p>"
            )
    stale = (
        '<p class="muted">Laatst opgeslagen Garmin-gegevens</p>'
        if snapshot["status"] == "stale"
        else ""
    )
    return f'<section class="panel"><h2>Evenementen</h2>{"".join(labels)}{stale}</section>'


def planned_volume(totals: dict[str, Any]) -> str:
    entries = []
    if totals["exact_distance_m"] is not None:
        entries.append(distance(totals["exact_distance_m"]))
    elif totals["estimated_distance_m"]:
        entries.append(
            "ca. "
            + "–".join(dict.fromkeys(distance(value) for value in totals["estimated_distance_m"]))
        )
    elif totals.get("calculable_distance_m") is not None:
        entries.append(f"{distance(totals['calculable_distance_m'])} deels bepaald")
    if totals["exact_duration_s"] is not None:
        entries.append(duration(totals["exact_duration_s"]))
    elif totals["estimated_duration_s"]:
        entries.append(
            "ca. "
            + "–".join(dict.fromkeys(duration(value) for value in totals["estimated_duration_s"]))
        )
    elif totals.get("calculable_duration_s") is not None:
        entries.append(f"{duration(totals['calculable_duration_s'])} deels bepaald")
    return " · ".join(entries) or "Open duur"


def target_label(step: Step) -> str:
    if step.target is None:
        return "Vrij"
    low, high = int(step.target.low), int(step.target.high)
    if step.target.type == "pace":
        return per_km(low) if low == high else f"{duration(low)}–{per_km(high)}"
    if step.target.type == "rowing_pace":
        return f"{duration(low)}–{duration(high)} /500 m"
    unit = {
        "heart_rate": "bpm",
        "power": "W",
        "cadence": "per min",
        "stroke_rate": "slagen/min",
        "speed": "km/u",
    }[step.target.type]
    return f"{low} {unit}" if low == high else f"{low}–{high} {unit}"


def workout_view(workout: StructuredWorkout) -> str:
    rows = []
    diagram = []
    summary = workout_summary(workout)
    exact = summary["exact_duration_s"]
    for index, item in enumerate(workout.steps, 1):
        steps = item.steps if isinstance(item, Repeat) else [item]
        if isinstance(item, Repeat):
            skip = " · laatste herstel vervalt" if item.skips() else ""
            rows.append((str(index), f"{item.repetitions}× herhalen{skip}", "—", "—"))
        seconds = sum(step.duration.value or 0 for step in steps)
        if isinstance(item, Repeat):
            seconds *= item.repetitions
            if item.skips():
                seconds -= steps[-1].duration.value or 0
        if exact:
            diagram.append(
                f'<meter class="step-{steps[0].kind}" min="0" max="{exact}" value="{seconds}" aria-label="Stap {index} · {duration(seconds)}"></meter>'
            )
        for item_index, step in enumerate(steps, 1):
            step_number = f"{index}.{item_index}" if isinstance(item, Repeat) else str(index)
            unit = step.duration.type
            value = (
                duration(step.duration.value)
                if unit == "time"
                else distance(step.duration.value)
                if unit == "distance"
                else "Lap-knop"
            )
            kind = SPORT_LABELS[workout.sport_type] if step.kind == "run" else KINDS[step.kind]
            rows.append((step_number, kind, value, target_label(step)))
    notes = "".join(
        f'<p class="workout-text">{text(value)}</p>'
        for value in (workout.description, workout.purpose, workout.notes)
        if value
    )
    bars = (
        f'<div class="workout-diagram" aria-label="Duur per geplande stap">{"".join(diagram)}</div>'
        if diagram
        else ""
    )
    return f'<section class="panel"><div class="heading"><h2>{text(workout.name)}</h2><span class="pill">{CLASSIFICATIONS[workout.classification]}</span></div>{notes}<p class="insight">{planned_volume(summary)}</p>{bars}{table(("Stap", "Inspanning", "Duur of afstand", "Doel"), rows)}</section>'


def comparisons(entries: list[dict[str, Any]], *, activity_id: int | None = None) -> str:
    rows = []
    for entry in entries:
        ident = entry["activity_id"]
        if activity_id is not None and ident != activity_id:
            continue
        label = {
            "manual": "Handmatig gekoppeld",
            "explicit_garmin": "Garmin-koppeling",
            "inferred_name_and_steps": "Afgeleid uit naam en stappen",
        }.get(entry.get("match") or "", "")
        destination = (
            f'<a href="{href("/planner/execution", id=entry["occurrence_id"])}">{label or "Koppeling bekijken"}</a>'
            if entry["status"] != "cancelled"
            else "—"
        )
        rows.append(
            (
                text(entry["date"]),
                f'<a href="{href("/planner/workout", id=entry["workout_id"])}">{text(entry["name"])}</a>',
                STATES[entry["status"]],
                planned_volume(entry["planned"]),
                f"{distance(entry['actual_distance_m'])} · {duration(entry['actual_duration_s'])}"
                if ident
                else "—",
                destination,
            )
        )
    if not rows:
        return ""
    return (
        '<details class="panel"><summary>Gepland en uitgevoerd</summary>'
        + table(
            ("Datum", "Workout", "Status", "Gepland", "Uitgevoerd", "Koppeling"),
            rows,
        )
        + "</details>"
    )


def calendar_html(
    service: WorkoutManager,
    selected: date,
    period: str,
    csrf: str,
    live: bool,
) -> str:
    if period not in {"week", "month"}:
        raise AppError("invalid_workout_calendar_range")
    start = (
        selected - timedelta(days=selected.weekday())
        if period == "week"
        else selected.replace(day=1)
    )
    days = 7 if period == "week" else monthrange(start.year, start.month)[1]
    end = start + timedelta(days=days - 1)
    report = review_period(service, start, end, activity_limit=None)
    entries = report["workouts"]
    local_workouts = report["local_workouts"]
    activities = report["actual"]["recent_activities"]
    linked_ids = {
        item["activity_id"]
        for item in [*entries, *local_workouts]
        if item["activity_id"] is not None
    }
    period_ids = {item["activity_id"] for item in activities}
    run_ids = {item["activity_id"] for item in activities if item["sport"] == "running"}
    activity_ids = linked_ids | period_ids
    analysis_ids: set[int] = set()
    if activity_ids and (service.cfg.data / "analyzer.sqlite3").is_file():
        with open_store(service.cfg.data) as store:
            analysis_ids = store.activity_analysis_ids(activity_ids)
            run_ids.update(
                activity_id
                for activity_id in linked_ids - period_ids
                if store.run_state(activity_id) is not None
            )

    def completion_link(activity_id: int, label: str) -> str:
        path = f"/{'runs' if activity_id in run_ids else 'activities'}/{activity_id}"
        link = f'<a href="{path}">{label}</a>'
        if activity_id in analysis_ids:
            link += f' · <a href="{path}#chatgpt-analysis">ChatGPT-analyse</a>'
        return link

    preferences = service.preferences(start.isoformat(), end.isoformat())
    events = event_context(service, limit=30)
    observation = reconciliation_status(service, include_calendar=True)
    external = [
        item
        for item in observation.get("calendar", ())
        if not item["managed"] and start.isoformat() <= item["date"] <= end.isoformat()
    ]
    notice = ""
    if live:
        try:
            external = [
                item
                for item in service.scheduled(start.isoformat(), end.isoformat())["workouts"]
                if not item["managed"]
            ]
        except AppError as exc:
            notice = f'<p class="message">{text(exc.code)}</p>'
    requests = (
        service.rows(
            """
        SELECT id, operation, body, state, source FROM workout_requests
        WHERE (state IN ('pending','approved') AND expires>?) OR state IN ('partial','in_progress')
        ORDER BY created DESC LIMIT 25""",
            service.now(),
        )
        if service.cfg.workouts.enabled
        else []
    )
    local_days = (
        {
            entry["date"]: entry
            for entry in service.local_plan_days(start.isoformat(), end.isoformat())
        }
        if service.cfg.workouts.enabled
        else {}
    )
    card_items: dict[str, list[str]] = {}
    discrepancies = {item["occurrence_id"]: item for item in observation.get("discrepancies", ())}
    scheduled_sports: dict[str, set[str]] = {}
    for entry in entries:
        if entry["status"] == "cancelled":
            continue
        day = entry["date"]
        classification = entry["classification"]
        scheduled_sports.setdefault(day, set()).add(entry["sport"])
        status = (
            "Gepland · Garmin controleren"
            if entry["occurrence_id"] in discrepancies and entry["status"] == "published"
            else STATES[entry["status"]]
        )
        action = (
            f"<small>{completion_link(entry['activity_id'], 'Activiteit bekijken')}</small>"
            if entry["activity_id"] is not None
            else ""
        )
        details = href(
            "/planner/workout",
            id=entry["workout_id"],
            occurrence=entry["occurrence_id"],
            date=selected,
            period=period,
        )
        card_items.setdefault(day, []).append(
            f'<li class="workout-entry workout-{classification}"><a href="{details}">{text(entry["name"])}</a>'
            f"<small>{SPORT_LABELS[entry['sport']]} · {CLASSIFICATIONS[classification]} · {status}</small><small>{planned_volume(entry['planned'])}</small>{action}</li>"
        )
    for item in local_workouts:
        if item["state"] == "unselected":
            continue
        workout = StructuredWorkout.model_validate(item["workout"])
        if item["state"] == "planned":
            scheduled_sports.setdefault(item["day"], set()).add(workout.sport_type)
        marker = (
            "Keuze"
            if item["state"] == "choice"
            else "Optioneel · Alleen lokaal"
            if item["role"] == "optional"
            else "Alleen lokaal"
        )
        action = ""
        if item["activity_id"] is not None:
            marker += " · Uitgevoerd"
            action = f"<small>{completion_link(item['activity_id'], 'Activiteit bekijken')}</small>"
        details = href("/planner/local-workout", id=item["id"], date=selected, period=period)
        card_items.setdefault(item["day"], []).append(
            f'<li class="workout-entry"><a href="{details}">{text(workout.name)}</a>'
            f"<small>{SPORT_LABELS[workout.sport_type]} · {marker}</small><small>{planned_volume(workout_summary(workout))}</small>{action}</li>"
        )
    for event in events["upcoming_events"]:
        card_items.setdefault(event["date"], []).append(
            f'<li class="workout-entry planner-event"><a href="{href("/planner/events", id=event["event_id"])}">{text(event["name"])}</a>'
            f"<small>{'Primair Garmin-evenement' if event.get('primary') else 'Garmin-evenement'}</small></li>"
        )
    for activity in activities:
        if activity["activity_id"] not in linked_ids:
            link = completion_link(activity["activity_id"], SPORT_LABELS[activity["sport"]])
            card_items.setdefault(activity["started_at"][:10], []).append(
                f'<li class="workout-entry">{link}<small>Uitgevoerd · Geen gekoppelde workout</small></li>'
            )
    for entry in external:
        difference = discrepancies.get(entry["occurrence_id"], {}).get("kind")
        label = (
            "Verplaatst in Garmin" if difference == "moved_externally" else "Externe Garmin-workout"
        )
        card_items.setdefault(entry["date"], []).append(
            f'<li class="workout-entry"><strong>{text(entry["name"] or "Garmin-workout")}</strong><small>{label}</small></li>'
        )
    pending = []
    for request in requests:
        body = json.loads(request["body"])
        name = (
            body.get("name")
            or (body.get("workout") or {}).get("name")
            or ACTIONS[request["operation"]]
        )
        label = f'<a href="{href("/planner/request", id=request["id"])}">{text(name)}</a>'
        pending.append(
            (
                label,
                ACTIONS[request["operation"]],
                STATES[request["state"]],
                text(request["source"]),
            )
        )
        planned = body.get("entries") if request["operation"] == "plan" else [body]
        if request["state"] in {"approved", "pending"}:
            for item in planned:
                if day := item.get("date"):
                    card_items.setdefault(day, []).append(
                        f'<li class="workout-entry"><a href="{href("/planner/request", id=request["id"])}">{text((item.get("workout") or {}).get("name") or name)}</a><small>{STATES[request["state"]]}</small></li>'
                    )
    active_days = []
    today = service.today()
    for index in range(days):
        day = start + timedelta(days=index)
        key = day.isoformat()
        weekday = ("Ma", "Di", "Wo", "Do", "Vr", "Za", "Zo")[day.weekday()]
        local = local_days.get(key)
        rule = rule_for_day(preferences, day)
        local_card = ""
        if local:
            label = (
                ("Verplichte rustdag" if rule["reason"] == "rest" else "Geplande rustdag")
                if local["activity"] == "rest"
                else text(local["activity"])
            )
            local_card = (
                f'<li class="workout-entry"><a href="{href("/planner/request", id=local["operation_id"])}">{label}</a>'
                "<small>Alleen in de trainingsplanner</small></li>"
            )
        if rule["blocked"] and not (local and local["activity"] == "rest"):
            label = {
                "rest": "Verplichte rustdag",
                "unavailable": "Verhinderd",
                "session_limit": "Geen sessies beschikbaar",
                "conflicting_exceptions": "Beschikbaarheid controleren",
            }[rule["reason"]]
            local_card += f'<li class="workout-entry planner-rest"><strong>{label}</strong></li>'
        if not rule["blocked"] and not card_items.get(key) and (main_sport := rule.get("sport")):
            choices = [main_sport, *rule.get("alternatives", [])]
            label = " of ".join(SPORT_LABELS[sport] for sport in choices)
            status = "Verplicht" if rule.get("strength") == "required" else "Voorkeur"
            local_card += (
                f'<li class="workout-entry"><strong>{label}</strong><small>{status}</small></li>'
            )
        available_optional = [
            sport
            for sport in rule.get("optional_sports", ())
            if sport not in scheduled_sports.get(key, ())
        ]
        if not rule["blocked"] and available_optional:
            label = " / ".join(SPORT_LABELS[sport] for sport in available_optional)
            local_card += f'<li class="workout-entry"><small>Optioneel · {label}</small></li>'
        content = "".join(card_items.get(key, ())) + local_card
        classes = "planner-day" + (" planner-today" if day == today else "")
        classes += "" if content else " planner-empty"
        heading = (
            f'<time datetime="{key}" aria-current="date">{weekday} {day.day}</time> '
            '<span class="today-badge">Vandaag</span>'
            if day == today
            else f'<time datetime="{key}">{weekday} {day.day}</time>'
        )
        active_days.append(
            f'<section class="{classes}"><h3>{heading}</h3><ul>{content}</ul></section>'
        )
    if period == "month":
        active_days[:0] = ['<div class="planner-skip" aria-hidden="true"></div>'] * start.weekday()
    prev, following = start - timedelta(days=1), end + timedelta(days=1)
    controls = f'''<div class="planner-toolbar"><nav class="tabs" aria-label="Agendaweergave">
<a href="{href("/planner", date=selected, period="week")}"{" aria-current=page" if period == "week" else ""}>Week</a>
<a href="{href("/planner", date=selected, period="month")}"{" aria-current=page" if period == "month" else ""}>Maand</a></nav>
<nav class="tabs" aria-label="Agendaperiode"><a href="{href("/planner", date=prev, period=period)}">Vorige</a>
<a href="{href("/planner", period=period)}">Vandaag</a>
<a href="{href("/planner", date=following, period=period)}">Volgende</a></nav>
<a class="button secondary" href="{href("/planner", date=selected, period=period, live=1)}">Garmin-agenda ophalen</a></div>'''
    volume = period_progress(report)
    waiting = (
        table(("Workout of plan", "Actie", "Status", "Bron"), pending)
        if pending
        else '<p class="muted">Geen openstaande verzoeken.</p>'
    )
    next_event = next(iter(events["upcoming_events"]), None)
    event_link = (
        f'<p>Volgend evenement · <a href="{href("/planner/events", id=next_event["event_id"])}">{text(next_event["name"])}</a> over {next_event["days_remaining"]} dagen.</p>'
        if next_event
        else ""
    )
    if observation.get("discrepancies"):
        notice += '<p class="message">De Garmin-agenda wijkt af van de planning. <a href="/planner/reconcile">Bekijk de verschillen</a>.</p>'
    week_label = f"Week {start.isocalendar().week} · " if period == "week" else ""
    return page(f"""<div class="heading"><div><h1>Agenda</h1><p class="muted">{week_label}{start:%d-%m-%Y} t/m {end:%d-%m-%Y}</p></div>
<a class="button" href="/planner/builder">Workout maken</a></div>{controls}{notice}
<section class="panel" aria-label="Agenda">{event_link}<div class="planner-calendar">{"".join(active_days)}</div></section>{volume}{comparisons(entries)}
<details class="panel"><summary>Publicatie en verzoeken</summary>{waiting}</details>""")


def period_progress(report: dict[str, Any]) -> str:
    def amount(value: dict[str, Any], formatter) -> str:
        if value["quality"] in {"empty", "unavailable"}:
            return "—"
        if value["quality"] == "partial":
            return f"{formatter(value['known_or_estimated_parts'])} (deels bepaald)"
        if value["quality"] == "estimated":
            return f"ca. {formatter(value['value'])}"
        return formatter(value["value"])

    planned, actual, rows = report["planned"], report["actual"], []
    for sport in ("running", "cycling", "rowing"):
        prediction = planned["committed"]["by_sport"].get(sport)
        recorded = actual["by_sport"].get(sport)
        optional = planned["optional"]["by_sport"].get(sport)
        if prediction or recorded or optional:
            rows.append(
                (
                    SPORT_LABELS[sport],
                    str(prediction["sessions"]) if prediction else "—",
                    str(recorded["sessions"]) if recorded else "—",
                    amount(prediction["distance_m"], distance) if prediction else "—",
                    distance(recorded["distance_m"]["recorded_sum"]) if recorded else "—",
                    amount(prediction["duration_s"], duration) if prediction else "—",
                    duration(recorded["duration_s"]["recorded_sum"]) if recorded else "—",
                    amount(optional["duration_s"], duration) if optional else "—",
                )
            )
    if not rows:
        return '<section class="panel"><h2>Trainingsoverzicht</h2><p class="muted">Er is nog geen berekenbare training voor deze periode.</p></section>'
    total = actual.get("total_duration_s") or {}
    total_text = f"<p>Totale duur · gepland {amount(planned['committed']['total_duration_s'], duration)} · uitgevoerd {duration(total.get('recorded_sum'))}</p>"
    intensities = []
    for sport, item in planned["committed"]["by_sport"].items():
        times = item["planned_intensity_s"]
        missing = item["intensity_unresolved_steps"]
        intensity_text = f"{duration(times['easy'])} rustig · {duration(times['moderate'])} matig · {duration(times['high'])} intensief · {duration(times['unclassified'])} oningedeeld"
        intensities.append((SPORT_LABELS[sport], intensity_text, str(missing) if missing else "—"))
    intensity_html = (
        "<h3>Geplande intensiteit</h3>"
        + table(("Sport", "Tijd per intensiteit", "Stappen met onbekende duur"), intensities)
        if intensities
        else ""
    )
    return (
        '<section class="panel"><h2>Trainingsoverzicht</h2>'
        + total_text
        + table(
            (
                "Sport",
                "Geplande sessies",
                "Uitgevoerd",
                "Geplande afstand",
                "Afstand uitgevoerd",
                "Geplande duur",
                "Duur uitgevoerd",
                "Optioneel",
            ),
            rows,
        )
        + intensity_html
        + "</section>"
    )


def request_html(service: WorkoutManager, identifier: str, csrf: str) -> str:
    item = service.inspect_request(identifier)
    body = item["body"]
    action = item["operation"]
    state = item["state"]
    preview = body.get("workout")
    workout = workout_view(parse_model(StructuredWorkout, preview)) if preview else ""
    if action == "plan":
        workouts = [
            workout_view(parse_model(StructuredWorkout, entry["workout"]))
            for entry in body["entries"]
        ]
        workout = "".join(
            f"<h3>{text(entry['date'])}</h3>{view}"
            for entry, view in zip(body["entries"], workouts, strict=True)
        )
        if body.get("weeks"):
            totals = [
                (
                    text(week),
                    str(values["workouts"]),
                    distance(values["known_distance_m"] or None),
                    duration(values["known_duration_s"] or None),
                )
                for week, values in body["weeks"].items()
            ]
            workout = (
                table(("Week vanaf", "Workouts", "Bekende afstand", "Bekende tijd"), totals)
                + workout
            )
        if body.get("rest_days"):
            workout += f"<p>Rustdagen {text(', '.join(body['rest_days']))}</p>"
        if body.get("other_sessions"):
            workout += table(
                ("Datum", "Training in de planner", "Notitie"),
                [
                    (text(session["date"]), text(session["activity"]), text(session["notes"]))
                    for session in body["other_sessions"]
                ],
            )
    date_text = (
        f"<p>{text(body.get('original_date') or '')} → {text(body['date'])}</p>"
        if body.get("date")
        else ""
    )
    advice = body.get("advice", {})
    if advice.get("calendar_entries"):
        date_text += "<p class='muted'>Garmin bevat al een vermelding op een of meer gekozen dagen. De planner controleert de agenda opnieuw bij uitvoering.</p>"
        date_text += table(
            ("Datum", "Garmin-agenda"),
            [
                (text(entry["date"]), text(entry["name"] or "Workout"))
                for entry in advice["calendar_entries"]
            ],
        )
    if advice.get("duplicate_candidates"):
        date_text += '<p class="muted">Identieke Garmin-definitie beschikbaar. De publicatie hergebruikt de definitie als verificatie slaagt.</p>'
    if advice.get("warnings"):
        date_text += '<p class="muted">De agendacontrole in het voorbeeld leverde geen actuele gegevens op.</p>'
    actions = ""
    if state == "pending":
        confirm = service.confirmation(item)
        actions = control(csrf, {"id": identifier}, "approve")
        if confirm == "approve":
            actions += '<input type="hidden" name="confirm" value="approve">'
        else:
            actions += f'<label>Typ {text(confirm)} <input name="confirm" maxlength="32" required autocomplete="off"></label>'
        actions += '<button type="submit">Deze aanvraag goedkeuren</button></form>'
        if preview and action in {"create", "create_schedule"}:
            actions += (
                f'<a href="{href("/planner/builder", draft=identifier)}">Concept aanpassen</a>'
            )
    if state == "approved":
        actions = (
            control(csrf, {"id": identifier}, "publish")
            + '<button type="submit">Uitvoeren in Garmin Connect</button></form>'
        )
        if item["source"] == "mcp":
            actions += '<p class="muted">Je kunt ook terug naar ChatGPT en vragen om deze goedgekeurde aanvraag uit te voeren.</p>'
    if state == "in_progress" and action == "plan":
        actions = (
            control(csrf, {"id": identifier}, "continue")
            + "<button>Volgende groep publiceren</button></form>"
        )
    if (
        state == "partial"
        and action == "replace"
        and item["source"] == "mcp"
        and not (item["result"] or {}).get("replacement_retry_id")
    ):
        actions = (
            control(csrf, {"id": identifier}, "replacement-retry")
            + "<button>Vervanging opnieuw controleren</button></form>"
        )
    result = ""
    if item["result"]:
        outcome = item["result"]
        result_rows = []
        for entry in outcome.get("entries", [outcome]):
            creation = {
                "created": "Aangemaakt",
                "reused": "Hergebruikt",
                "reconciled": "Teruggevonden",
                "unverified": "Onbevestigd",
            }.get(entry.get("creation", ""), "—")
            scheduling = {
                "scheduled": "Gepland",
                "already_present": "Al aanwezig",
                "present_ownership_unconfirmed": "Aanwezig, eigendom onbekend",
                "publication_uncertain": "Onbevestigd",
            }.get(entry.get("scheduling", ""), "—")
            result_rows.append(
                (
                    text(entry.get("date") or "—"),
                    text(entry.get("name") or "—"),
                    text(STATES.get(entry.get("status"), entry.get("status"))),
                    text(entry.get("workout_id") or "—"),
                    creation,
                    scheduling,
                    text(entry.get("error") or "—"),
                )
            )
        result = table(
            ("Datum", "Workout", "Resultaat", "Garmin-ID", "Definitie", "Agenda", "Detail"),
            result_rows,
        )
        result += '<p class="muted">Synchronisatie met het horloge is onbekend.</p>'
        if action == "plan" and state in {"partial", "failed"}:
            result += (
                control(csrf, {"id": identifier}, "retry")
                + "<button>Alleen mislukte onderdelen opnieuw beoordelen</button></form>"
            )
    label = body.get("name") or (preview or {}).get("name") or ACTIONS[action]
    return page(
        f'<div class="heading"><div><h1>{text(label)}</h1><p>{ACTIONS[action]} · {STATES.get(state, state)}</p></div><a href="/planner">Naar agenda</a></div>{date_text}{workout}<section class="panel" id="approval">{actions}{result}</section>'
    )


def removal_form(csrf: str, identifier: int | str, day: str, query: dict[str, list[str]]) -> str:
    return (
        control(
            csrf,
            {
                "id": identifier,
                "date": day,
                "view_date": query.get("date", [day])[0],
                "period": query.get("period", ["week"])[0],
            },
            "remove-occurrence",
        )
        + '<button class="secondary" data-confirm="Deze workout uit de agenda verwijderen?">Verwijderen uit agenda</button></form>'
    )


def workout_html(
    service: WorkoutManager, ident: int, csrf: str, query: dict[str, list[str]]
) -> str:
    row = service.owned(ident)
    workout = parse_model(StructuredWorkout, json.loads(row["definition"]))
    actions = (
        control(csrf, {"operation": "schedule", "workout_id": ident}, "change")
        + '<label>Datum <input type="date" name="date" required></label><button>Inplannen</button></form>'
        + f'<a href="{href("/planner/builder", duplicate=ident)}">Dupliceren</a> · <a href="{href("/planner/builder", edit=ident)}">Bewerken</a>'
        + control(csrf, {"operation": "delete", "workout_id": ident}, "change")
        + '<button class="secondary">Verwijdering beoordelen</button></form>'
    )
    requests = service.rows(
        """
        SELECT id,operation,state,source FROM workout_requests
        WHERE json_extract(result,'$.workout_id')=? OR json_extract(body,'$.workout_id')=?
           OR EXISTS (SELECT 1 FROM json_each(result,'$.entries') WHERE json_extract(value,'$.workout_id')=?)
        ORDER BY created DESC LIMIT 20""",
        ident,
        ident,
        ident,
    )
    audit = [
        (
            f'<a href="{href("/planner/request", id=item["id"])}">{ACTIONS[item["operation"]]}</a>',
            STATES.get(item["state"], item["state"]),
            text(item["source"]),
        )
        for item in requests
    ]
    occurrences = []
    linked: list[dict[str, Any]] = []
    selected_occurrence = query.get("occurrence", [""])[0]
    with open_store(service.cfg.data) as store:
        scheduled = store.db.execute(
            """SELECT id,day,state FROM workout_occurrences WHERE workout_id=?
               ORDER BY (id=?) DESC,day DESC LIMIT 30""",
            (ident, selected_occurrence),
        )
        for entry in scheduled:
            day = date.fromisoformat(entry["day"])
            comparison = next(
                item
                for item in compare_period(store, service.zone, day, day, service.clock())
                if item["occurrence_id"] == entry["id"]
            )
            linked.append(comparison)
            item_actions = ""
            if entry["state"] == "published":
                item_actions = (
                    control(
                        csrf, {"operation": "reschedule", "occurrence_id": entry["id"]}, "change"
                    )
                    + '<label>Nieuwe datum <input type="date" name="date" required></label><button class="secondary">Verplaatsen</button></form>'
                )
                if comparison["activity_id"] is None and (
                    not selected_occurrence or selected_occurrence == str(entry["id"])
                ):
                    item_actions += removal_form(csrf, entry["id"], entry["day"], query)
            occurrences.append((text(entry["day"]), STATES[comparison["status"]], item_actions))
    return page(
        f'<div class="heading"><h1>{text(workout.name)}</h1><a href="/planner">Naar agenda</a></div>{workout_view(workout)}'
        f'<section class="panel"><h2>Garmin-workout {ident}</h2><p>Definitie geverifieerd bij publicatie.</p>{actions}</section>'
        f'<section class="panel"><h2>Agendavermeldingen</h2>{table(("Datum", "Status", "Acties"), occurrences)}</section>'
        f'{comparisons(linked)}<details class="panel"><summary>Actiegeschiedenis</summary>{table(("Actie", "Status", "Bron"), audit)}</details>'
    )


PRESETS = {
    "easy": ("Rustige duurloop", "easy"),
    "recovery": ("Herstelloop", "recovery"),
    "long": ("Lange duurloop", "long"),
    "threshold": ("Drempelblokken", "threshold"),
    "vo2max": ("VO₂max-intervallen", "interval"),
    "distance_intervals": ("Afstandsintervallen", "interval"),
    "strides": ("Strides", "interval"),
    "progression": ("Progressieve duurloop", "tempo"),
}


def workout_preset(key: str) -> dict[str, Any]:
    if key not in PRESETS:
        raise AppError("unknown_workout_template")
    name, classification = PRESETS[key]

    def step(kind: str, amount: int, unit: str = "time") -> dict[str, Any]:
        return {"kind": kind, "duration": {"type": unit, "value": amount}}

    if key in {"easy", "recovery", "long"}:
        steps = [step("run", {"easy": 10000, "recovery": 5000, "long": 18000}[key], "distance")]
    elif key == "progression":
        steps = [step("run", amount, "distance") for amount in (5000, 5000, 3000)] + [
            step("cooldown", 2000, "distance")
        ]
    else:
        count, load, unit, recovery = {
            "threshold": (3, 360, "time", 180),
            "vo2max": (5, 240, "time", 120),
            "distance_intervals": (10, 400, "distance", 90),
            "strides": (8, 15, "time", 60),
        }[key]
        steps = [
            step("warmup", 1200 if key == "strides" else 900),
            {
                "kind": "repeat",
                "repetitions": count,
                "skip_last_recovery": True,
                "steps": [step("run", load, unit), step("recovery", recovery)],
            },
            step("cooldown", 900 if key == "vo2max" else 600),
        ]
    return {"name": name, "classification": classification, "steps": steps}


def builder(
    config: WorkoutManager,
    query: dict[str, list[str]],
    csrf: str,
    *,
    error: str = "",
    definition=None,
) -> str:
    workout_id = positive_id(int(query.get("edit", query.get("duplicate", ["0"]))[0]))
    if definition is None and workout_id:
        definition = json.loads(config.owned(workout_id)["definition"])
    if definition is None and (draft := query.get("draft", [""])[0]):
        data = config.inspect_request(draft)["body"]
        definition = {**(data.get("workout") or {}), "scheduled_date": data.get("date")}
    if definition is None and (preset := query.get("template", [""])[0]):
        definition = workout_preset(preset)
    definition = definition or {}
    edit = workout_id if "edit" in query else None
    classes = "".join(
        f'<option value="{key}">{name}</option>' for key, name in CLASSIFICATIONS.items()
    )
    phases = "".join(f'<option value="{key}">{name}</option>' for key, name in KINDS.items())
    error_html = f'<p class="message" role="alert">{text(error)}</p>' if error else ""
    data = text(compact(definition))
    presets = ""
    if not edit and not definition:
        links = "".join(
            f'<a href="{href("/planner/builder", template=key)}">{label}</a>'
            for key, (label, _) in PRESETS.items()
        )
        presets = f'<details class="panel"><summary>Start met een sjabloon</summary><nav class="tabs">{links}</nav></details>'
    content = f'''<div class="heading"><h1>{"Workout bewerken" if edit else "Workout maken"}</h1><a href="/planner">Naar agenda</a></div>{presets}{error_html}
<noscript><p>Schakel JavaScript in om de workoutstappen te bewerken.</p></noscript>
<form class="panel workout-builder" method="post" action="/planner/preview" data-workout-builder="{data}">
<input type="hidden" name="csrf" value="{text(csrf)}"><input type="hidden" name="workout" value="">
<input type="hidden" name="edit" value="{edit or ""}">
<div class="builder-meta"><label>Naam <input data-field="name" required maxlength="80"></label>
<label>Sport <select data-field="sport_type"{" disabled" if edit else ""}><option value="running">Hardlopen</option><option value="cycling">Fietsen</option><option value="rowing">Roeien</option></select></label>
<label>Omgeving <select data-field="activity_type"><option value="">Vrij</option><option value="outdoor">Buiten</option><option value="indoor">Binnen</option><option value="treadmill">Loopband</option><option value="virtual">Virtueel</option><option value="trail">Trail</option></select></label>
<label>Type <select data-field="classification">{classes}</select></label>
{"" if edit else '<label>Agendadatum <input type="date" data-field="scheduled_date"></label>'}
<label>Beschrijving <textarea data-field="description" maxlength="700" rows="2"></textarea></label>
<label>Trainingsdoel <input data-field="purpose" maxlength="200"></label>
<label>Privénotitie <textarea data-field="notes" maxlength="500" rows="2"></textarea></label></div>
<div class="heading"><h2>Stappen</h2><div class="controls"><button type="button" data-add-step>Stap toevoegen</button>
<button type="button" class="secondary" data-add-repeat>Herhaalblok toevoegen</button></div></div>
<div class="builder-steps" data-steps></div><p class="muted">Tijd in seconden, afstand in meters, fietssnelheid in km/u en roeitempo per 500 meter. Roeitrainingen blijven in deze planner.</p>
<button type="submit">Voorbeeld bekijken</button>
<template data-step-template><fieldset class="builder-step"><legend>Stap</legend>
<label>Inspanning <select data-step-kind>{phases}</select></label>
<label>Geplande intensiteit <select data-step-intensity><option value="">Afleiden</option><option value="easy">Rustig</option><option value="moderate">Matig</option><option value="high">Intensief</option><option value="unclassified">Onbekend</option></select></label>
<label>Duurtype <select data-duration-type><option value="time">Seconden</option><option value="distance">Meters</option><option value="lap_button">Lap-knop</option></select></label>
<label>Waarde <input type="number" step="1" min="1" data-duration-value required></label>
<label>Doel <select data-target-type><option value="">Vrij</option><option value="pace">Tempo /km</option><option value="heart_rate">Hartslag</option><option value="power">Vermogen</option><option value="cadence">Cadans</option><option value="speed">Snelheid</option><option value="rowing_pace">Tempo /500 m</option><option value="stroke_rate">Slagfrequentie</option></select></label>
<label>Ondergrens <input data-target-low></label><label>Bovengrens <input data-target-high></label>
<div class="controls"><button type="button" class="secondary" data-up>Omhoog</button><button type="button" class="secondary" data-down>Omlaag</button><button type="button" class="secondary" data-remove>Verwijderen</button></div></fieldset></template>
<template data-repeat-template><fieldset class="builder-repeat"><legend>Herhaalblok</legend><div class="controls">
<label>Herhalingen <input type="number" min="2" max="40" required data-count value="3"></label>
<label><input type="checkbox" data-skip checked> Laatste herstel overslaan</label></div><div class="builder-steps" data-repeat-steps></div>
<div class="controls"><button type="button" data-add-child>Stap in blok toevoegen</button><button type="button" class="secondary" data-up>Omhoog</button><button type="button" class="secondary" data-down>Omlaag</button><button type="button" class="secondary" data-remove>Blok verwijderen</button></div></fieldset></template>
</form>'''
    return page(content)


def execution_target(step: Step, average: float | None) -> str:
    if average is None or step.target is None:
        return "—"
    target_type = step.target.type
    if target_type == "pace":
        return per_km(average)
    if target_type == "rowing_pace":
        return f"{duration(average)} /500 m"
    unit = {
        "heart_rate": "bpm",
        "power": "W",
        "cadence": "/min",
        "stroke_rate": "slagen/min",
        "speed": "km/u",
    }[target_type]
    return f"{round(average, 1):g} {unit}"


def execution_page(service: WorkoutManager, occurrence_id: int | str, csrf: str) -> str:
    item = service.execution(occurrence_id)
    execution = item["execution"]
    candidate_ids = item["candidate_activity_ids"]
    candidates = (
        f'<p class="muted">Mogelijke activiteiten · {text(", ".join(str(value) for value in candidate_ids))}</p>'
        if candidate_ids
        else ""
    )
    form = (
        control(csrf, {"occurrence_id": occurrence_id}, "association")
        + input_field(
            "activity_id",
            "Activiteit-ID",
            item["activity_id"],
            kind="number",
            attributes='min="1" required',
        )
        + input_field("reason", "Toelichting", attributes='maxlength="400"')
        + '<label><input name="substitution" type="checkbox" value="1"> Bewuste vervanging door een andere sport</label><button>Koppeling opslaan</button></form>'
    )
    if item["activity_id"] is not None:
        form += (
            control(csrf, {"occurrence_id": occurrence_id}, "association")
            + '<button class="secondary">Koppeling verwijderen</button></form>'
        )
    rows = []
    for step in execution["steps"]:
        planned = Step.model_validate(step["planned"])
        amount = (
            duration(planned.duration.value)
            if planned.duration.type == "time"
            else distance(planned.duration.value)
            if planned.duration.type == "distance"
            else "Lap-knop"
        )
        rows.append(
            (
                KINDS[step["kind"]],
                amount,
                f"{duration(step.get('actual_duration_s'))} · {distance(step.get('actual_distance_m'))}",
                target_label(planned),
                execution_target(planned, step.get("actual_target_value")),
                "Binnen bereik"
                if step.get("target_achieved_by_average") is True
                else "Buiten bereik"
                if step.get("target_achieved_by_average") is False
                else "—",
                text(
                    step.get("recovery_heart_rate_drop_bpm")
                    if step.get("recovery_heart_rate_drop_bpm") is not None
                    else "—"
                ),
            )
        )
    summary = (
        table(
            ("Stap", "Gepland", "Gemeten", "Doel", "Gemiddelde", "Beoordeling", "HF-daling (bpm)"),
            rows,
        )
        if rows
        else "<p>Onvoldoende gegevens om de uitgevoerde stappen betrouwbaar te vergelijken.</p>"
    )
    return page(
        f'<h1>{text(item["name"])}</h1><section class="panel"><h2>Uitvoering</h2>{candidates}{form}<p>{execution["matched_work_intervals"]} van {execution["planned_work_intervals"]} werkblokken gekoppeld.</p>{summary}</section>',
        "Workoutuitvoering",
    )


def handle_get(service: WorkoutManager, path: str, raw_query: str, csrf: str) -> str:
    if not service.cfg.workouts.enabled or service.cfg.workouts.error:
        return page(f"<h1>Agenda</h1>{status_panel(service.status())}")
    query = parse_qs(raw_query, max_num_fields=12)
    if path == "/planner/preferences":
        return preferences_page(service, csrf, query.get("exception", [""])[0])
    if path == "/planner/events":
        return events_page(service, query, csrf)
    if path == "/planner/reconcile":
        return reconciliation_page(service, csrf)
    if path == "/planner/library" or path == "/planner" and query.get("library") == ["1"]:
        return library_page(service, query | {"live": ["1"]} if path == "/planner" else query)
    if path == "/planner/execution":
        identifier = query.get("id", ["0"])[0]
        return execution_page(
            service, identifier if len(identifier) == 32 else int(identifier), csrf
        )
    if path == "/planner/local-workout":
        local_rows = service.rows(
            """SELECT s.id,s.day,s.definition,s.state,a.activity_id
               FROM local_training_sessions s LEFT JOIN training_local_associations a ON a.session_id=s.id
               WHERE s.id=?""",
            query.get("id", [""])[0],
        )
        if not local_rows:
            raise AppError("workout_not_found")
        entry = local_rows[0]
        workout = StructuredWorkout.model_validate_json(entry["definition"])
        label = {
            "choice": "Alternatieve training",
            "cancelled": "Workout verwijderd uit agenda",
        }.get(entry["state"], "Lokaal geplande training")
        actions = ""
        if entry["state"] == "planned":
            actions = f'<p><a href="{href("/planner/execution", id=entry["id"])}">Uitvoering en koppeling bekijken</a></p>'
            if entry["activity_id"] is None:
                actions += removal_form(csrf, entry["id"], entry["day"], query)
        return page(f"<h1>{label}</h1>{workout_view(workout)}{actions}")
    if path == "/planner/request":
        return request_html(service, query.get("id", [""])[0], csrf)
    if path == "/planner/workout":
        ident = positive_id(int(query.get("id", ["0"])[0]))
        if ident is None:
            raise AppError("workout_id_required")
        if query.get("live") == ["1"]:
            remote = service.details(ident)
            rows = []
            for segment in remote["garmin_steps"]:
                for step in segment["steps"]:
                    label = {
                        1: "Inlopen",
                        2: "Uitlopen",
                        3: "Interval",
                        4: "Herstel",
                        5: "Rust",
                        6: "Herhaalblok",
                    }.get(step["step_type"], "Stap")
                    condition = step["end_type"]
                    amount = (
                        duration(step["duration"])
                        if condition == 2
                        else distance(step["duration"])
                        if condition == 3
                        else "Lap-knop"
                        if condition == 1
                        else "—"
                    )
                    rows.append((label, amount, text(step.get("repetitions") or "—")))
            return page(
                f"<h1>{text(remote['name'] or 'Garmin-workout')}</h1><p>Garmin-workout {ident} · Alleen bekijken</p>"
                f'<section class="panel"><p class="workout-text">{text(remote["description"])}</p>{table(("Stap", "Duur of afstand", "Herhalingen"), rows)}</section>'
            )
        return workout_html(service, ident, csrf, query)
    if path == "/planner/builder":
        return builder(service, query, csrf)
    date_value = query.get("date", [service.today().isoformat()])[0]
    return calendar_html(
        service,
        local_day(date_value),
        query.get("period", ["week"])[0],
        csrf,
        query.get("live") == ["1"],
    )


def handle_post(service: WorkoutManager, path: str, form: dict[str, list[str]]) -> str:
    def field(name: str) -> str:
        return form.get(name, [""])[0]

    service.enabled()
    ident = field("id")
    if path == "/planner/remove-occurrence":
        selected = local_day(field("view_date"))
        period = field("period")
        if period not in {"week", "month"}:
            raise AppError("invalid_workout_calendar_range")
        occurrence_id: int | str | None = (
            ident
            if len(ident) == 32 and all(char in "0123456789abcdef" for char in ident)
            else positive_id(int(ident))
        )
        if occurrence_id is None:
            raise AppError("workout_occurrence_not_removable")
        service.remove_calendar_workout(occurrence_id, field("date"))
        return f"/planner?date={selected.isoformat()}&period={period}"
    if path == "/planner/preview":
        workout = parse_model(StructuredWorkout, json.loads(field("workout")))
        edit = positive_id(int(field("edit") or "0"))
        ident = (
            service.preview_mutation("update", "website", workout_id=edit, workout=workout)[
                "preview_id"
            ]
            if edit
            else service.preview(workout, "website")["preview_id"]
        )
    elif path == "/planner/change":
        ident = service.preview_mutation(
            field("operation"),
            "website",
            workout_id=positive_id(int(field("workout_id") or "0")),
            occurrence_id=positive_id(int(field("occurrence_id") or "0")),
            day=field("date") or None,
        )["preview_id"]
    elif path == "/planner/approve":
        service.approve(ident, field("confirm"))
    elif path == "/planner/retry":
        ident = service.retry_plan(ident, "website")["preview_id"]
    elif path == "/planner/continue":
        service.continue_plan(ident)
    elif path == "/planner/replacement-retry":
        ident = service.retry_replacement(ident).get("operation_id", ident)
    elif path == "/planner/publish":
        service.publish(ident, service.inspect_request(ident)["operation"])
    else:
        return handle_planner_form(service, path, form)
    return f"/planner/request?id={ident}"
