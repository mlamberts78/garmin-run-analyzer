# Workout Planner 2.0

## Set up and upgrade

The planner uses the existing analyzer, dashboard, MCP server, tunnel, SQLite database, and Garmin Connect session. Update the checkout and rebuild with `git pull --ff-only` and `docker compose up -d --build`. Keep the existing Compose file, `.env`, shared volume, and saved Garmin session. The analyzer applies an additive SQLite migration during startup. Previous plans, workout fingerprints, activity data, and text routines remain available. No history reimport is required.

If workout management is already working, the defaults require no new environment variables. Set `GRA_EVENT_DAYS` to change the future event horizon from 365 days. Set `GRA_EVENT_REFRESH_SECONDS` to change the periodic event and calendar check interval from six hours. Both settings go in the `x-workouts` mapping when customizing an older Compose file. `GRA_WORKOUTS_ENABLED=1` and the existing shared workout environment still control the feature. Garmin Connect events and workout publication use the same local session. [Workout setup](workouts.md#enable-and-authenticate)

Refresh the existing MCP integration's tools after the services have restarted. The new tools use the existing tunnel and token.

## Use the planner

- **Training → Trainingsplanner → Trainingsvoorkeuren** edits the preferred training frequency, running distance range, preferred days, long-run day, recurring rest, alternatives, optional secondary sports, and availability exceptions. Metric units and the local calendar timezone are inherited from the service. Saved preferences are shared with MCP and coexist with the original text routine. Default target types apply as a coaching preference. Garmin follows the target configured on the executable workout step.
- **Agenda** shows a week or month with local sessions, Garmin workouts, events, and completed activity links. A choice can carry multiple alternatives. One selected alternative contributes to the committed plan. Optional sessions have their own totals. Required days, preferences, and rest are shown separately.
- **Trainingsplannen** manages drafts, activation, pausing, completion, cancellation and archiving. One strategy can be active. A strategy can cover months of weekly objectives, with a much shorter horizon for detailed workouts. Strategy edits and calendar publication are separate operations. Revision history records who changed the strategy and when. A multisport batch can link its published occurrences and local sessions to a strategy ID.
- **Evenementen** shows events from Garmin Connect, including its primary event and the next chronological event. Event names, dates, locations, goals, and sport are shown where present. Garmin Connect remains the place to edit events. The dashboard shows the next and primary event separately when they differ.
- **Workoutbibliotheek** lets you find managed definitions by name, sport, classification or minimum volume. The external Garmin view uses the bounded library page returned by Garmin. Classification and volume filters rely on locally available structured definitions.
- **Systeem → Garmin-agendacontrole** shows the last observed range, discrepancies, and incomplete operations. An explicit local acceptance verifies a move or deletion first. Original workout definitions and operation history remain available. An unresolved replacement can be retried with the same intended workout through the appropriate replacement tool.

## Sports and Garmin capabilities

| Sport | Structured planning | Garmin Connect | Target units |
| --- | --- | --- | --- |
| Running | Outdoor, indoor, treadmill, virtual, trail | Publishes as running | Seconds/km or `m:ss`, bpm, watts, cadence |
| Cycling | Outdoor, indoor, virtual | Publishes as cycling | Integer km/h, bpm, watts, cadence |
| Rowing | Indoor and outdoor | Local planner | Seconds/500 m or `m:ss`, bpm, watts, strokes/min |

The pinned `python-garminconnect` workout model supports running and cycling payloads. The local subtype remains available for planning, while Garmin publication uses the sport. Rowing uses local structured steps because the pinned SDK has no dedicated rowing workout upload. Garmin Connect verification reports remote library and calendar state. Synchronization to the watch remains unknown to the application. [Pinned workout models](https://github.com/cyberjunky/python-garminconnect/blob/0.3.21/garminconnect/workout.py)

An explicit request can publish running and cycling, or schedule a local-only row. For a rowing replacement, explicitly agree that rowing stays in the planner and that the original managed Garmin occurrence is removed. The service persists the replacement before changing the original and keeps the original reusable workout. Garmin Coach and unmanaged workouts are protected. Unselected alternatives stay available for reference without creating Garmin entries.

## Calculation and data quality

- Planned distance and duration are tracked separately. Exact dimensions are counted once. Pace or speed bounds give defensible ranges for converting a distance step to time or a time step to distance. The midpoint gives a central estimate. Open steps and target types without a distance or speed relationship remain unresolved. Partial totals show the covered components without pretending to cover the whole workout.
- Workout repeats are expanded once, including final recovery omission. Intensity is weighted by planned step duration. Per-step intent and sport-specific references take precedence, followed by workout classification where applicable. Ambiguous steps are unclassified. Running Friel zones still describe measured running time separately. Distances are never combined across sports. Endurance duration can be added across running, cycling, and rowing.
- Execution uses recorded Garmin schedule or workout IDs when available, conservative name-and-step matching, and explicit local associations. A manual cross-sport substitution requires a reason. Missing or ambiguous evidence remains visible. Matched FIT lap records give interval duration or distance, average target achievement, and available changes across work or recovery steps. Recovery heart-rate drop requires a measured heart-rate sample within five seconds of the relevant boundaries. An average target result is not a time-in-range measurement.
- Event reads run in bounded date ranges. Dense results trigger narrower requests. A previously observed event is marked removed only after a detail request returns 404. Last successful and attempted checks, stale or incomplete data, and Garmin's own primary designation are kept separately. Numeric targets from Garmin are preserved in metres and seconds. Target pace or speed is derived only when distance and finish-time goals are available. Ten miles equals 16,093.44 m. [Pinned Garmin event methods](https://raw.githubusercontent.com/cyberjunky/python-garminconnect/0.3.21/garminconnect/api/training.py) · [Documented event response fields](https://jsr.io/@dynamicsninja/garminconnect/doc/all_symbols#calendarevent)
- Explicit date exceptions override the recurring schedule. Then apply mandatory constraints, event requirements, active plan objectives, the recurring routine, and general preferences. Overlapping date exceptions or conflicts with mandatory rest require a decision. A Garmin event does not silently change a mandatory rest day.

## ChatGPT examples

- “Remember that Tuesday and Friday are mandatory rest days, Monday is running or rowing, Thursday may include optional rowing, and Sunday is my long-run day.”
- “Remember pace as my preferred Garmin target for running workouts. Use it as the structured step target.”
- “I cannot train next Sunday. Save a date-specific exception.”
- “What's my upcoming Garmin event and which event is marked primary?”
- “Plan next week using my available days, active strategy, and upcoming Garmin events. Schedule my selected workouts.”
- “Replace my managed easy run today with 40 minutes of aerobic rowing. Store the row in my planner and remove the old managed Garmin occurrence.”
- “How much running, cycling and rowing did I complete this week? Review my threshold intervals and suggest an adjustment for next week.”

## MCP tools added in 2.0

| Workflow | Tools |
| --- | --- |
| Athlete preferences | `get_training_preferences`, `save_training_preferences`, `save_training_availability` |
| Calendar events | `get_garmin_events`, `refresh_garmin_events` |
| Strategy | `get_training_plans`, `save_training_plan` |
| Multisport | `get_supported_workout_sports`, `preview_workout`, `create_workout`, `replace_scheduled_workout`, `retry_workout_replacement`, `preview_multisport_plan`, `publish_multisport_plan` |
| Execution | `get_workout_execution`, `associate_workout_activity` |
| Reconciliation | `get_calendar_reconciliation`, `reconcile_garmin_calendar`, `accept_garmin_calendar_change` |
| Coaching | `get_coaching_context`, `get_training_week_review` |

MCP coaching context uses cached activity, health, event, and planner information. ChatGPT interprets the context and proposes training. Publication uses the existing verified batches for explicitly requested work. The original running and text routine tools remain available.

## Implementation checklist

- [x] Audit the existing planner, official activity and health pipeline, and pinned workout SDK. Run an offline baseline.
- [x] Persist structured preferences, alternative and optional sessions, hard rest, and date-specific exceptions. Expose them in the planner and MCP.
- [x] Import, cache, normalize and refresh Garmin events, including primary designation. Add strategy state, weekly objectives, and publication links.
- [x] Publish cycling through the existing guarded workout workflow. Preserve rowing as structured local training. Keep multisport totals and time-weighted intensity separate from measured running zones.
- [x] Add conservative activity association, manual review, matched interval details, and weekly coaching context.
- [x] Observe and reconcile the bounded remote calendar. Preserve existing approval and ownership rules for Garmin writes.
- [x] Render and inspect the planner with a synthetic mixed week in Edge at desktop, laptop, and mobile widths. Run offline regression and Compose configuration checks.

Live cycling behavior, Garmin event shapes specific to an individual account, and the watch's display are deployment checks. Interval summaries omit time in target when the saved evidence only provides a lap average. The calendar review works with bounded snapshots and marks the result stale after an upstream failure.
