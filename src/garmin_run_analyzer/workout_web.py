from __future__ import annotations

import json
from calendar import monthrange
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode

from .config import AppError
from .store import open_store
from .util import compact
from .web_components import distance, duration, layout, per_km, table, text
from .workout_completion import compare_period
from .workout_model import Repeat, RunningWorkout, Step, local_day, parse_model, workout_summary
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
    "plan": "Trainingsplan publiceren",
    "replace": "Dagtraining vervangen",
}


def href(path: str, **values: Any) -> str:
    return text(f"{path}?{urlencode(values)}")


def page(body: str, title: str = "Trainingsplanner") -> str:
    return layout(title, f'<a class="back" href="/summary">Training</a>{body}', section="/summary")


def control(csrf: str, fields: dict[str, Any], action: str) -> str:
    return (
        f'<form class="controls" method="post" action="/planner/{action}"><input type="hidden" name="csrf" value="{text(csrf)}">'
        + "".join(
            f'<input type="hidden" name="{key}" value="{text(value)}">'
            for key, value in fields.items()
        )
    )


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
    return f'<section class="panel" id="workout-management"><div class="heading"><h2>Workoutbeheer</h2><a href="/planner">Trainingsplanner</a></div>{details}{versions}</section>'


def planned_volume(totals: dict[str, Any]) -> str:
    entries = []
    if totals["exact_distance_m"] is not None:
        entries.append(distance(totals["exact_distance_m"]))
    elif totals["estimated_distance_m"]:
        entries.append(
            "ca. " + "–".join(distance(value) for value in totals["estimated_distance_m"])
        )
    elif totals["known_distance_m"]:
        entries.append(f"{distance(totals['known_distance_m'])} bekende deelafstand")
    if totals["exact_duration_s"] is not None:
        entries.append(duration(totals["exact_duration_s"]))
    elif totals["estimated_duration_s"]:
        entries.append(
            "ca. " + "–".join(duration(value) for value in totals["estimated_duration_s"])
        )
    elif totals["known_duration_s"]:
        entries.append(f"{duration(totals['known_duration_s'])} bekende deeltijd")
    return " · ".join(entries) or "Open duur"


def target_label(step: Step) -> str:
    if step.target is None:
        return "Vrij"
    low, high = int(step.target.low), int(step.target.high)
    if step.target.type == "pace":
        return per_km(low) if low == high else f"{duration(low)}–{per_km(high)}"
    unit = {"heart_rate": "bpm", "power": "W", "cadence": "stappen/min"}[step.target.type]
    return f"{low} {unit}" if low == high else f"{low}–{high} {unit}"


