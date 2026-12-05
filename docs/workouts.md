# Workout management

The optional Garmin Connect integration adds the structured planner, race events, Garmin personal records, and workout publication. It uses the pinned `garminconnect` SDK and a separate Garmin Connect session. The official Personal API remains the source for completed activities, health, FIT and recorded workout associations. [Garmin data sources](garmin-api.md)

## Enable and authenticate

1. Complete [first start](runbook.md#first-start). Set `GRA_WORKOUTS_ENABLED=1` in your ignored `.env`. The current Compose example passes the `x-workouts` settings to the analyzer, dashboard, and MCP server. If upgrading an older private Compose file, apply the mapping and its three references from the tracked example. [Workout configuration](configuration.md#workout-management-events-and-records)
2. Validate and recreate the services you use. For a dashboard-only installation, use the commands below. Add `mcp` to the `up` command if you use it.

   ```sh
   docker compose config --quiet
   docker compose up -d --build analyzer dashboard
   docker compose exec analyzer garmin-run-analyzer workouts auth
   docker compose exec analyzer garmin-run-analyzer workouts check
   ```

3. Enter your Garmin Connect email, password, and any requested MFA code at the interactive `auth` prompts. The app passes them through memory to the SDK and saves restricted session tokens in `data/garmin-connect-tokens/` by default. A successful `check` should report an authenticated session. Open **Calendar** and **System → Workout management** to verify access. [Session recovery](#session-recovery)

## Sports and Garmin capabilities

| Sport | Structured planning | Garmin publication |
| --- | --- | --- |
| Running | Outdoor, indoor, treadmill, virtual, trail. Supports pace, heart rate, power, and step cadence targets. | Publishes as running. |
| Cycling | Road, gravel, mountain bike, indoor, virtual and other supported variants. Supports speed, heart rate, power, and cadence. | Publishes as cycling. Use the matching watch profile. |
| Rowing | Indoor and outdoor. Supports rowing pace, heart rate, power, and stroke rate. | Local calendar. |
| Walking, hiking, swimming, strength training | Structured local sessions with sport-specific durations and applicable targets. | Local calendar. |

Use the **Activity variant** picker or `get_supported_workout_sports` for the available settings. Structured Garmin workouts stay separate from read-only imported calendar feed titles. [Calendar and preferences workflow](user-guide.md#use-the-calendar-preferences-and-events)

## Publication and safeguards

- Preview a workout in the builder or through MCP to check executable steps, repeats, targets, date, and estimated duration or distance. A preview is a proposal. An explicit request to publish a schedule can authorize the applicable MCP tools to write. A dashboard draft is published using its existing review flow.
- Equivalent workouts reuse the same managed Garmin definition when the name, sport, activity variant, and executable steps match. Changing targets or executable steps can create a different workout. Occurrence-specific purpose and notes stay attached to the date.
- The app checks managed workout ownership and verifies Garmin's returned definition and schedule. Replacing a managed occurrence verifies the new workout on the original date before removing the old entry. Both reusable definitions remain in the library. External workouts, linked activities, and Garmin events have separate protections.
- A batch publishes in groups of up to three. Continue the same operation until every date has a result, and retry only unfinished entries. A successful library upload can still have an unverified calendar entry. Report local-only sessions, conflicts, and unknown outcomes accurately. A timed-out upload is reconciled against the remote ownership marker before any retry can create another copy.
- When a complete distance is calculable, Garmin receives the exact distance or the midpoint of the estimate. The estimate includes executable warm-up, repeats, recovery and cool-down. Reusing an older managed workout can fill in missing distance on the same ID. The result uses `estimated_distance_m` for the intended value and `garmin_estimated_distance_m` for the value read back. A null Garmin value means no usable distance was returned.

### Remove a calendar entry or delete a workout

Use **Remove from calendar** on a scheduled workout to remove that occurrence and keep its reusable definition. Use **Delete workout** on a managed workout's detail page for permanent removal from the library and Garmin Connect. In **Workout library**, select one or more managed workouts and choose **Delete selected workouts**. Both library actions use a confirmation dialog.

The app checks local scheduling and reconciliation records and reads the next 90 days of Garmin's calendar. Active or unresolved occurrences block deletion. Past completed workouts keep their stored definitions, activity links, analyses, and publication history. The library marks a workout as deleted only after Garmin confirms the definition is absent. External definitions remain protected. MCP deletion requires an explicit request and dashboard confirmation.

### Structured running example

```json
{
  "name": "Threshold 3 × 6 min",
  "classification": "threshold",
  "steps": [
    {"kind": "warmup", "duration": {"type": "time", "value": 900}, "target": {"type": "pace", "low": "5:40", "high": "6:00"}},
    {"kind": "repeat", "repetitions": 3, "skip_last_recovery": true, "steps": [
      {"kind": "run", "duration": {"type": "time", "value": 360}, "target": {"type": "pace", "low": "4:35", "high": "4:45"}},
      {"kind": "recovery", "duration": {"type": "time", "value": 180}, "target": {"type": "pace", "low": "5:40", "high": "6:00"}}
    ]},
    {"kind": "cooldown", "duration": {"type": "time", "value": 600}, "target": {"type": "pace", "low": "5:40", "high": "6:00"}}
  ]
}
```

This 49-minute workout has two recoveries. Add `scheduled_date` in `YYYY-MM-DD` format for a specific date. Use seconds for time, metres for distance, and seconds per kilometre or `m:ss` for running pace. Cycling speed targets use km/h. Rowing pace targets use seconds per 500 m. For other target units and sport-specific constraints, inspect the tool input schema. Preview with `preview_running_workout` or `garmin-run-analyzer workouts preview FILE.json` where the file is accessible to the CLI.

## MCP tools

Use the client's live tool list for exact inputs and permissions. `get_workout_management_status` is available even when workout management is disabled. Other planning tools require the integration to be enabled. Tools that read or write Garmin also need a valid session.

| Task | Tools |
| --- | --- |
| Review and manage preferences | `get_training_preferences`, `save_training_preferences`, `save_training_availability`. `get_weekly_training_routine` and `save_weekly_training_routine` support the original weekday routine. |
| Read and refresh events | `get_garmin_events`, `refresh_garmin_events`. |
| Read the workout library and calendar | `get_workouts`, `get_workout_details`, `get_scheduled_workouts`, `get_supported_workout_sports`. |
| Preview or publish one workout | `preview_workout`, `create_workout`. Running-specific alternatives include `preview_running_workout`, `create_running_workout`, and `create_and_schedule_running_workout`. |
| Replace one scheduled workout | `replace_scheduled_workout`, `replace_scheduled_running_workout`, `retry_workout_replacement`. |
| Preview or execute a managed change | `preview_workout_change`, then the applicable `schedule_workout`, `reschedule_workout`, `update_workout`, `unschedule_workout`, or `delete_workout`. |
| Plan or publish a batch | `preview_multisport_plan`, `publish_multisport_plan`, `preview_training_plan`, `publish_training_plan`, `continue_training_plan`, `preview_training_plan_retry`, `get_workout_operation`. |
| Compare completion and review coaching context | `compare_planned_training`, `get_workout_execution`, `associate_workout_activity`, `get_training_week_review`, `get_coaching_context`. |
| Check external changes | `get_calendar_reconciliation`, `reconcile_garmin_calendar`, `accept_garmin_calendar_change`. |

## Verify publication

For an owner-run check, use a clearly named sample workout and an explicit free date. Preview its timing and targets first. Publish it from the dashboard or request publication through your connected assistant. Check that the result includes a workout ID, a verified calendar result, and an occurrence ID when Garmin provides one. Open the saved workout and date in Garmin Connect and compare steps and targets.

To confirm watch availability, sync the watch through Garmin Connect and open the workout from the matching sport profile. Check the programmed steps and any estimated distance. The server verifies Garmin Connect only. Watch availability and display depend on the device and synchronization. If you want to remove the test entry, open its detail page and confirm **Remove from calendar**. Removing a reusable test definition is a separate action. Development tests use synthetic Garmin responses.

## Session recovery

- Use `docker compose exec analyzer garmin-run-analyzer workouts status` for local session state. `workouts check` makes a Garmin call. The SDK renews saved tokens when possible. Rerun interactive `workouts auth` if the dashboard requests reauthentication. Complete challenges through Garmin.
- `workouts logout` removes the local session and requires sign-in again to use Garmin Connect tools. It leaves the imported activity archive in place.
- For a missing finish-time goal, refresh **Events** first. Run `docker compose exec -T analyzer garmin-run-analyzer workouts diagnose-event EVENT_ID` with the event ID from its detail URL if needed. The output shows recognized field shapes and units without printing credentials or goal values.
