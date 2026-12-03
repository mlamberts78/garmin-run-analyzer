# Garmin Training Hub

Garmin Training Hub is a private, single-user training dashboard and MCP server for interactive coaching in ChatGPT Work. It polls the official Garmin Connect Personal API, stores activity summaries, enriches runs with FIT data, and saves privacy-filtered run reports as JSON. SQLite keeps the history, retry state, and deduplication records.

## First run

Clone the repository and work from that directory. Create your local Compose file from the example once.

```sh
install -m 600 docker-compose.yml.example docker-compose.yml
sudo install -d -o 10001 -g 10001 -m 0700 data
```

Fill in `GARMIN_API_KEY` in `docker-compose.yml`. Configure the tunnel credentials in `.env`, then start the analyzer, dashboard, MCP server, and tunnel together. [Tunnel setup](docs/mcp.md#start-on-rocky)

```sh
docker compose up -d --build
docker compose logs -f analyzer
```

On the first start, the analyzer loads 42 days of summaries. The database, exports, and Garmin session files live in the checkout's `data/` directory. Git and the Docker build context exclude that directory. If you already use a Docker named volume, copy its data before switching your local Compose file. [Migrate the named volume](docs/runbook.md#migrate-from-the-docker-named-volume)

Open `http://<server-private-ip>:2000` from your local network or use your Cloudflare Access hostname. On the Docker host, use [127.0.0.1:2000](http://127.0.0.1:2000). [Private dashboard](docs/runbook.md#private-dashboard)

## What happens after a run

For on-demand coaching, ask ChatGPT Work for your latest run. The MCP tool checks Garmin after your watch syncs, including between scheduled polls. [Connect ChatGPT Work to Garmin via MCP](docs/mcp.md)

The same plugin can retrieve daily health, 90-day history, personal recovery baselines, and health measurements around a stored activity. After upgrading, refresh the existing plugin's tools in ChatGPT. [Health tools and availability](docs/mcp.md#daily-health-and-recovery)

Use **Systeem → Geschiedenis importeren → 3 jaar importeren** once to fill the local archive with activity summaries and available daily health data. Open **Gezondheid** for recovery, sleep, and body composition. **Nu bijwerken** refreshes recent health. Open **Prestaties** for steady-run comparisons, VO₂max, and recorded threshold history. [Dashboard guide](docs/runbook.md#private-dashboard)

The **Dashboard** starts with today's planned workouts and the next Garmin event. It compares weekly distance with your personal range from recent running weeks and combines recovery, five Friel running zones, recent trends, the latest run, and the Garmin calendar. **Training** adds extended periods, historical comparisons, and Garmin load. **Activiteiten** contains the complete activity history. **Systeem** shows synchronization, imports, and tunnel diagnostics. [Athlete settings](docs/runbook.md#athlete-settings)

The optional **Agenda** (training planner) supports reusable running and cycling workouts, local rowing sessions, saved athlete preferences, and Garmin events with race goals. ChatGPT can read the coaching context and preview or publish a batch of dated workouts. [Workout setup](docs/workouts.md) · [Multisport planner](docs/workout-planner-v2.md)

An optional Garmin Connect calendar export adds upcoming workouts to **Training** and the **list_planned_workouts** MCP tool. [Set up the Garmin calendar](docs/runbook.md#upcoming-garmin-workouts)

1. **Garmin Connect** receives the activity when your watch syncs. The analyzer checks Garmin every 15 minutes by default. It imports each new run and calculates the available measurements, trends, and training comparisons locally. Garmin can take longer to make the FIT file available. The analyzer retries delayed data and can publish a partial report if data is still missing.
2. **Activiteiten** shows the newest discovered run and lets you choose **Nu synchroniseren** after your watch syncs. **Recente activiteiten** shows runs, walks, rowing sessions and other Garmin activities. Open an activity for its import status and available measurements, laps, and recording charts. Runs also offer pace analysis and JSON download. Virtual runs and treadmill runs are labeled by their Garmin activity type. Training analyses are completed automatically, also for historical activities. Open **Status → Garmin-imports** to follow their progress or import more history.

## Commands

For commands against an active service, use `docker compose exec analyzer garmin-run-analyzer <command>`. With the service stopped, use `docker compose run --rm analyzer <command>`.

| Command | Behavior |
| --- | --- |
| `doctor` | Checks configuration, private directories, key readability, and the local database. |
| `doctor --online` | Also checks Garmin authentication and a read-only activity list request. |
| `preview --latest` | Fetches the latest qualifying run inside the lookback and prints one sanitized JSON document. |
| `diagnose-weight --date YYYY-MM-DD` | Checks Garmin weigh-in responses for one date and prints shapes, counts, field presence and safe error codes. |
| `bootstrap --days 42` | Initializes or extends local summary history and preserves the existing listing watermark. |
| `once` | Runs listing, import and export. |
| `watch` | Repeats the cycle on the configured interval. The Compose file uses `watch --bootstrap-if-needed` to initialize an empty database. |
| `status` | Shows the poll watermark, worker condition, dashboard requests, recent operational errors, and tunnel readiness. |
| `health` | Checks worker liveness, listing freshness, and upstream degradation locally. |
| `dashboard` | Serves the dashboard at port 2000 for local or authenticated proxy access. |
| `mcp` | Serves authenticated, read-only run tools for the private OpenAI tunnel. |

Exit codes are 0 for success, 1 for operational failure, 2 for invalid CLI usage, 3 when a requested run is absent, and 130 on interrupted one-shot commands. Operational errors go to stderr. `once` can return 1 after committing independent successful work.

## Development and reference

Use Python 3.12 and uv. The lock pins runtime and development packages. Tests use mocked HTTP and FIT binaries generated by Garmin's encoder.

```sh
uv sync --locked --extra dev
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync pytest
```

- [Architecture and payload calculations](docs/architecture.md)
- [Verified Garmin API and FIT mapping](docs/garmin-api.md)
- [Configuration, operations and acceptance gates](docs/runbook.md)
- [ChatGPT Work coaching prompt in Dutch](docs/chatgpt.md)
- [Payload schema](docs/payload.schema.json) and [synthetic JSON example](docs/examples/run.json)
- [Local verification record](docs/verification.md)

Data provided by Garmin. Derived values are calculated locally. Garmin does not endorse this project.