def workout_view(workout: RunningWorkout) -> str:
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
            rows.append((step_number, KINDS[step.kind], value, target_label(step)))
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
        destination = (
            f'<a href="/runs/{ident}">Activiteit {ident}</a> · Afgeleid uit naam en stappen'
            if ident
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
    library_live: bool = False,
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
    entries = []
    if (service.cfg.data / "analyzer.sqlite3").is_file() and service.cfg.workouts.enabled:
        with open_store(service.cfg.data) as store:
            entries = compare_period(store, service.zone, start, end, service.clock())
    external = []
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
    for entry in entries:
        day = entry["date"]
        classification = entry["classification"]
        card_items.setdefault(day, []).append(
            f'<li class="workout-entry workout-{classification}"><a href="{href("/planner/workout", id=entry["workout_id"])}">{text(entry["name"])}</a>'
            f"<small>{CLASSIFICATIONS[classification]} · {STATES[entry['status']]}</small><small>{planned_volume(entry['planned'])}</small></li>"
        )
    for entry in external:
        card_items.setdefault(entry["date"], []).append(
            f'<li class="workout-entry"><strong>{text(entry["name"] or "Garmin-workout")}</strong><small>Externe Garmin-workout</small></li>'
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
    for index in range(days):
        day = start + timedelta(days=index)
        key = day.isoformat()
        weekday = ("Ma", "Di", "Wo", "Do", "Vr", "Za", "Zo")[day.weekday()]
        local = local_days.get(key)
        local_card = ""
        if local:
            label = "Geplande rustdag" if local["activity"] == "rest" else text(local["activity"])
            local_card = (
                f'<li class="workout-entry"><a href="{href("/planner/request", id=local["operation_id"])}">{label}</a>'
                "<small>Alleen in de trainingsplanner</small></li>"
            )
        content = "".join(card_items.get(key, ())) + local_card
        active_days.append(
            f'<section class="planner-day{" planner-empty" if not content else ""}"><h3><time datetime="{key}">{weekday} {day.day}</time></h3><ul>{content}</ul></section>'
        )
    if period == "month":
        active_days[:0] = ['<div class="planner-skip" aria-hidden="true"></div>'] * start.weekday()
    prev, following = start - timedelta(days=1), end + timedelta(days=1)
    controls = f'''<nav class="tabs" aria-label="Agendaweergave">
<a href="{href("/planner", date=selected, period="week")}"{" aria-current=page" if period == "week" else ""}>Week</a>
<a href="{href("/planner", date=selected, period="month")}"{" aria-current=page" if period == "month" else ""}>Maand</a>
<a href="{href("/planner", date=prev, period=period)}">Vorige</a><a href="{href("/planner", date=following, period=period)}">Volgende</a>
<a href="/planner">Vandaag</a><a href="{href("/planner", date=selected, period=period, live=1)}">Garmin-agenda ophalen</a></nav>'''
    planned = [entry for entry in entries if entry["status"] != "cancelled"]
    completed = [entry for entry in planned if entry["activity_id"] is not None]
    planned_distance = sum(entry["planned"]["known_distance_m"] for entry in planned)
    planned_time = sum(entry["planned"]["known_duration_s"] for entry in planned)
    known_actual = [
        entry["actual_distance_m"] for entry in completed if entry["actual_distance_m"] is not None
    ]
    rest_count = sum(entry["activity"] == "rest" for entry in local_days.values())
    upcoming = sum(entry["status"] == "published" for entry in planned)
    volume = f'<p class="muted">{len(planned)} gepubliceerde workouts · {len(completed)} gekoppeld · {upcoming} open · {rest_count} geplande rustdagen</p>'
    if planned:
        volume += f"<p>Geplande bekende delen {distance(planned_distance or None)} · {duration(planned_time or None)}. Uitgevoerd {distance(sum(known_actual) if known_actual else None)}.</p>"
        easy = sum(entry["classification"] in {"recovery", "easy", "long"} for entry in planned)
        higher = sum(
            entry["classification"] in {"tempo", "threshold", "interval", "race"}
            for entry in planned
        )
        if easy or higher:
            volume += f'<p class="muted">Geplande intensiteit per workout · {easy} rustig · {higher} intensiever · {len(planned) - easy - higher} zonder indeling</p>'
    definitions = (
        service.rows(
            "SELECT garmin_id,definition FROM workout_library WHERE state='verified' ORDER BY updated DESC LIMIT 30"
        )
        if service.cfg.workouts.enabled
        else []
    )
    library = [
        (
            f'<a href="{href("/planner/workout", id=row["garmin_id"])}">{text(json.loads(row["definition"])["name"])}</a>',
            str(row["garmin_id"]),
        )
        for row in definitions
    ]
    waiting = (
        table(("Workout of plan", "Actie", "Status", "Bron"), pending)
        if pending
        else '<p class="muted">Geen openstaande verzoeken.</p>'
    )
    library_view = (
        table(("Workout", "Garmin-ID"), library)
        if library
        else '<p class="muted">Je hebt nog geen herbruikbare workout gepubliceerd.</p>'
    )
    external_library = ""
    if library_live:
        try:
            remote = service.list_workouts()["workouts"]
        except AppError as exc:
            external_library = f'<p class="message">{text(exc.code)}</p>'
        else:
            external_library = "<h3>Externe Garmin-workouts</h3>" + table(
                ("Workout", "Sport"),
                [
                    (
                        f'<a href="{href("/planner/workout", id=workout["workout_id"], live=1)}">{text(workout["name"] or "Garmin-workout")}</a>',
                        text(workout["sport"]),
                    )
                    for workout in remote
                    if not workout["managed"]
                ],
            )
    return page(f"""<div class="heading"><div><h1>Trainingsplanner</h1><p class="muted">{start:%d-%m-%Y} t/m {end:%d-%m-%Y}</p></div>
<a class="button" href="/planner/builder">Workout maken</a></div>{controls}{notice}
<section class="panel"><h2>Agenda</h2>{volume}<div class="planner-calendar">{"".join(active_days)}</div></section>{comparisons(entries)}
<section class="panel"><h2>Goedkeuring en publicatie</h2>{waiting}</section>
<section class="panel"><div class="heading"><h2>Herbruikbare workouts</h2><a href="{href("/planner", date=selected, period=period, library=1)}">Garmin-workouts ophalen</a></div>{library_view}{external_library}</section>""")


def request_html(service: WorkoutManager, identifier: str, csrf: str) -> str:
    item = service.inspect_request(identifier)
    body = item["body"]
    action = item["operation"]
    state = item["state"]
    preview = body.get("workout")
    workout = workout_view(parse_model(RunningWorkout, preview)) if preview else ""
    if action == "plan":
        workouts = [
            workout_view(parse_model(RunningWorkout, entry["workout"])) for entry in body["entries"]
        ]
        workout = "".join(
            f"<h3>{text(entry['date'])}</h3>{view}"
            for entry, view in zip(body["entries"], workouts, strict=True)
        )
        purpose = (
            f'<p class="workout-text">{text(body["race_objective"])}</p>'
            if body.get("race_objective")
            else ""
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
                purpose
                + table(("Week vanaf", "Workouts", "Bekende afstand", "Bekende tijd"), totals)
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


def workout_html(service: WorkoutManager, ident: int, csrf: str) -> str:
    row = service.owned(ident)
    workout = parse_model(RunningWorkout, json.loads(row["definition"]))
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
    for entry in service.rows(
        "SELECT id,day,state FROM workout_occurrences WHERE workout_id=? ORDER BY day DESC LIMIT 30",
        ident,
    ):
        item_actions = ""
        if entry["state"] == "published":
            item_actions = (
                control(csrf, {"operation": "reschedule", "occurrence_id": entry["id"]}, "change")
                + '<label>Nieuwe datum <input type="date" name="date" required></label><button class="secondary">Verplaatsen</button></form>'
                + control(csrf, {"operation": "unschedule", "occurrence_id": entry["id"]}, "change")
                + '<button class="secondary">Verwijderen uit agenda</button></form>'
            )
        occurrences.append((text(entry["day"]), STATES[entry["state"]], item_actions))
        with open_store(service.cfg.data) as store:
            day = date.fromisoformat(entry["day"])
            linked.extend(
                row
                for row in compare_period(store, service.zone, day, day, service.clock())
                if row["occurrence_id"] == entry["id"]
            )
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
<label>Type <select data-field="classification">{classes}</select></label>
{"" if edit else '<label>Agendadatum <input type="date" data-field="scheduled_date"></label>'}
<label>Beschrijving <textarea data-field="description" maxlength="700" rows="2"></textarea></label>
<label>Trainingsdoel <input data-field="purpose" maxlength="200"></label>
<label>Privénotitie <textarea data-field="notes" maxlength="500" rows="2"></textarea></label></div>
<div class="heading"><h2>Stappen</h2><div class="controls"><button type="button" data-add-step>Stap toevoegen</button>
<button type="button" class="secondary" data-add-repeat>Herhaalblok toevoegen</button></div></div>
<div class="builder-steps" data-steps></div><p class="muted">Tijd in seconden, afstand in meters en tempo als minuten:seconden per kilometer.</p>
<button type="submit">Voorbeeld bekijken</button>
<template data-step-template><fieldset class="builder-step"><legend>Stap</legend>
<label>Inspanning <select data-step-kind>{phases}</select></label>
<label>Duurtype <select data-duration-type><option value="time">Seconden</option><option value="distance">Meters</option><option value="lap_button">Lap-knop</option></select></label>
<label>Waarde <input type="number" step="1" min="1" data-duration-value required></label>
<label>Doel <select data-target-type><option value="">Vrij</option><option value="pace">Tempo</option><option value="heart_rate">Hartslag</option><option value="power">Vermogen</option><option value="cadence">Cadans</option></select></label>
<label>Ondergrens <input data-target-low></label><label>Bovengrens <input data-target-high></label>
<div class="controls"><button type="button" class="secondary" data-up>Omhoog</button><button type="button" class="secondary" data-down>Omlaag</button><button type="button" class="secondary" data-remove>Verwijderen</button></div></fieldset></template>
<template data-repeat-template><fieldset class="builder-repeat"><legend>Herhaalblok</legend><div class="controls">
<label>Herhalingen <input type="number" min="2" max="40" required data-count value="3"></label>
<label><input type="checkbox" data-skip checked> Laatste herstel overslaan</label></div><div class="builder-steps" data-repeat-steps></div>
<div class="controls"><button type="button" data-add-child>Stap in blok toevoegen</button><button type="button" class="secondary" data-up>Omhoog</button><button type="button" class="secondary" data-down>Omlaag</button><button type="button" class="secondary" data-remove>Blok verwijderen</button></div></fieldset></template>
</form>'''
    return page(content)


def handle_get(service: WorkoutManager, path: str, raw_query: str, csrf: str) -> str:
    if not service.cfg.workouts.enabled or service.cfg.workouts.error:
        return page(f"<h1>Trainingsplanner</h1>{status_panel(service.status())}")
    query = parse_qs(raw_query)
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
        return workout_html(service, ident, csrf)
    if path == "/planner/builder":
        return builder(service, query, csrf)
    date_value = query.get("date", [service.today().isoformat()])[0]
    return calendar_html(
        service,
        local_day(date_value),
        query.get("period", ["week"])[0],
        csrf,
        query.get("live") == ["1"],
        query.get("library") == ["1"],
    )


def handle_post(service: WorkoutManager, path: str, form: dict[str, list[str]]) -> str:
    def field(name: str) -> str:
        return form.get(name, [""])[0]

    service.enabled()
    ident = field("id")
    if path == "/planner/preview":
        workout = parse_model(RunningWorkout, json.loads(field("workout")))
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
    elif path == "/planner/publish":
        service.publish(ident, service.inspect_request(ident)["operation"])
    return f"/planner/request?id={ident}"
