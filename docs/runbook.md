# Installation and operations

## Prerequisites

- **Linux host with Git, Docker Engine, and the Docker Compose plugin.** Run `docker compose version` to check the plugin. The tracked Compose example builds the application with Python 3.12 and its pinned dependencies, so the host only needs the container tooling. [Install Docker Compose](https://docs.docker.com/compose/install/linux/)
- **Garmin Connect account with Personal API access.** In Garmin Connect Web, open the Personal API key page, select **Create Key**, accept the applicable terms, and choose an expiration. Copy the key before closing the dialog. If Garmin does not offer key creation for your account, resolve access with Garmin before continuing. Garmin documents self-service keys for personal use separately from its business developer program. [Personal API key page](https://connect.garmin.com/app/settings/personalApiToken) · [Garmin Personal API FAQ](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)
- **Optional integrations.** A separate Garmin Connect sign-in enables [workouts, structured events, and Garmin personal records](workouts.md#enable-and-authenticate). An [MCP client](mcp.md#connect-a-client) is only needed to use the tools outside the dashboard. A tunnel or proxy is only needed when the client cannot reach the server securely by an existing private route.

## First start

1. Clone the repository and create your private Compose file and data directory. Omit `sudo` if you are already root.

   ```sh
   git clone https://github.com/mlamberts78/garmin-run-analyzer.git
   cd garmin-run-analyzer
   install -m 600 docker-compose.yml.example docker-compose.yml
   sudo install -d -o 10001 -g 10001 -m 0700 data
   ```

   Your Compose file and `data/` are ignored by Git. The analyzer, dashboard, and MCP containers run as UID/GID `10001` and share the bind mount `./data:/data:z`. The `:z` label lets these containers share the directory on an SELinux host. SQLite, exports, cached data, and session files persist here across container updates. [Docker bind mounts and SELinux](https://docs.docker.com/engine/storage/bind-mounts/#configure-the-selinux-label)

2. Edit the analyzer's `GARMIN_API_KEY: &garmin-api-key ""` entry in your private `docker-compose.yml` and put the key between the quotes. Preserve the anchor because the MCP service references the same value. In a double-quoted Compose value, write a literal dollar sign as `$$`. Keep your private Compose file and any `.env` file out of Git and restrict access. [Configuration reference](configuration.md) · [Compose interpolation](https://docs.docker.com/reference/compose-file/interpolation/)

3. Validate and start the dashboard and worker.

   ```sh
   docker compose config --quiet
   docker compose up -d --build analyzer dashboard
   docker compose ps
   ```

   The config check should exit successfully without printing values. Both services should appear in `ps`, with the analyzer becoming healthy after its first successful Garmin listing. Targeting these two services keeps the MCP server and OpenAI tunnel out of a dashboard-only installation. The template includes all four services, so an untargeted `up` also starts the MCP server and the OpenAI tunnel, which need their own credentials.

### Verify the first sync

Open `http://<server-private-ip>:2000` on your local network or [127.0.0.1:2000](http://127.0.0.1:2000) on the Docker host. Choose **ENG** or **NLD** from the language selector. In **System**, look for the last successful Garmin check and import progress. **Activities** should show any workouts Garmin returned.

```sh
docker compose exec analyzer garmin-run-analyzer status
docker compose logs --tail=60 analyzer dashboard
```

Expect `"initialized":true`, a populated `last_successful_poll`, and `"worker":"healthy"` after bootstrap. The first successful listing imports activity summaries for the previous 42 days by default. Activity details and FIT recordings appear as the worker processes them. To try the MCP tools or Garmin workout publication, follow the linked prerequisites before starting those integrations. [Connect an MCP client](mcp.md#connect-a-client) · [Verify workout publication](workouts.md#verify-publication)

## Historical sync and enrichment

1. Sync the device with Garmin Connect. The worker checks for new activities every 15 minutes by default. Use **Activities → Sync now** to request a check between polls.
2. For older data, go to **System → Garmin imports** and start a history import for the desired window, up to three years. It checks activity summaries and available daily health data in batches and preserves the existing listing watermark. It resumes after restarts and rate limits. Garmin determines which dates and measurements are still available.
3. The worker enriches new and historical summaries in bounded batches. Check **System** for the queue, recent errors, and retries. The activity's import panel can request or retry details for one activity. After Garmin returns usable FIT data, refresh to see available laps, charts, and zone time. Coverage and partial labels explain gaps.

Health history imports daily summaries, HRV, sleep, VO₂max, and body composition where Garmin returns them. Intraday detail uses separate date requests. Use **Health → Update now** to refresh recent health or open the [health history view](user-guide.md#health-and-recovery) for a specific day. A repeating full archive import is unnecessary once the range was checked. Retry gaps using the controls shown in **System**.

## Private dashboard

The dashboard publishes port 2000 to the host and has no built-in sign-in. Keep it on your trusted LAN. For machine-local access, change the host port mapping in your private Compose file to `127.0.0.1:2000:2000`. For remote access, use an authenticated HTTPS proxy or a trusted private network. An HTTPS proxy must preserve the browser's host (including any non-default port) in the upstream `Host` header so form submissions match the browser's origin. The dashboard accepts private or loopback peers and checks origin and CSRF tokens on writes. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)

The template publishes no MCP ports. MCP has a single access token with access to the data and enabled write tools. Keep it private and share it only with trusted clients. A **read-only tool hint** describes tool behavior. It does not create a separate permission scope. Review which tools your client permits to save analyses, edit preferences, or publish or remove workouts. [MCP network access and permissions](mcp.md#security-and-permissions)

The Garmin key is in your private Compose file by default. The official bearer-token cache is under `data/`, as are the optional Garmin Connect session tokens, database, and exports. Keep Docker administrator access, backup access, and any calendar feed URL private. Anyone with a published Garmin feed URL can read its entries. A remote assistant receives returned training or health data, so its provider's data handling policies apply.

## Upcoming Garmin workouts

The optional Garmin calendar feed provides upcoming dates and titles, including suggested workouts only when Garmin includes them. See [calendar feed setup](garmin-api.md#optional-calendar-feed). The feed does not grant workout publication access.

## Operation and recovery

```sh
docker compose ps
docker compose logs --tail=60 analyzer dashboard
docker compose exec analyzer garmin-run-analyzer status
docker compose exec analyzer garmin-run-analyzer health
docker compose run --rm --no-deps -T analyzer doctor
```

`status` reports the latest successful listing, gaps and pending requests, recent errors, and worker status. `health` exits successfully when the worker is healthy. `doctor` checks local configuration, data permissions, and SQLite. Add `--online` only when you want an authenticated Garmin list check. Use `docker compose stop` to stop services without removing data. Restart the same services with `docker compose up -d analyzer dashboard`, adding `mcp` and `mcp-tunnel` only as used by your setup.

### Troubleshooting

| Symptom | What to check |
| --- | --- |
| No activities or bootstrap stays incomplete | Confirm a device sync in Garmin Connect, then check `status` and the analyzer log. For a Garmin credential error, generate a new Personal API key, replace the analyzer value in Compose, and recreate the analyzer and MCP containers you use. `doctor --online` tests the new key. Keep the same Compose anchor. |
| History is partial or a request is waiting | Review coverage and the next retry in **System**. The worker resumes after Garmin backoff. `fit_timeout` indicates a local FIT decoding timeout. The worker can retry and the report can stay partial until usable samples are available. |
| A health metric or weigh-in is missing | Check the date, Garmin Connect, and **Health** dataset coverage. Garmin often returns an empty day for devices that lack the metric or have not synced. For a weigh-in visible in Garmin Connect, run `docker compose exec -T analyzer garmin-run-analyzer diagnose-weight --date YYYY-MM-DD`. It reports counts and field presence without the values or credentials, and leaves the cache unchanged. If it reports `worker_lock_busy`, retry after the current cycle. |
| Performance charts or records are empty | Widen the date range and check the sport, environment, and sample counts. Local best efforts need eligible activity data. Garmin records also need the optional session and a successful sync. [Performance and records](user-guide.md#compare-training-and-performance) |
| Dashboard says the request origin does not match | Open a single consistent URL. With a proxy, preserve the browser's host and any non-default port. Check that authentication happens before traffic reaches the dashboard. |
| MCP times out or returns HTTP 401 or 421 | Check the route, transport, header, and upstream host. [MCP connection troubleshooting](mcp.md#troubleshooting) |
| Workouts cannot be published, or a verified workout is missing on the watch | Check `workouts status` and renew the optional Garmin Connect session if needed. Confirm the date and workout in Garmin Connect, sync the watch, and open the matching sport profile. [Verify publication](workouts.md#verify-publication) |

### Update

1. Back up your private data and local configuration. If your installation still uses a named Docker volume, follow the migration below before switching the mount.
2. From the checkout, run `git pull --ff-only`. Keep your ignored Compose file, `.env`, and `data/`. Compare the local Compose file with the updated template and apply needed changes without replacing your credentials. `docker compose config --quiet` validates the result.
3. Rebuild and restart the services you use with `docker compose up -d --build analyzer dashboard`, adding `mcp` and `mcp-tunnel` for installations using those services. Startup applies SQLite schema migrations. Verify worker status and refresh your client's tool list when MCP tools have changed.

### Backup and restore

The backup includes personal data, pending requests, exports and Garmin session tokens. Finish one-shot commands and stop all services that share `data/` so SQLite and its journal files are copied consistently.

```sh
docker compose stop
install -d -m 0700 backups
(umask 077; sudo tar -C data -cf - . > "backups/state-$(date -u +%Y%m%dT%H%M%SZ).tar")
```

Restart the same services after the backup completes. Back up your private Compose file and `.env` separately. For recovery, inspect a trusted archive with `tar -tf` and move the existing `data/` aside with the services stopped. Restore into an empty directory.

```sh
sudo install -d -o 10001 -g 10001 -m 0700 data
sudo sh -ec 'test -z "$(ls -A data)"; tar --numeric-owner -xpf "$1" -C data' sh backups/state-YYYYMMDDTHHMMSSZ.tar
docker compose run --rm --no-deps -T analyzer doctor
```

After the doctor check, restart your usual service set and verify the worker. Use a compatible backup when rolling back across a schema change. Positive `RETENTION_DAYS` can prune local records. The default `0` keeps the archive. [Retention and sync settings](configuration.md#synchronization-and-activity-import)

## Migrate from the Docker named volume

On the Linux host, finish one-shot commands and run these steps while your local Compose file still points to the named volume. The copy preserves file ownership, permissions, timestamps, SQLite sidecars, and Garmin sessions. The existing named volume remains available.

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

If the analyzer container has already been removed, use `docker volume ls --filter label=com.docker.compose.volume=data` to identify the volume. Confirm it with `docker volume inspect` and substitute its name for the discovery steps. The template project name produces `garmin-run-analyzer_data`.

After the copy succeeds, set the shared mount to `./data:/data:z` wherever the old named volume was used, remove the old top-level `data` volume declaration, and validate Compose. Start your usual services and verify the database with `status`.
