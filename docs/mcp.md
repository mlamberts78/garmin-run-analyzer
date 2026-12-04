# Garmin MCP for ChatGPT Work

The MCP server and private tunnel connect ChatGPT Work to the official Garmin Personal API through the analyzer. After your watch syncs with Garmin Connect, ask Work for your latest run. The live tool can find it between scheduled polls. The analyzer returns the same sanitized measurements, trends, laps and history as the dashboard. Work writes the coaching response in the conversation.

## Start on Rocky

1. In OpenAI Platform, create a Secure MCP Tunnel associated with the same ChatGPT workspace where you will create the plugin. Create a restricted tunnel runtime key with Tunnels Read + Use. Creating or managing the tunnel requires Tunnels Read + Manage. Keep the tunnel ID and runtime key for the next step. [OpenAI Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
2. Set up `docker-compose.yml` and the private `data/` directory from the Linux runbook. Set the Garmin key in your local Compose file. Existing installations can keep that file and move their data from the old volume before switching mounts. [First start](runbook.md#first-start) · [Migrate the named volume](runbook.md#migrate-from-the-docker-named-volume)
3. Create or edit the ignored `.env` in the checkout. Keep it accessible only to you. Generate the internal token with `openssl rand -hex 32`. Store the credentials locally using these names.

   ```dotenv
   OPENAI_TUNNEL_ID=
   OPENAI_TUNNEL_API_KEY=
   MCP_ACCESS_TOKEN=
   ```

4. Start the application and look for the MCP server and tunnel client in the service list.

   ```sh
   docker compose config --quiet
   docker compose up -d --build
   docker compose ps
   docker compose logs --tail=60 mcp mcp-tunnel
   ```

Both MCP containers use a separate Docker network and publish no ports. The tunnel client makes the outbound connection to OpenAI and supplies the internal access token on its requests to the MCP server. The MCP server receives the Garmin key and the internal access token. The tunnel runtime key stays with the tunnel client. [Tunnel client Docker configuration](https://github.com/openai/tunnel-client/blob/v0.0.21/docs/deployment/docker.md)

## Connect and test in Work

1. In ChatGPT on the web, select **Plugins → + → Add custom MCP server**. Name the plugin Garmin Training Hub, choose **Tunnel**, and select the tunnel associated with your workspace. The tunnel handles the upstream token. Select **No authentication** for the ChatGPT plugin itself if prompted. Keep the plugin private to your intended workspace. [Add a custom MCP server](https://developers.openai.com/api/docs/guides/custom-mcp-server)
2. Confirm that tool discovery lists the tools below. In a Work conversation, select the Garmin plugin and ask, “Analyseer mijn laatste run. Was mijn tempo stabiel en wat raad je aan voor mijn volgende training?” Compare the reported activity ID and date with Garmin Connect. Ask a follow-up about that same run and check the ID again.
3. Check the **PORTS** column of `docker compose ps`. `mcp` and `mcp-tunnel` must show no host port mappings. A container port by itself is not a host mapping. If the tunnel is absent from ChatGPT, check the workspace association and tunnel permissions. If it is visible but discovery fails, check the service logs and that both services use the same internal token. [OpenAI tunnel troubleshooting](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels#troubleshooting)

## Refresh an existing Garmin connection

After updating the containers with `git pull --ff-only` and `docker compose up -d --build`, open **Plugins** in ChatGPT on the web. Open the details of your existing Garmin Training Hub connection (named Garmin Run Analyzer in earlier setups) and select **Refresh**. Confirm that `list_planned_workouts` appears and is enabled alongside the activity and health tools. For an app published by your workspace, ask the workspace admin or owner to apply the update. [OpenAI instructions for refreshing plugin metadata](https://developers.openai.com/plugins/deploy/connect-chatgpt#refresh-metadata) · [Workspace app updates](https://help.openai.com/en/articles/12584461-developer-mode-and-full-mcp-connectors-in-chatgpt-beta)

Start a new Work conversation, select the Garmin plugin with `@`, and ask it to use `list_recent_activities` to list your recent training across sports. If the tool is available but returns only runs, use **Nu synchroniseren** on the dashboard for recent activities or **Status → Geschiedenis importeren → 3 jaar importeren** for older history. Check that the activities appear under **Recente activiteiten** on the dashboard and ask again.

## Tools

| Tool | Result |
| --- | --- |
| `get_latest_run` | Checks Garmin for the last seven days and returns the newest run by start time. Missing details or FIT data produce a partial report and a reason. If the live check fails, a cached result shows the last stored run with a warning. Requests within 30 seconds can reuse the latest check. The response indicates whether a ChatGPT analysis is available. |
| `list_recent_runs` | Lists up to 20 stored runs with activity ID, local start time, distance, timer time, pace and data quality. The default is five. |
| `get_run` | Retrieves a report by activity ID, including a recent live snapshot while it is waiting for the normal import. The response indicates whether a ChatGPT analysis is available. |
| `list_recent_activities` | Returns up to 20 stored activities with both the original Garmin type and the sport category. Includes speed, power, cycling cadence (rpm), and rowing stroke rate (strokes/min) when available. Filter by an exact Garmin activity type such as `walking` or `virtual_ride`. |
| `get_daily_health` | Reads Garmin health for `date` in `YYYY-MM-DD` format. The default is today in the configured timezone. Includes timestamped heart rate and Body Battery when available. |
| `get_health_history` | Reads an inclusive range from `start_date` to `end_date`, up to 90 days. Returns summaries and local statistics with sample counts. |
| `get_recovery_status` | Reads health for `date` (default today), with personal comparisons over `baseline_days` previous calendar days (default 28, up to 90). Includes the latest available sleep, Body Battery and stress values and the preceding seven calendar days of recorded training volume. |
| `get_performance_history` | Returns the Performance page analysis for `sport` (`running`, `cycling` or `rowing`) and `environment` (running `outdoor`, `indoor` or `trail`; cycling `outdoor`, `mountain` or `indoor`; rowing `indoor` or `outdoor`) between `start_date` and `end_date` (default the last 90 days, up to three years). It includes every efficiency observation, counts, exclusions, trends and limitations, and all-time and selected-period personal records with their source. Garmin records whose unit the library does not document are listed separately with their raw value. |
| `get_training_context` | Uses `activity_id` from a stored activity or a recent live run report. Returns `lookback_days` preceding calendar days (default 7, up to 90), timestamped health observations on the activity's start date, and an analysis availability flag. For other sports it includes the available stored lap and recording intervals, coverage and truncation counts, matched workout laps, and recorded heart-rate zone time. |
| `save_activity_analysis` | Saves `markdown` (up to 4,000 characters) against an imported `activity_id` and returns persistence status and ISO timestamps. A new analysis replaces the existing text and keeps its original creation timestamp. |
| `get_activity_analysis` | Returns the stored Markdown, activity ID, creation and update timestamps, and source. Distinguishes an imported activity with no saved analysis from an unknown activity ID. |
| `save_coaching_update` | Saves up to 4,000 characters of Markdown for a local calendar `week` or `month`. Supply `period`, any `date` in the period, and `markdown`. Saving again for the same period replaces its message and preserves its creation time. |
| `get_coaching_updates` | Returns the latest update by default, or up to 20 with `limit`, newest update first. Supply both `period` and `date` to retrieve one specific period. Each result includes the period start, Markdown, and ISO creation and update timestamps. |
| `list_planned_workouts` | Reads Garmin Connect calendar titles and dates for `days` local calendar days starting today (default 7, up to 30). Returns the last successful fetch time and calendar status. Requires `GARMIN_CALENDAR_URL`. [Calendar setup](runbook.md#upcoming-garmin-workouts) |

Heart-rate zone time for cycling and rowing uses the Garmin profile recorded with the local analysis. It uses Garmin's default profile when a sport profile is unavailable. The six time values start with time below zone 1, followed by zones 1 to 5. The zone result is `null` when a usable profile or recording is unavailable.

With the calendar configured, ask “What has Garmin planned for the next seven days? How do those workouts fit my recovery?” The tool returns the published schedule, including any other published events. Plans can change as Garmin updates its calendar. An empty date can mean Garmin has not published an entry.

Ask your question in ChatGPT with the plugin enabled. The server includes guidance on run identity, cached results, data gaps and follow-up questions. The dashboard's **MCP-tunnel** card shows when the MCP service last returned a run report, including a cached report. The readiness check and report timestamp measure separate events. [Optional Dutch coaching example](coaching-prompt-nl.txt)

## Saved activity analyses

After updating, refresh the existing Garmin connection as described above so ChatGPT discovers both activity analysis tools. Ask ChatGPT to analyze a run or another imported activity. After presenting its analysis, ChatGPT can save it to the same activity in Run Analyzer. If the activity is only available as a live report, wait for the local import or use **Nu synchroniseren** before saving.

Open the activity from the calendar or activity list to read or remove its saved analysis. The calendar indicates availability without showing the analysis itself. The text is stored in the local SQLite database and expires with the activity under the existing retention policy. The activity page renders the supported Markdown formatting and treats raw HTML, links, and images as text.

## Coaching updates for training schedules

Refresh the Garmin connection after upgrading and check that both coaching update tools appear. Use the same workflow in a conversation or in a scheduled Work task that has the Garmin plugin and authorization to publish workouts and save updates. [ChatGPT scheduled tasks](https://learn.chatgpt.com/docs/automations#manage-scheduled-tasks-on-the-web)

1. Review recent training progress, fitness, recovery, and upcoming Garmin race goals. Use `get_coaching_context` and the existing activity and health tools.
2. Create and publish the requested weekly or monthly schedule with the existing workout tools. Continue any in-progress batches.
3. Check the batch result with `get_workout_operation` when needed and confirm the calendar with `get_scheduled_workouts`. Identify the workouts confirmed in Garmin, local-only sessions, and any skipped, failed or unverified workouts.
4. Call `save_coaching_update` once for the scheduled period. In about 100–150 words, or less when little has changed, summarize recent progress, the actual planned focus and volume, an assessment of each upcoming Garmin race goal, and the reasons for important training choices. Report any gaps in publication so the message describes what is on the calendar. Never claim publication that was not verified.
5. After a meaningful change to an existing weekly schedule, read that week's update with `get_coaching_updates`, revise its planning information, and keep useful earlier evaluations and race goal assessments. Do not replace a complete weekly update with a short daily status, and do not save a new update when nothing meaningful changed.

The dashboard shows the update for the current training period rather than the most recently edited one: the current week, then an already planned next week, then the current month, and otherwise the most recent earlier update. It labels the applicable week or month and the time of the last edit, and links to that period in **Calendar**. A week without its own update shows the update of the month that contains its Thursday. The Events page links to the same update as the latest race goal assessment. Use **Previous** and **Next** in the calendar to see updates for other periods. Weeks start on Monday and months on the first day. ChatGPT writes the message. The hub stores it locally and renders it using the same Markdown rules as saved activity analyses.

## Daily health and recovery

| Data | Fields and limits |
| --- | --- |
| HRV | Nightly and seven-day averages, Garmin baseline limits, and Garmin status when available. The locally calculated personal baseline is the median of available previous nights. |
| Heart rate | Daily minimum, maximum, resting heart rate, Garmin's seven-day resting average, and available single-day readings. Garmin's V2 range summary may substitute the daily minimum for resting heart rate. That range value has its own key, `resting_or_min_heart_rate`. Recovery fetches the dedicated resting heart rate by day and reports its sample count. |
| Sleep | Duration, score, deep/light/REM/awake durations, naps, and available overnight respiration and SpO₂. |
| Wellness | Body Battery, stress, steps, step distance, intensity minutes, active calories, respiration and SpO₂. Garmin's single-day heart rate and Body Battery series keep the newest observation per five-minute UTC bin. |
| VO₂max | Available Garmin estimates for generic fitness, cycling and rowing. An estimate appears on the date Garmin reports it. |
| Body composition | The latest valid value per metric on each date. Weight and muscle mass are normalized to kilograms, and body fat is reported as a percentage. Each value carries its actual observation time when Garmin provides it. The history tool includes trends and sample counts for each metric. |
| Training metrics | The installed Garmin SDK 1.1.0 and the published Personal API endpoints do not expose Training Readiness, Training Status, acute training load, Load Focus or recovery time. The tools identify these as unsupported. Local training volume includes recorded timer time, run distance, activity counts and the sum of any Garmin per-activity training load scores, with contributor counts. |

`metric_definitions` identifies the units and Garmin dataset for each metric. `values` contains present values, including zero when the source reports it. `missing_metrics` lists absent measurements for a daily query. History omits individual readings and includes cached resting heart rates when available. Dataset status distinguishes `available`, `missing`, `not_requested`, `unavailable` and `stale`, with `fetched_at` for cached data. `day_in_progress` identifies today's summaries. Local history statistics use the available values in each calendar half of the range. Recovery shows a signed difference from a preceding personal median once at least three prior measurements are available. [Garmin Personal API specification](https://developer.garmin.com/gc-developer-program/personal/swagger-docs)

Training context places observations before the start, during the session, or after a known end. When elapsed duration is unavailable it reports observations at or after the start with the end marked unknown. Same-day totals and measurements without trustworthy timing stay under `whole_day_or_unknown_time`. Measurement timing and historical availability in Garmin can differ. `datasets_cached_before_start` lists any returned dataset already present in the local cache before the activity. Prior days and the activity's outcome measurements are also available.

Health queries refresh the private SQLite cache on demand. The cache refreshes today's data after five minutes, yesterday's after one hour, and older data after seven days. Missing older results are retried after a day. Recovery can need one heart-rate request per uncached date. Large or throttled requests can return partial results with a warning, and a later query continues from the saved cache. Daily dates follow the configured `TZ` and the Garmin account calendar. No health exports or extra tunnel are created.

To check the live result after upgrading, ask the Garmin plugin for today's HRV and sleep and compare their values and dates in Garmin Connect. Then ask it to combine your last run with the preceding seven days and identify which observations preceded the run. Use the usual health and activity tools in a new Work conversation after refreshing.
