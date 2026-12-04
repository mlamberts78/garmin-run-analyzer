# Linux runbook

## First start

Use Docker Engine and Docker Compose v2. Clone this repository anywhere you normally keep your projects, then run the commands from the checkout.

```sh
git clone https://github.com/mlamberts78/garmin-run-analyzer.git
cd garmin-run-analyzer
install -m 600 docker-compose.yml.example docker-compose.yml
sudo install -d -o 10001 -g 10001 -m 0700 data
```

Edit `docker-compose.yml`. Put your Garmin Personal API key under `GARMIN_API_KEY`. The template has empty credential fields and Git ignores the local copy. Keep the local file private. These values are passed to their respective containers and can be read by anyone with Docker administration access. Use `docker compose config --quiet` to validate the file without printing credentials. When entering a literal dollar sign in a Compose value, write it as `$$`. [Garmin Personal API key portal](https://connect.garmin.com/app/settings/personalApiToken) · [Compose interpolation](https://docs.docker.com/reference/compose-file/interpolation/)

Set up the private tunnel and its `.env` credentials before starting the application. [Tunnel setup](mcp.md#start-on-rocky)

```sh
docker compose up -d --build
docker compose logs -f analyzer
```

An empty `data/` directory triggers a local bootstrap of the last `HISTORY_DAYS` days. The default is 42. Bootstrap stores summaries. It runs once after a successful listing. Normal polling then detects new activities and imports FIT detail. The analyzer, dashboard, and MCP server share `./data:/data:z`. The containers run as UID and GID `10001`, so create the directory with the owner and mode shown above. The `:z` suffix applies a shared SELinux label on hosts such as Rocky Linux so all three services can access the directory. All container paths still use `/data`. [Docker bind mounts and SELinux](https://docs.docker.com/engine/storage/bind-mounts/#configure-the-selinux-label)

```sh
docker compose ps
docker compose exec analyzer garmin-run-analyzer status
```

The status should show an initialized database and a healthy worker after the first successful listing. To compare a live FIT with Garmin Connect, run `docker compose exec -T analyzer garmin-run-analyzer preview --latest`. Confirm the time offset, timer/moving/elapsed time, distance, cadence, laps and available metrics.

## Private dashboard

Open `http://<server-private-ip>:2000` from your trusted local network, or use [127.0.0.1:2000](http://127.0.0.1:2000) on the Docker host. A local hostname such as `rocky.lan` also works. The dashboard has no built-in login. Keep port 2000 private at the router and firewall. For remote access, Cloudflare Access handles sign-in and the tunnel connects to the dashboard from the Docker host or a private network address. Preserve the browser's hostname in the upstream `Host` header so form submissions match the browser's origin. Garmin Connect and the MCP tunnel use their own authentication. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)

Open **Activiteiten** for **Laatste hardlooptraining**, **Nu synchroniseren** and the recent activity list. Choose **Nu synchroniseren** after Garmin Connect has received the activity. The worker runs its normal discovery and import checks between scheduled polls. Sync requests remain queued during Garmin backoff.

Open **Status** for worker health, recent errors, and import requests. The **MCP-tunnel** card shows the latest 15-second readiness check and the last time an MCP tool returned a run report. Refresh the page to see new results. A running tunnel can show as unreachable until its internal readiness listener is enabled in the local Compose file. [Tunnel setup](mcp.md)

Choose **Status → Geschiedenis importeren → 3 jaar importeren** once to scan activity summaries and available daily health data across the preceding three calendar years. The worker processes 90-day activity blocks and up to 30 days of health summaries at a time. It keeps existing records and the regular activity discovery watermark. It skips cached health days, including days that Garmin confirmed were empty. The page shows checked activity days and health coverage by dataset. The worker resumes after a restart or rate limit. If datasets remain unchecked after the scan, **Ontbrekende gegevens opnieuw proberen** revisits incomplete work. Activity FIT details are available on request. Health history covers daily summaries, HRV summaries, sleep, VO₂max and weigh-ins. Intraday data uses individual date requests. Availability depends on what Garmin returns.

The default `RETENTION_DAYS=0` keeps the local archive. If you have an explicit positive setting on the analyzer service, set it to `0` to keep records indefinitely. Positive values expire records based on when they were fetched, discovered, or processed locally. The setting does not affect what Garmin retains.

**Recente activiteiten** includes every listed sport with a valid start time. Choose **Sport** to show one sport. The list offers the sports found in your stored history and leaves out columns without measured values, such as pace for other sports. New activities enter the detail queue during a poll or after **Nu synchroniseren**. Weekly run totals include only running activities.

The worker enriches existing summaries automatically after new imports, newest first, in bounded batches that respect Garmin backoff. **Garmin-imports → Trainingsanalyse** shows the eligible, processed and remaining activities, temporary failures and the next retry time. To prioritize one activity, open it and choose **Activiteitsdetails ophalen** or **Loopimport opnieuw proberen** under **Importstatus**. An idle worker checks for requests every two seconds. Remaining imports and automatic retries continue during scheduled polls. Refresh to see available heart rate and power charts, laps and time series. Run detail pages also plot pace. Use the pointer or arrow keys to inspect a sample. The activity page shows the latest known error and retry time when available.

Choose **Naar grafieken** on an activity to jump to the recorded timeline. Runs show cadence in steps per minute and can include a **Loopdynamiek** section for step length, ground contact time, vertical oscillation, and vertical ratio. Cycling charts use speed in km/h and cadence in rpm. Rowing charts use pace per 500 m and stroke rate in strokes per minute. Heart rate, power, and elevation appear where recorded and relevant. The charts leave gaps where readings are missing.

**Volledig** for other sports requires Garmin details and usable FIT laps or recording samples. Activities with unavailable files or unsupported FIT sessions can remain **Gedeeltelijk**. Only supported measurements are retained, and the FIT reader currently supports single-session recordings. Filter **Recente activiteiten** by data quality to review the queue or find complete reports.

To use a different dashboard host port, edit the first number in `2000:2000`.

## Health dashboard

Open **Gezondheid** and choose **Dag**, **Week**, **Maand**, or **Archief**. Weeks start on Monday in the configured time zone. **Vorige**, **Volgende**, **Vandaag**, and the date picker move through calendar periods. Week and month panels show averages, totals or latest values, together with the number of measured days. Graph points and daily table rows open the underlying date. **Archief** lists every month with saved data, including measurements older than 90 days. Open it from a measurement page to find months containing that measurement.

**Nu bijwerken** checks recent health for the last seven days through today, regardless of the visible dates. Single-day datasets in this update are requested for today. Older daily details can be fetched on the corresponding measurement page with **Dagdetails ophalen**. Open **Recente synchronisatie** to see whether the recent request is queued, running, paused or finished. Expand **Dekking per gegevenssoort** for saved, empty, waiting, unchecked and failed days, plus the latest saved date in the selected window. Paused requests resume after Garmin backoff or the current work budget.

The page shows the available HRV, resting heart rate, sleep, Body Battery, stress, activity and other wellness measurements from the same private cache as MCP. Trend charts use separate scales for nightly HRV, sleep duration and Garmin's resting-or-minimum heart rate. **Dagelijkse metingen** provides the underlying dates and values. Dashes indicate unavailable measurements. Today's totals can still change.

Select a measurement to open its history. Hover over a point, tap it or use the arrow keys to see its date and value. Click a point, tap it again or press Enter to open the corresponding day. Dashes connect measured days across gaps, and the daily table keeps the missing dates visible. Nightly HRV shows the rolling average and available Garmin baseline limits. Sleep bars show phase durations. Intraday heart rate and Body Battery show timestamps and retain recording gaps, with links to activities on that date.

**Laatst opgeslagen weging** shows the most recent saved weight on or before the selected date and available body composition for that day. **Nu bijwerken** rechecks recent weigh-ins, including dates previously reported empty. The analyzer starts with the official Garmin SDK's daily summaries, checks individual entries for gaps, and tries the latest-reading summary when no measurements are found. It keeps the latest valid observation for each metric, which can come from different weigh-ins on the same day.

Select **Lichaamssamenstelling** to compare weight, body fat and muscle mass in vertically stacked charts with the same date axis. Hover, tap, or use the arrow keys on any chart to select the same date across all three. A missing measurement is shown explicitly on that date. Use the calendar tabs and **Archief** to browse the saved weigh-in months.

If a weigh-in visible in Garmin Connect is missing here, pick its date and run `docker compose exec -T analyzer garmin-run-analyzer diagnose-weight --date YYYY-MM-DD`. The output shows each request's response shape, counts, recognized field presence and any error codes. It omits measurement values, raw responses and credentials. The command leaves the health cache unchanged. If an active sync holds the worker lock, wait for that request to finish and retry the check. Garmin Connect's **Health Stats → Weight** page also supports exporting weight records as CSV. [Garmin weight export](https://support.garmin.com/en-SG/?faq=W1TvTPW8JZ6LfJSfK512Q8)

## Training comparisons

Open **Periodes vergelijken** from **Training** or **Gezondheid**. Choose one of the shared calendar or rolling periods to see up to six consecutive periods in adjacent columns. The date picker anchors the newest column. **Vorige** and **Volgende** move by one period. The current calendar period includes the data available through today and is flagged as ongoing. The table shows run counts, distance and timer time, all-sport time and load, total and average sleep, weight, body composition, HRV, resting heart rate, stress, and steps. Health totals and averages use recorded days with the available-day count displayed. Select a column's links to open its training or health details.

**Training → Week → Weekoverzicht** shows this week and the preceding seven calendar weeks. Select a week to open its totals by sport and activity links. **Vergelijkbare hardlooptrainingen** links to matches in the preceding 42 days of the same Garmin run type, within 20% in distance and 10 bpm in average heart rate. The table shows available elevation gain and links to Health for each day.

**Vergelijking trainingsbelasting** sums Garmin's available activity scores and shows how many activities supplied a score. It uses all eligible earlier periods of the same kind in the available history, with **Meer periodes** for older rows. The typical reference is the median of at least two periods with full score coverage. Earlier periods may have different numbers of activities. For an ongoing period they are cut off after the same number of calendar days at the same local time. The table shows why periods with insufficient coverage are excluded. Totals use individual Garmin Exercise Load scores. [Garmin Training Load reference](https://support.garmin.com/en-SG/?faq=SEkNpdGyhR917js0qQL3Q6)

Activities and rated periods use the same relative scale and the displayed percentage difference rounded to one decimal. **Laag** is more than 25% below the personal median, **Gemiddeld** is from 25% below to less than 25% above, **Hoog** is 25% to less than 60% above, and **Zeer hoog** is at least 60% above. The rows in a period view share one reference. Each activity uses one personal reference from all scored activities in the preceding 90 days, across all sports, and requires at least eight earlier scores. The history import includes available activity load scores. The automatic training analysis fills in a missing score when Garmin has one.

**Belasting en herstel** shows the current week's points and usual range up to the same point in earlier weeks. It combines the weekly rating with today's cached Garmin HRV status, resting heart rate and sleep duration. The latter two use the median of the previous 28 days and require at least seven measurements each. Resting heart rate at least 5 bpm above that median and sleep at least 30 minutes shorter trigger a flag. High load with two flags or very high load with any flag prompts a rest or easy-training suggestion. The dashboard identifies missing signals and requires at least two available signals before showing a favorable assessment. The ranges and flags are local coaching heuristics. The panel links to health history for additional context. [IOC load and recovery consensus](https://bjsm.bmj.com/content/50/17/1030)

Every imported activity receives its training analysis automatically, including Garmin Coach, daily suggested and other Garmin workouts. Historical activities are completed in the background and resume after restarts. Information that Garmin confirms is unavailable is shown as such and not requested again. A temporary failure is retried automatically with an increasing delay; the activity page then offers **Nu opnieuw proberen**. Time in each zone uses valid, timed heart rate samples and the current Garmin sport profile (or the configured default). The report shows its zone lookup time and sample coverage. Workout comparisons show plan steps and any FIT laps linked by the recorded workout step index. Automatic laps lacking a matching index are left out of the comparison. A FIT file or Garmin workout may be unavailable for an activity, including on earlier imports. Refresh a queued request to see progress or Garmin backoff.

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

Open **Training** and select **Dag**, **Week** or **Maand**. Select a date to choose its calendar period. Weeks start on Monday in the configured time zone. Activities count toward the date they started. The summary includes all stored sports, run distance, timer time, elevation gain, training load and links to individual activities. Daily totals link to the corresponding **Dag** view. Choose **Sport** to limit the view to one sport from your history. Running keeps the running volume, intensity and weekly overview. Other sports show their own volume, zone time, load comparison and weekly trends with only the values Garmin measured. Personal load ratings of individual activities still compare against all sports.

**Trainingseffect** shows Garmin's aerobic and anaerobic scores from 0 to 5, per activity and as a mean and highest recorded score for the selected period. Coverage is counted separately for each score. Missing scores stay blank and recorded zeros are included. Historical activity summaries contribute any scores Garmin provides. Fetch activity details to check for additional scores from Garmin Connect or the saved FIT recording. [Garmin Training Effect](https://support.garmin.com/en-US/?faq=Vi2undejXR5Mmq662o4lO9)

**Tijd per hartslagzone** sums measured duration per zone from saved activity analyses. The coverage count shows which share of activities contributed. Expand **Per Garmin-zoneprofiel** to see groups with the same sport profile and bpm thresholds. **Zonetijd ophalen** queues the activities with missing coverage. The worker reuses the saved Garmin zone settings, reads the FIT recordings and keeps any saved workout comparison. Refresh the page to follow the queue. Garmin backoff can delay the remaining imports.

The dashboard, training periods, and running activities use Friel's original running heart rate method. Zone 2 starts at 85% and ends before 90% of the threshold. Each boundary starts at the first whole bpm that meets its percentage, with zone 5c starting above 106%. The website combines the three zone 5 subdivisions for readability. Expand the advanced details to see the original subdivisions, Garmin zone profiles, and threshold dates.

New FIT imports calculate running zone time automatically and save the heartbeat-duration histogram locally for reuse. The worker first checks a dated manual override, then the value Garmin reports for the activity. An earlier recorded threshold up to 42 days old or a profile observed within 14 days of a run can provide an explicitly estimated reference. Existing measured results remain saved, and a later recorded activity value can improve an earlier estimate. The current profile does not fill undated years of missing history. Use **Training → Garmin-zones en historische verwerking → Zonetijd ophalen** for a historical period. Requests resume on restart and use the worker's existing Garmin backoff.

The policy weighs each session by its valid FIT heart rate time. It displays the share of running covered, marks estimated references, and avoids a strong interpretation during an ongoing period, a race, a taper, or inadequate coverage. [Joe Friel's running heart-rate zones](https://www.trainingpeaks.com/learn/articles/joe-friel-s-quick-guide-to-setting-zones/)

## Athlete settings

The defaults work with existing installations. To use custom settings with an existing Compose file, copy the `x-athlete` mapping and the analyzer and dashboard environment merges from `docker-compose.yml.example`. Set the variables in `.env` or directly in the service environments. The analyzer needs the threshold override and effective date. The dashboard needs the coaching policy and targets.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `GRA_VOLUME_WEEKS` / `GRA_VOLUME_MIN_WEEKS` | `6` / `3` | Weeks to look back and minimum usable weeks for the personal distance range |
| `GRA_WEEKLY_KM` | `0` | Optional fixed planning goal in km, shown in the range details when configured |
| `GRA_WEEKLY_RUNS` | `5` | Weekly running frequency |
| `GRA_EASY_MIN_PERCENT` / `GRA_EASY_MAX_PERCENT` | `75` / `85` | Guideline for combined Z1–Z2 time |
| `GRA_ZONE_MIN_COVERAGE` | `70` | Minimum percentage of eligible running time with valid heart rate |
| `GRA_ZONE_MIN_RUNS` | `2` | Minimum number of runs with usable zone time |
| `GRA_LTHR_BPM` / `GRA_LTHR_FROM` | unset | Optional threshold in bpm and effective local date in YYYY-MM-DD |

The aerobic efficiency charts use one steady aerobic segment per run, show individual runs with a rolling median, and report a trend only when enough spread-out observations change more than their normal variation. Outdoor, indoor and trail running stay separate; **How comparisons work** lists the counts per metric and why runs were left out. They display the conditions used for matching and leave unavailable threshold pace, threshold power, and weather context blank. Recovery compares a dated observation with the previous 28 days, requiring at least seven prior measurements. The website reports coaching context from wearable data.

The weekly running range updates at the start of each local Monday. It displays the 25th to 75th percentiles of usable weekly distances in the six preceding calendar weeks by default. Weeks without saved runs and weeks with missing distances do not enter the reference. The current week is compared with the historical range as distance accumulates. This is a local distance reference. Garmin Running Tolerance uses biomechanical impact as well as running history. [Garmin Running Tolerance](https://www.garmin.com/en-GB/garmin-technology/running-science/physiological-measurements/running-tolerance/)

**Gezondheidsgegevens aanvullen** appears when the selected training period contains unchecked days. It requests those dates and reuses the saved data. **Alle gezondheidsmetingen** lists available values and measured-day counts. Steps, step distance, active calories and intensity minutes are totaled. Weight, body fat, muscle mass, VO₂max and Garmin HRV reference values show their latest available measurement within the period. Other numeric measurements show available-day averages. Open **Gezondheidsdetails** for individual readings.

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

If your local Compose file still uses `data:/data`, follow the migration below before switching to the bind mount. Run `docker compose up -d --build` to start all four services. The database upgrade runs automatically and retains run reports.

## Migrate from the Docker named volume

Run the following on the Linux Docker host from the checkout, while your local `docker-compose.yml` still uses the named volume. Finish any one-shot analyzer or workout commands first. The copy starts after `docker compose stop` has stopped the analyzer, dashboard, MCP server, and tunnel. This keeps the SQLite files and their write-ahead logs consistent. Omit `sudo` if you are already root.

```sh
(
  set -eu
  analyzer_id=$(docker compose ps -aq analyzer)
  test -n "$analyzer_id"
  source_volume=$(docker inspect --format '{{range .Mounts}}{{if and (eq .Type "volume") (eq .Destination "/data")}}{{.Name}}{{end}}{{end}}' "$analyzer_id")
  test -n "$source_volume"
  docker volume inspect "$source_volume" >/dev/null
  docker compose stop
  test ! -L ./data
  sudo install -d -o 10001 -g 10001 -m 0700 data
  docker run --rm --pull=never --network none --user 0:0 \
    --mount "type=volume,source=$source_volume,target=/source,readonly" \
    -v "$PWD/data:/target:z" --entrypoint sh garmin-run-analyzer:local -ec '
      test -z "$(ls -A /target)" || { echo "The destination data directory must be empty." >&2; exit 1; }
      cp -a --no-preserve=context /source/. /target/
    '
)
```

If the analyzer container has already been removed, identify the previous volume with `docker volume ls --filter label=com.docker.compose.volume=data`. The default project uses `garmin-run-analyzer_data`. Confirm the correct volume with `docker volume inspect`, then set `source_volume` to its name in the example instead of discovering it from the analyzer container.

The copy includes hidden files, SQLite sidecars, exports, and Garmin session tokens. It preserves ownership, permissions, and timestamps while the destination uses its shared SELinux label. The old volume remains available as a backup.

After the copy succeeds, set the shared mount in your local `docker-compose.yml` to `./data:/data:z` and remove the old top-level `data` volume declaration. If your file defines mounts per service, change each mount that uses the old volume. Keep your existing credentials and other settings, then validate and start the services.

```sh
docker compose config --quiet
docker compose up -d --build
docker compose exec analyzer garmin-run-analyzer status
```

## Backup and restore

Stop the services and finish all one-shot commands before backing up `data/`. The archive contains personal training data and Garmin session files. Keep it private.

```sh
docker compose stop
mkdir -p backups
(umask 077; sudo tar -C data -cf - . > "backups/state-$(date -u +%Y%m%dT%H%M%SZ).tar")
docker compose up -d
```

Back up your private Compose file separately. To restore a trusted backup, inspect it with `tar -tf` and prepare a new, empty `data/` directory with the services stopped. Set the archive path in this example.

```sh
docker compose stop
sudo install -d -o 10001 -g 10001 -m 0700 data
sudo sh -ec 'test -z "$(ls -A data)"; tar --numeric-owner -xpf "$1" -C data' sh backups/state-YYYYMMDDTHHMMSSZ.tar
docker compose run --rm analyzer doctor
docker compose up -d
```

For a rollback across a database schema change, restore a compatible backup with the earlier app image.
