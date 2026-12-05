# Workout management and Training Planner

See the [multisport planner guide](workout-planner-v2.md) for athlete preferences, Garmin events, multisport publication, and coaching context. The running tools and approval rules described below still apply.

The optional workout integration uses [python-garminconnect 0.3.21](https://github.com/cyberjunky/python-garminconnect/releases/tag/0.3.21) to manage structured running workouts in Garmin Connect. It uses unofficial Garmin Connect functionality, which may change independently of this application. The official Garmin Personal API continues to handle activities, FIT, health, and activity workout associations. The same authenticated session synchronises Garmin Connect personal records once a day, and sooner after a newer activity, because the Personal API has no personal record endpoint. `get_personal_record(include_history=True)` and `get_personal_record_types()` are read; records and candidates are never accepted, rejected or changed. The pinned library documents running record types 1 to 7 (1 km, 1 mile, 5 km, 10 km, half marathon and marathon in seconds, longest run in metres); other types are stored with their type definition and an unknown unit and are only returned through MCP. A failed or unexpected response keeps the previously synchronised records. [Pinned personal record methods](https://github.com/cyberjunky/python-garminconnect/blob/0.3.21/garminconnect/api/achievements.py) The existing MCP tunnel and dashboard serve both features.

## Enable and authenticate

An existing checkout can be updated with `git pull --ff-only`. Keep your local Compose file, credentials, and `data/` directory. Copy the `x-workouts` environment mapping and its three references from `docker-compose.yml.example` into your local Compose file. This mapping applies to `analyzer`, `dashboard`, and `mcp`. Keep the existing Garmin API key and MCP tunnel settings. Set `GRA_WORKOUTS_ENABLED=1` in the local `.env` and rebuild. [Migrate the named volume](runbook.md#migrate-from-the-docker-named-volume)

```sh
docker compose config --quiet
docker compose up -d --build
docker compose exec analyzer garmin-run-analyzer workouts auth
docker compose exec analyzer garmin-run-analyzer workouts check
```

Run `auth` in an interactive terminal. Enter your Garmin Connect email, password, and Garmin MFA code when prompted. The CLI passes them to the SDK in memory. The default token directory is `/data/garmin-connect-tokens` in the container and `data/garmin-connect-tokens` in the checkout. Its permissions are restricted to the service user. The SDK renews saved tokens, and a lock shared by all three services serializes renewal and publication. Keep the token directory out of version control and use a private backup if one is needed.

If **Systeem → Workoutbeheer** requests reauthentication, repeat the interactive `auth` command. Use `workouts status` for local diagnostics and `workouts check` for an explicit Garmin read. `workouts logout` removes the local session. `workouts list` reads the first workout-library page. `workouts preview FILE.json` validates a local definition without Garmin access.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `GRA_WORKOUTS_ENABLED` | `0` | Enable the workout integration with `1` |
| `GRA_WORKOUTS_TOKEN_DIR` | `/data/garmin-connect-tokens` | Private shared persistent directory |
| `GRA_WORKOUTS_TZ` | Existing `TZ` | Local training calendar time zone |
| `GRA_WORKOUTS_DASHBOARD_URL` | unset | Optional local dashboard origin for planner links, such as `http://192.168.1.20:2000` |
| `GRA_WORKOUTS_TIMEOUT` | `15` | Garmin workout API timeout in seconds. Interactive SDK sign-in uses SDK timeouts |
| `GRA_WORKOUTS_COOLDOWN` | `300` | Minimum cooldown after rate limiting in seconds, extended by Garmin's Retry-After when available |
| `GRA_WORKOUTS_BATCH` | `30` | Maximum number of workouts in one approved plan |

Configuration and authentication errors are reported in the workout integration. They do not affect the official Garmin data worker. Account challenges must be resolved through Garmin.

## Planner and ChatGPT

Open **Agenda** in the main navigation. Today is highlighted. The week and month views show managed occurrences, local rest days, ready-to-publish plans, and matched activities. Each entry has a text status such as scheduled, completed, optional, missed or local only. Completed activities show their stored distance, duration, pace or speed and heart rate. A planned-versus-completed summary per sport appears above the calendar. The month view keeps entries compact. **Analyse** links open a stored ChatGPT analysis. Use **Garmin-agenda ophalen** to read the live calendar. Other workouts appear read-only. You can build, edit, duplicate or schedule a reusable definition with the planner.

The planner reuses a managed Garmin workout when the name, sport, activity variant, and executable steps match. The name comparison ignores case and repeated spaces. Changes to time, distance, repeats, or targets keep workouts separate. Garmin keeps the reusable template's description. Open a scheduled occurrence in the planner to read its own description, purpose, and notes. The library groups older equivalent templates in one row. Existing calendar entries still open their original workouts.

Open a managed or locally scheduled workout from the calendar, select **Verwijderen uit agenda** in its details, and confirm the removal. The planner removes the occurrence after confirming it in Garmin Connect, or immediately after a local cancellation. Reusable workouts and publication history remain available. Linked completed activities, external workouts, and events have no calendar removal action.

Ask ChatGPT to remember your usual training week. The routine is stored with the existing SQLite data and can be retrieved in new chats. Updating one weekday preserves the others. The routine provides planning preferences and makes no calendar changes by itself.

An explicit request to make your weekly schedule or put a workout in Garmin is sufficient from ChatGPT. A request to suggest something or show a preview is a proposal. You can still review and publish a draft from the website. Removal previews created by ChatGPT and reusable definition deletions use the dashboard confirmation phrase.

To replace a planned run on one day, ask ChatGPT to replace that occurrence. The integration first verifies the replacement on the same calendar date and then removes the original occurrence. Both reusable definitions remain in the library. Existing Garmin Coach or externally managed events remain protected.

Plans publish in groups of up to three workouts. ChatGPT continues the same operation until it reports an outcome for every date. A retry preview uses only the failed or unfinished entries. Rest days and cross-training such as rowing appear in the local planner. If a workout is created but scheduling fails, a retry reuses the known workout ID. If Garmin might have accepted a timed-out upload, the server searches for its private ownership marker and checks the stored workout before reuse. An unresolved upload remains uncertain and blocks another upload of the same content. A calendar occurrence of uncertain ownership can be reported as present and stays protected from removal and moves.

Garmin Compose session status and planner progress are local. Successful remote reads verify Garmin Connect state at the recorded time. The server reports watch synchronization as unknown. Garmin Coach and Daily Suggested Workout visibility depends on what the Garmin calendar returns.

When the full workout distance can be determined from the steps and their targets, publication sends that distance to Garmin. Scheduling a managed workout again can also fill in missing distance metadata on the existing Garmin workout. The publication result includes `estimated_distance_m` and `garmin_estimated_distance_m` for these workouts. A null Garmin value means Garmin returned no usable distance during verification.

## MCP tools

- `get_workout_management_status` reports local session, dependency, and operation status. It is also available when the feature is disabled.
- `get_weekly_training_routine` and `save_weekly_training_routine` read and update the athlete's saved weekday preferences.
- `preview_running_workout` and `preview_training_plan` validate one proposed workout or a dated batch without publishing.
- `create_running_workout` publishes an undated reusable workout. `create_and_schedule_running_workout` publishes and schedules a dated workout.
- `get_workouts`, `get_workout_details`, and `get_scheduled_workouts` read Garmin Connect workout details.
- `compare_planned_training` reads local planned-versus-completed comparisons and identifies inferred matches.
- `preview_workout_change` prepares an exact action. `schedule_workout`, `reschedule_workout`, `update_workout`, `unschedule_workout`, and `delete_workout` execute the corresponding approved action.
- `replace_scheduled_running_workout` changes one managed calendar occurrence on its original date and keeps the original reusable workout.
- `publish_training_plan` starts the requested batch. `continue_training_plan` advances the next group. `get_workout_operation` checks progress. `preview_training_plan_retry` prepares a retry of the remaining entries.

Use times in seconds, distances in metres, heart rate in beats per minute, power in watts, and cadence in steps per minute. Pace supports seconds per kilometre or `m:ss`. For example:

```json
{
  "name": "Threshold 3 × 6 min",
  "classification": "threshold",
  "scheduled_date": "2027-01-06",
  "steps": [
    {"kind": "warmup", "duration": {"type": "time", "value": 900}, "target": {"type": "pace", "low": "5:40", "high": "6:00"}},
    {"kind": "repeat", "repetitions": 3, "skip_last_recovery": true, "steps": [
      {"kind": "run", "duration": {"type": "time", "value": 360}, "target": {"type": "pace", "low": "4:35", "high": "4:45"}},
      {"kind": "recovery", "duration": {"type": "time", "value": 180}}
    ]},
    {"kind": "cooldown", "duration": {"type": "time", "value": 600}}
  ]
}
```

This example has 49 minutes of programmed time with two recoveries. Set `skip_last_recovery` to false if another recovery is intended. Repeat groups can have several child steps. Nested repeat groups require separate top-level groups. A manual lap-button step has an unknown total duration. The preview labels estimated distance or timing separately from exact totals. Local purpose and notes stay in Run Analyzer.

Examples to use in ChatGPT:

- “Remember my usual week. Sunday is my long run and Monday is rowing or an easy run.”
- “Make my training schedule for next week.”
- “If today is free, put an easy run in Garmin.”
- “Replace today's planned run with an easy endurance run.”
- “Preview 3 × 8 minutes around 4:40/km. Show the planned duration and give me the approval link.”
- “Publish and schedule the workout I just approved.”
- “Show my planned workouts next week and preview moving Wednesday's managed workout to Thursday.”
- “Preview a four-week plan with Tuesday and Friday as rest days.”
- “Compare the completed workout with my plan.”

## Completion evidence

The official activity workout association provides a workout name and step definitions. The planner requires both a matching name and a compatible step structure, plus a unique matching activity for the occurrence. Inferred matches are labeled. A calendar date by itself does not establish a match. Existing FIT lap analysis shows recorded tempo, power, heart rate, and planned ranges when the laps can be matched. Historical occurrences keep the definition that was stored at scheduling time.

The deployment uses a transactional additive SQLite migration. Existing activities and health records stay in place, with no historical reimport.

## Opt-in test on Garmin and the Fenix 8

1. Authenticate and run `workouts check`.
2. Preview a clearly named test workout, such as a short warm-up, two work intervals with a recovery, and a cool-down. Select an explicit date.
3. Check the target units, timing and rest count in the authenticated planner. Approve and execute the preview.
4. Verify the workout ID and occurrence ID in the result. In Garmin Connect, open both the workout and the selected calendar date.
5. Synchronize the Fenix 8 from Garmin Connect. Check the workout on the watch, including work and recovery steps and target alerts.
6. To clean up, preview removing the specific calendar occurrence and type its requested confirmation. Verify it is removed.
7. Preview deleting the test workout, type the requested workout ID confirmation, and verify that it is absent from the library.

Development and CI use synthetic responses. Completion of these steps is the evidence for Garmin Connect compatibility and watch synchronization on your account.
