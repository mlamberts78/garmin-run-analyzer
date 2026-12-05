# Workout Planner 2.0

## Set up and upgrade

The planner uses the existing analyzer, dashboard, MCP server, tunnel, SQLite database, and Garmin Connect session. Update the checkout and rebuild with `git pull --ff-only` and `docker compose up -d --build`. Keep the existing Compose file, `.env`, `data/` directory, and saved Garmin session. If the deployment still uses a named volume, follow the [migration instructions](runbook.md#migrate-from-the-docker-named-volume) before switching mounts. Scheduled workouts, definitions, workout IDs, preferences, event data, activity links, and batch history stay in place. Historical strategy records remain in SQLite for preservation. The calendar reads the original scheduled workouts directly, including those previously linked to a strategy. Existing `GRA_TRAINING_PHASE` entries may be removed from local configuration.

If workout management is already working, the defaults require no new environment variables. Set `GRA_EVENT_DAYS` to change the future event horizon from 365 days. Set `GRA_EVENT_REFRESH_SECONDS` to change the periodic event and calendar check interval from six hours. Both settings go in the `x-workouts` mapping when customizing an older Compose file. `GRA_WORKOUTS_ENABLED=1` and the existing shared workout environment still control the feature. Garmin Connect events and workout publication use the same local session. [Workout setup](workouts.md#enable-and-authenticate)

Refresh the existing MCP integration's tools after the services have restarted. Open **Agenda → Evenementen → Evenementen bijwerken** to refresh cached race goals immediately. The worker also does this on its normal schedule.

## Use the planner

- **Agenda → Trainingsvoorkeuren** edits the preferred training frequency, running distance range, preferred days, long-run day, recurring rest, alternatives, optional secondary sports, and availability exceptions. Metric units and the local calendar timezone are inherited from the service. Saved preferences are shared with MCP and coexist with the original text routine. Default target types apply as a coaching preference. Garmin follows the target configured on the executable workout step.
- **Agenda** shows a week or month with local sessions, Garmin workouts, events, and completed activity links. A choice can carry multiple alternatives. One selected alternative contributes to the committed plan. Optional sessions have their own totals. Required days, preferences, and rest are shown separately.
- **Evenementen** shows events from Garmin Connect, including its primary event and the next chronological event. Event names, dates, locations, goals, and sport are shown where present. Garmin Connect remains the place to edit events. The dashboard shows the next and primary event separately when they differ.
- **Workoutbibliotheek** lets you find managed definitions by name, sport, classification or minimum volume. The external Garmin view uses the bounded library page returned by Garmin. Classification and volume filters rely on locally available structured definitions.
- **Systeem → Garmin-agendacontrole** shows the last observed range, discrepancies, and incomplete operations. An explicit local acceptance verifies a move or deletion first. Original workout definitions and operation history remain available. An unresolved replacement can be retried with the same intended workout through the appropriate replacement tool.

Set **Training ambition** under **Training preferences → General**. Levels run from 1 (Relaxed) to 5 (Performance-oriented), with 3 (Balanced) as the default. The dashboard and existing MCP preference tools share the same saved value. ChatGPT uses it as guidance and bases the actual training on recent execution, training history, recovery, health, available time, and Garmin event objectives. Meaningful departures can be explained in the period's coaching update.

## Sports and Garmin capabilities

| Sport | Structured planning | Garmin Connect | Target units |
| --- | --- | --- | --- |
| Running | Outdoor, indoor, treadmill, virtual, trail | Publishes as running | Seconds/km or `m:ss`, bpm, watts, cadence |
| Cycling | Outdoor, indoor, virtual, road, gravel, mountain bike, e-bike, e-MTB, cyclocross, BMX, downhill, recumbent, track | Publishes as cycling | Integer km/h, bpm, watts, cadence |
| Rowing | Indoor and outdoor | Local planner | Seconds/500 m or `m:ss`, bpm, watts, strokes/min |
| Walking | Indoor and outdoor | Local planner | Seconds/km or `m:ss`, bpm |
| Hiking | Time or distance steps | Local planner | Seconds/km or `m:ss`, bpm |
| Swimming | Pool or open water | Local planner | Time or distance per step |
| Strength training | Timed steps and session notes | Local planner | Time per step |

Choose a sport and any applicable **Activity variant** in the workout builder. Calendar entries retain that variant in the week and month views. The MCP tool `get_supported_workout_sports` lists the accepted activity codes and publication capabilities. The hub publishes cycling variants using Garmin's cycling workout type. Choose the matching activity profile on the watch. The other sports in the table use the hub's existing local planner. Garmin Connect verification reports remote library and calendar state. [Pinned workout models](https://github.com/cyberjunky/python-garminconnect/blob/0.3.21/garminconnect/workout.py)

When replacing a Garmin workout with a local-only sport, explicitly agree that the replacement stays in the planner and that the original managed Garmin occurrence is removed. The service persists the replacement before changing the original and keeps the original reusable workout. Garmin Coach and unmanaged workouts are protected. Unselected alternatives stay available for reference.

## Calculation and data quality

- Planned distance and duration are tracked separately. Exact dimensions are counted once. Pace or speed bounds give defensible ranges for converting a distance step to time or a time step to distance. The midpoint gives a central estimate. Open steps and target types without a distance or speed relationship remain unresolved. Partial totals show the covered components without pretending to cover the whole workout.
- Workout repeats are expanded once, including final recovery omission. Intensity is weighted by planned step duration. Per-step intent and sport-specific references take precedence, followed by workout classification where applicable. Ambiguous steps are unclassified. Running Friel zones describe measured running time separately. The planner groups distances by sport and adds durations across supported sports.
- Execution uses recorded Garmin schedule or workout IDs when available, conservative name-and-step matching, and explicit local associations. A manual cross-sport substitution requires a reason. Missing or ambiguous evidence remains visible. Matched FIT lap records give interval duration or distance, average target achievement, and available changes across work or recovery steps. Recovery heart-rate drop requires a measured heart-rate sample within five seconds of the relevant boundaries. An average target result is not a time-in-range measurement.
- Event reads run in bounded date ranges. Dense results trigger narrower requests. The sync checks individual upcoming events when a summary omits a finish-time goal. It reuses cached detail checks until they are due again. A thinner response retains a known goal. Explicit empty goals returned in individual event details clear earlier values. A failed detail call leaves the last known target visible. A previously observed event is marked removed only after a detail request returns 404. Distances and time goals are normalized to metres and seconds. Target pace or speed uses both values. Ten miles equals 16,093.44 m. [Pinned Garmin event methods](https://raw.githubusercontent.com/cyberjunky/python-garminconnect/0.3.21/garminconnect/api/training.py) · [Documented event response fields](https://jsr.io/@dynamicsninja/garminconnect/doc/all_symbols#calendarevent)
- Explicit date exceptions override the recurring schedule. Then apply mandatory constraints, event requirements, the recurring routine, and general preferences. Conflicts with mandatory rest or overlapping exceptions require a decision.

If an event still lacks a finish-time goal after refreshing, open its detail page and read the numeric `id` from the address. On the host, run `docker compose exec -T analyzer garmin-run-analyzer workouts diagnose-event EVENT_ID`. The command uses the existing session and reports presence, recognized units, and value types for target fields. Its output omits raw responses, event details, goal values, and credentials.

## ChatGPT examples

- “Remember that Tuesday and Friday are mandatory rest days, Monday is running or rowing, Thursday may include optional rowing, and Sunday is my long-run day.”
- “Remember pace as my preferred Garmin target for running workouts. Use it as the structured step target.”
- “I cannot train next Sunday. Save a date-specific exception.”
- “What's my upcoming Garmin event and which event is marked primary?”
- “Plan next week using my available days, recent training, and upcoming Garmin events. Schedule my selected workouts.”
- “Replace my managed easy run today with 40 minutes of aerobic rowing. Store the row in my planner and remove the old managed Garmin occurrence.”
- “How much running, cycling and rowing did I complete this week? Review my threshold intervals and suggest an adjustment for next week.”

## MCP workflows

| Workflow | Tools |
| --- | --- |
| Athlete preferences | `get_training_preferences`, `save_training_preferences`, `save_training_availability` |
| Calendar events | `get_garmin_events`, `refresh_garmin_events` |
| Batch publication | `preview_training_plan`, `publish_training_plan`, `continue_training_plan`, `preview_training_plan_retry`, `get_workout_operation` |
| Multisport | `get_supported_workout_sports`, `preview_workout`, `create_workout`, `replace_scheduled_workout`, `retry_workout_replacement`, `preview_multisport_plan`, `publish_multisport_plan` |
| Execution | `get_workout_execution`, `associate_workout_activity` |
| Reconciliation | `get_calendar_reconciliation`, `reconcile_garmin_calendar`, `accept_garmin_calendar_change` |
| Coaching | `get_coaching_context`, `get_training_week_review` |

The strategy-only tools `get_training_plans` and `save_training_plan` have been removed. The batch tools keep their names and publication behavior. The original running and text routine tools remain available.

Garmin Connect owns events and race goals. Run Analyzer supplies preferences, activity and recovery data, calendar information, and workout execution analysis. ChatGPT uses `get_coaching_context` to choose and adjust concrete workouts. Each external daily, weekly, or monthly task can start from this context independently. Use the default recent window for daily and weekly coaching or set `history_days` to 28 or 90 for a fitness review. The watch records activities and guides scheduled workouts.

## Implementation checklist

- [x] Audit the existing planner, official activity and health pipeline, and pinned workout SDK. Run an offline baseline.
- [x] Persist structured preferences, alternative and optional sessions, hard rest, and date-specific exceptions. Expose them in the planner and MCP.
- [x] Import, cache, normalize and refresh Garmin events, including primary designation. Preserve workouts and batch history when retiring local strategy management.
- [x] Publish cycling through the existing guarded workout workflow. Preserve rowing as structured local training. Keep multisport totals and time-weighted intensity separate from measured running zones.
- [x] Add conservative activity association, manual review, matched interval details, and weekly coaching context.
- [x] Observe and reconcile the bounded remote calendar. Preserve existing approval and ownership rules for Garmin writes.
- [x] Render and inspect the planner with a synthetic mixed week in Edge at desktop, laptop, and mobile widths. Run offline regression and Compose configuration checks.

Live cycling behavior, Garmin event shapes specific to an individual account, and the watch's display are deployment checks. Interval summaries omit time in target when the saved evidence only provides a lap average. The calendar review works with bounded snapshots and marks the result stale after an upstream failure.
