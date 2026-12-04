# Garmin Training Hub

Garmin Training Hub brings your Garmin Connect activities, health trends, and training calendar together in a private dashboard you run on your own server. Use it to compare training weeks, inspect an individual session, or ask ChatGPT Work to analyze a workout alongside recent recovery data.

![Garmin Training Hub dashboard showing today's training, the coach update, recovery, the latest activity, and weekly progress](docs/screenshots/dashboard-en.png)

The dashboard opens in Dutch. Use the language dropdown in the top-right corner to choose **ENG** or **NLD**. Each browser remembers its choice.

The screenshots use synthetic data. [Dutch dashboard](docs/screenshots/dashboard.png)

## What you can do

| Open | Use it to |
| --- | --- |
| **Dashboard** | Review today's planned and completed training, the coach update for the current week, recovery signals, the latest activity of any sport, and planned-versus-completed progress per sport. |
| **Activities** | Filter by sport and open a run, ride, row, walk, or hike. Inspect recorded laps, charts, and sport-specific measurements such as cycling cadence or rowing pace per 500 m. Running reports can also be downloaded as JSON. |
| **Training** and **Performance** | Compare days, weeks, and months by volume, duration, Garmin training load and training effect. Review heart-rate zone time, running, cycling and rowing efficiency trends, recorded FTP, and personal records from Garmin Connect and calculated best efforts. |
| **Health** | Browse daily, weekly, monthly, and archived measurements. Open a metric to see its history, including available sleep, HRV, resting heart rate, and body composition. |
| **Calendar** | With the workout integration enabled, see completed activities, plan sessions, view Garmin events, and open saved analyses. |
| **System** | See what has synced, check import progress and tunnel status, and request a historical import. |

The period picker on Dashboard, Training, Health, Performance, Calendar and Compare periods offers **Day**, **Week**, **Month**, **Year**, and **Last 7, 30 or 90 days**. Use **Previous**, **Today** and **Next** to move through periods, or jump to a date. The Calendar year view links to each month.

## Install on your server

You need a Linux host with Docker Engine and Docker Compose v2, a Garmin Connect Personal API key, and an OpenAI Secure MCP Tunnel associated with your ChatGPT workspace for the Work connection. The [Linux runbook](docs/runbook.md#first-start) and [tunnel guide](docs/mcp.md#start-on-rocky) cover credentials and troubleshooting.

1. Clone the repository and prepare the local configuration and data directory. On a server where you are already root, omit `sudo`.

   ```sh
   git clone https://github.com/mlamberts78/garmin-run-analyzer.git
   cd garmin-run-analyzer
   install -m 600 docker-compose.yml.example docker-compose.yml
   sudo install -d -o 10001 -g 10001 -m 0700 data
   ```

2. Enter `GARMIN_API_KEY` in your local `docker-compose.yml`. Set `OPENAI_TUNNEL_ID`, `OPENAI_TUNNEL_API_KEY`, and `MCP_ACCESS_TOKEN` in the local `.env` as described in the [tunnel guide](docs/mcp.md#start-on-rocky).
3. Validate and start the services.

   ```sh
   docker compose config --quiet
   docker compose up -d --build
   docker compose ps
   ```

4. Open [localhost:2000](http://127.0.0.1:2000) on the server or enter the server's private address followed by `:2000` on your local network. The dashboard has no built-in sign-in. Keep it on your trusted network or behind an authenticated proxy. [Access and security](docs/runbook.md#private-dashboard)

The first start imports 42 days of activity summaries by default. The database, exports, and session files live in the private `data/` directory, which Git and Docker builds exclude. If your existing install uses a named Docker volume, follow the [migration steps](docs/runbook.md#migrate-from-the-docker-named-volume) before changing the mount.

## After a workout

1. Sync your device with Garmin Connect. The server checks for activities every 15 minutes by default. Choose **Activities → Sync now** to request a check sooner.
2. Open the activity to review the available measurements and charts. Garmin can publish the summary before the FIT recording arrives. A partial report can gain laps and recordings as the server retries. **System → Garmin imports** shows progress.
3. For an older archive, use **System → Garmin imports → Import 3 years** once. The server checks activities and available health history in batches and keeps existing records. In **Health**, use **Update now** to refresh recent health measurements. [History and health details](docs/runbook.md#health-dashboard)

### Example activity

Cycling and rowing show both Garmin training effects when available. Open **Training analysis → Garmin zones and diagnostics** for recorded time in each heart-rate zone. The analysis uses the sport profile where Garmin provides it and the default profile otherwise.

![Cycling activity details showing speed, cadence in rpm, power, and a recording timeline](docs/screenshots/cycling-activity-en.png)

[Dutch cycling activity](docs/screenshots/cycling-activity.png)

### Example health overview

![Weekly health view showing recovery, heart rate variability, sleep, and resting heart rate](docs/screenshots/health-en.png)

[Dutch health overview](docs/screenshots/health.png)

## Ask ChatGPT Work about your training

Connect the Garmin plugin in the same workspace as your private tunnel, then select it in a Work conversation. You can ask directly in your own words. [Connect and test in Work](docs/mcp.md#connect-and-test-in-work)

- “How steady was my pace on my latest run?”
- “Compare my recent rides. How did my power and heart rate change?”
- “How does my recent training load compare with my sleep and recovery?”

The latest-run tool can check Garmin between scheduled polls. ChatGPT presents its interpretation in the conversation and can save the analysis once the activity has been imported locally. Open the activity or its **Analysis** link in the calendar to read the saved result. Asking for a new analysis can replace the saved version. [Saved activity analyses](docs/mcp.md#saved-activity-analyses)

## Manage planned workouts

Set up the [workout integration](docs/workouts.md#enable-and-authenticate) to plan running and cycling workouts, including road, gravel, mountain bike and indoor rides. The planner also supports local rowing, walking, hiking, swimming and strength sessions. Open a scheduled workout's details to remove that occurrence from the calendar while keeping the reusable definition. [Sports and Garmin publication](docs/workout-planner-v2.md#sports-and-garmin-capabilities)

The separate [Garmin calendar feed](docs/runbook.md#upcoming-garmin-workouts) can bring published Garmin workout dates and titles into the dashboard and ChatGPT.

After publishing a weekly or monthly schedule, ChatGPT can save a short **Coach Update**. The dashboard shows the update for the current training week or month, and the calendar shows the update for the selected period. [Coaching workflow for chats and scheduled tasks](docs/mcp.md#coaching-updates-for-training-schedules)

## Update, troubleshoot, or contribute

- [Updating, operations, backups, and recovery](docs/runbook.md)
- [ChatGPT Work and the MCP tools](docs/mcp.md)
- [Architecture and data sources](docs/architecture.md) · [Garmin API and FIT field mapping](docs/garmin-api.md)
- [Payload schema](docs/payload.schema.json) · [Synthetic run report](docs/examples/run.json) · [Verification record](docs/verification.md)

To check the worker, run `docker compose exec analyzer garmin-run-analyzer status`. For container logs, use `docker compose logs --tail=60 analyzer dashboard`.

Development uses Python 3.12 and uv, with mocked Garmin responses and synthetic FIT recordings.

```sh
uv sync --locked --extra dev --extra workouts
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync pytest
```

Data provided by Garmin. Derived values are calculated locally. Garmin does not endorse this project.
