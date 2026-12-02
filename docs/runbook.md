# Linux runbook

## First start

Use Docker Engine and Docker Compose v2. Clone this repository anywhere you normally keep your projects, then run the commands from the checkout.

```sh
git clone https://github.com/mlamberts78/garmin-run-analyzer.git
cd garmin-run-analyzer
install -m 600 docker-compose.yml.example docker-compose.yml
```

Edit `docker-compose.yml`. Put your Garmin Personal API key under `GARMIN_API_KEY` and choose a password for `DASHBOARD_PASSWORD`. The template has empty credential fields and Git ignores the local copy. Keep the local file private. These values are passed to their respective containers and can be read by anyone with Docker administration access. Use `docker compose config --quiet` to validate the file without printing credentials. When entering a literal dollar sign in a Compose value, write it as `$$`. [Garmin Personal API key portal](https://connect.garmin.com/app/settings/personalApiToken) · [Compose interpolation](https://docs.docker.com/reference/compose-file/interpolation/)

Set up the private tunnel and its `.env` credentials before starting the application. [Tunnel setup](mcp.md#start-on-rocky)

```sh
docker compose up -d --build
docker compose logs -f analyzer
```

An empty Docker volume triggers a local bootstrap of the last `HISTORY_DAYS` days. The default is 42. Bootstrap stores summaries. It runs once after a successful listing. Normal polling then detects new activities and imports FIT detail. Docker retains the database and exports in the named `data` volume when you stop or recreate the containers.

```sh
docker compose ps
docker compose exec analyzer garmin-run-analyzer status
```

The status should show an initialized database and a healthy worker after the first successful listing. To compare a live FIT with Garmin Connect, run `docker compose exec -T analyzer garmin-run-analyzer preview --latest`. Confirm the time offset, timer/moving/elapsed time, distance, cadence, laps and available metrics.

## Private dashboard

Open `http://<server-ip>:2000` from any machine on your local network, or use [127.0.0.1:2000](http://127.0.0.1:2000) on the Docker host. A server hostname also works if your network resolves it. Sign in as `analyzer` with `DASHBOARD_PASSWORD`. Docker publishes port 2000 on the host's interfaces. If the host has a firewall, allow TCP port 2000 from your LAN. Keep the HTTP dashboard on your trusted local network. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)

An HTTPS reverse proxy or Cloudflare Tunnel can forward to the local HTTP dashboard on port 2000. Preserve the browser-facing hostname in the upstream `Host` header so the dashboard can verify form submissions. In Cloudflare, leave **HTTP Host Header** at its default or set it to the public hostname. [Cloudflare origin parameters](https://developers.cloudflare.com/tunnel/reference/origin-parameters/#httphostheader)

Open **Activities** for **Latest run**, **Sync now** and the recent activity list. Choose **Sync now** after Garmin Connect has received the activity. The worker runs its normal discovery and import checks between scheduled polls. Sync requests remain queued during Garmin backoff.

Open **Status** for worker health, recent errors, and import requests. The **MCP tunnel** card shows the latest 15-second readiness check and the last time an MCP tool returned a run report. Refresh the page to see new results. A running tunnel can show as unreachable until its internal readiness listener is enabled in the local Compose file. [Tunnel setup](mcp.md)

Choose **Garmin imports → Import history → Import activities** to load activity summaries for the previous 42, 90, 180 or 365 days. This also updates older run labels when Garmin reports a specific type such as virtual running. The request can restore previously pruned summaries and protects the normal discovery watermark. Refresh to see the selected period, the number added or the latest error. If Garmin rejects the request, the worker retains it for retry.

**Recent activities** includes every listed sport with a valid start time. New activities enter the detail queue during a poll or after **Sync now**. Weekly run totals include only running activities.

Use **Garmin imports → Fetch activity details** to queue existing summaries in bulk. If the remaining summaries are all runs, the button reads **Fetch run details**. To prioritize one activity, open it and choose **Fetch activity details** or **Retry run import** under **Import status**. An idle worker checks for requests every two seconds. Remaining imports and automatic retries continue during scheduled polls. Refresh to see available heart rate and power charts, laps and time series. Run detail pages also plot pace. Use the pointer or arrow keys to inspect a sample. The activity page shows the latest known error and retry time when available.

**Full** for other sports requires Garmin details and usable FIT laps or recording samples. Activities with unavailable files or unsupported FIT sessions can remain **Partial**. Only supported measurements are retained, and the FIT reader currently supports single-session recordings. Filter **Recent activities** by data quality to review the queue or find complete reports.

To use a different dashboard host port, edit the first number in `2000:2000`.

## Health dashboard

Open **Health** in the dashboard navigation. Select a date and a history period of 7, 14, 28 or 90 days. **View** shows saved measurements and **Sync health** asks the worker to fill or refresh that range. **Health sync status** shows whether the request is queued, running, paused or finished. Expand **Data coverage by dataset** for saved, empty, waiting, unchecked and failed days, plus the latest saved date in the selected window. History datasets cover the selected range. Single-day datasets are requested for the selected date. Refresh the page to see current progress. Paused requests resume after Garmin backoff or the current work budget.

The page shows the available HRV, resting heart rate, sleep, Body Battery, stress, activity and other wellness measurements from the same private cache as MCP. Trend charts use separate scales for nightly HRV, sleep duration and Garmin's resting-or-minimum heart rate. **Daily readings** provides the underlying dates and values. Dashes indicate unavailable measurements. Today's totals can still change.

Select a measurement to open its history. Hover over a point, tap it or use the arrow keys to see its date and value. Click a point, tap it again or press Enter to open the corresponding day. Dashes connect measured days across gaps, and the daily table keeps the missing dates visible. Nightly HRV shows the rolling average and available Garmin baseline limits. Sleep bars show phase durations. Intraday heart rate and Body Battery show timestamps and retain recording gaps, with links to activities on that date.

**Latest saved weigh-in** shows the most recent saved weight on or before the selected date and available body composition for that day. **Sync health** rechecks weigh-ins across the selected period, including dates previously reported empty. The analyzer starts with the official Garmin SDK's daily summaries, checks individual entries for gaps, and tries the latest-reading summary when no measurements are found. It keeps the latest valid observation for each metric, which can come from different weigh-ins on the same day. **Body composition** links to history for weight, body fat and muscle mass. The charts leave gaps for measurements Garmin did not provide.

If a weigh-in visible in Garmin Connect is missing here, pick its date and run `docker compose exec -T analyzer garmin-run-analyzer diagnose-weight --date YYYY-MM-DD`. The output shows each request's response shape, counts, recognized field presence and any error codes. It omits measurement values, raw responses and credentials. The command leaves the health cache unchanged. If an active sync holds the worker lock, wait for that request to finish and retry the check. Garmin Connect's **Health Stats → Weight** page also supports exporting weight records as CSV. [Garmin weight export](https://support.garmin.com/en-SG/?faq=W1TvTPW8JZ6LfJSfK512Q8)

## Training comparisons

**Training → Week → Weekly training** shows this week and the preceding seven calendar weeks. Select a week to open its totals by sport and activity links. **Similar runs** links to matches in the preceding 42 days of the same Garmin run type, within 20% in distance and 10 bpm in average heart rate. The table shows available elevation gain and links to Health for each day.

**Training load comparison** sums Garmin's available activity scores and shows how many activities supplied a score. It compares a day with the prior 14 days, or a week or month with up to six preceding periods. The typical reference is the median of at least two comparable periods with full score coverage. For an ongoing period, earlier periods are cut off after the same number of calendar days at the same local time. Shorter periods, periods outside saved history, and periods with missing scores are marked in the table. These totals use individual Garmin Exercise Load scores. [Garmin Training Load reference](https://support.garmin.com/en-SG/?faq=SEkNpdGyhR917js0qQL3Q6)

Run details and the Training activity list show **Low**, **Typical**, **High** or **Very high** once at least eight earlier runs have a score in the preceding 90 days. The rating uses the run's position in the personal distribution, with percentile boundaries at 25, 75 and 90. Ties use their midpoint rank. Run details also show the difference from the personal median. Use **Status → Import activities** to retrieve available scores for older activities.

On an activity, select **Fetch training analysis** and refresh the page after the worker finishes. Time in each zone uses valid, timed heart rate samples and the current Garmin sport profile (or the configured default). The report shows its zone lookup time and sample coverage. Workout comparisons show plan steps and any FIT laps linked by the recorded workout step index. Automatic laps lacking a matching index are left out of the comparison. A FIT file or Garmin workout may be unavailable for an activity, including on earlier imports. Refresh a queued request to see progress or Garmin backoff.

## Upcoming Garmin workouts

1. In Garmin Connect on the web, open **Calendar → ⋯ → Publish Calendar** and copy the export URL. Treat the URL like a password because anyone with the link can read the published entries. [Garmin calendar sharing](https://support.garmin.com/en-CA/?faq=UVAoDoRAgl1d75WQc4aGEA)
2. Set `GARMIN_CALENDAR_URL` to that URL in the ignored `.env` file next to your local `docker-compose.yml`.
3. If you already have a local Compose file, add the following line under `environment:` for both the `dashboard` and `mcp` services. The example Compose file already includes it.

   ```yaml
   GARMIN_CALENDAR_URL: ${GARMIN_CALENDAR_URL:-}
   ```

4. Run `docker compose config --quiet` and `docker compose up -d --build`. Open **Training** on the current week to see the upcoming seven days, including today. Refresh the existing ChatGPT connection to discover `list_planned_workouts`. [Refresh the ChatGPT connection](mcp.md#refresh-an-existing-garmin-connection)

Garmin publishes up to 30 days of scheduled workouts and events. The analyzer reads dates and titles. Run Coach entries appear when Garmin includes them in the export. For workout steps and targets, use Garmin Connect. Each service refreshes the feed on demand after five minutes. Following a failed refresh, the previous snapshot can appear with its fetch time for up to one day. The calendar URL stays in the server configuration. Calendar data is cached in memory.

## Calendar summaries

Open **Training** and select **Day**, **Week** or **Month**. Select a date to choose its calendar period. Weeks start on Monday in the configured time zone. Activities count toward the date they started. The summary includes all stored sports, run distance, timer time, elevation gain, training load and links to individual activities. Daily totals link to the corresponding **Day** view.

**Heart rate zone time** sums measured duration per zone from saved activity analyses. The coverage count shows which share of activities contributed. Expand **By Garmin zone profile** to see groups with the same sport profile and bpm thresholds. **Fetch zone time** queues the activities with missing coverage. The worker reuses the saved Garmin zone settings, reads the FIT recordings and keeps any saved workout comparison. Refresh the page to follow the queue. Garmin backoff can delay the remaining imports.

**Sync health** fills the exact selected week or month through the current date. **All health measurements** lists available values and measured-day counts. Steps, step distance, active calories and intensity minutes are totaled. Weight, body fat, muscle mass, VO₂max and Garmin HRV reference values show their latest available measurement within the period. Other numeric measurements show available-day averages. Open **Health details** for individual readings.

## Operation and recovery

- `docker compose logs -f analyzer` follows the worker log. Use `docker compose logs -f dashboard` for the web service.
- When the dashboard cannot read data or save a request, the page and the dashboard log show a diagnostic code. For a history or detail request that remains pending beyond the poll interval, check the run page and analyzer log for errors.
- `status` includes unclaimed dashboard requests, queued historical imports, the last complete listing, gaps in data coverage, errors, and tunnel status. `doctor` checks the configuration and database. Add `--online` for an authenticated Garmin list check. If a one-shot command reports `worker_lock_busy`, retry after the active cycle.
- `fit_timeout` means the local FIT subprocess exceeded its time limit. The worker retries pending imports according to their backoff and may publish a partial report after the import grace period. The dashboard keeps recent errors for reference after a successful retry.
- `health` checks worker liveness and listing freshness. Docker Compose reports an unhealthy service. The restart policy acts on process exit. Check status and logs if the worker repeatedly fails.
- To rotate a key or password, update the value in `docker-compose.yml` and run `docker compose up -d`. The token cache is scoped to the Garmin key. Revoke the old credential after verifying the replacement.

## Update

Run `git pull --ff-only` from the checkout and keep your local `docker-compose.yml` and credentials. If the file still has `profiles: [mcp]`, remove that line under both `mcp` and `mcp-tunnel`. Make sure the `mcp-tunnel` environment includes `HEALTH_LISTEN_ADDR: ":8080"` for the dashboard status card.

For older installations that lack the MCP services, copy them and the top-level `networks` from `docker-compose.yml.example`. Add the `&garmin-api-key` anchor to the analyzer key as shown in the example and configure the tunnel credentials. Remove any obsolete `DELIVERY_MODE` and `SMTP_*` entries. [Tunnel setup](mcp.md#start-on-rocky)

Run `docker compose up -d --build` to start all four services. The database upgrade runs automatically and retains run reports.

## Backup and restore

Stop the services and finish all one-shot commands before saving the database and its write-ahead log together. This backup also contains exports and the saved prompt when present. The included SQLite files and exports contain personal run data.

```sh
docker compose stop
mkdir -p backups
(umask 077; docker compose run --rm --no-deps -T --entrypoint sh analyzer -ec '
  cd /data
  set -- analyzer.sqlite3
  for item in analyzer.sqlite3-wal exports coaching-prompt.md mcp-last-report-at \
    .enrichment-request .enrichment-request.processing .history-request-* \
    .sync-request .sync-request.processing .run-retry-* .health-request-* .training-request-* .zone-request-*; do
    if [ -e "$item" ]; then set -- "$@" "$item"; fi
  done
  tar -cf - "$@"
' > "backups/state-$(date -u +%Y%m%dT%H%M%SZ).tar")
docker compose up -d
```

Back up your private Compose file separately. To restore a trusted backup, inspect it with `tar -tf`, and use an empty volume with the services stopped. Replace the archive path in this example.

```sh
docker compose run --rm --no-deps -T --entrypoint sh analyzer -ec '
  cd /data
  test ! -e analyzer.sqlite3
  test ! -e exports
  test ! -e coaching-prompt.md
  umask 077
  tar -xf - --no-same-owner
' < backups/state-YYYYMMDDTHHMMSSZ.tar
docker compose run --rm analyzer doctor
docker compose up -d
```

For a rollback across a database schema change, restore a compatible backup with the earlier app image.
