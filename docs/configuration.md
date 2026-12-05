# Configuration reference

Start with [the Compose example](../docker-compose.yml.example) and keep your working `docker-compose.yml` and `.env` private. Set the Garmin key on the anchored analyzer entry in Compose. The example reads optional settings marked with `${...}` from your shell or a local `.env`. For other environment settings listed below, add the variable to the relevant service's `environment` in your private Compose file. Values set in `.env` only enter a container when Compose passes them through.

Run `docker compose config --quiet` to validate changes without printing secrets. Recreate the affected services with `docker compose up -d` and name the services you use. [Installation and operations](runbook.md)

## General and Garmin access

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `GARMIN_API_KEY` | Analyzer and MCP | Empty | Personal API key from Garmin Connect Web. Set it on the analyzer's `&garmin-api-key` anchor. MCP uses that same value. |
| `TZ` | No | `Europe/Amsterdam` | IANA timezone for activity dates, health, and calendar periods. Set it consistently across services through `x-settings`. |
| `GARMIN_CALENDAR_URL` | Only for the optional calendar feed | Empty | Private Garmin Connect calendar export URL, used by dashboard and MCP. It supplies upcoming titles and dates. |
| `GRA_DATA_DIR` | No | `/data` | Application state path. Keep the same path and bind mount for all application services. |
| `GRA_SECRETS_DIR` | No | `/run/secrets` | Fallback directory for credentials if the corresponding environment variable is empty. The CLI recognizes files named `garmin_api_key` and `mcp_access_token` with private file permissions. The Compose example supplies these as environment variables. |

The template's only published host port is the dashboard's `2000:2000`. Change the host-side mapping in the private Compose file to select a different host port or bind address. The MCP service listens on port 8765 inside Docker. OpenAI tunnel readiness uses port 8080 on the private Docker network. Those two ports are unpublished by default. [Network access](mcp.md#connect-a-client)

Docker captures service logs with the `json-file` driver, retaining up to three files of 5 MB per service in the example. The application logs at warning level by default. Use Compose logs and the dashboard's **System** view for diagnostics.

## Synchronization and activity import

These settings are optional. Apply polling and retention settings to `analyzer`. When changing shared limits or time-series settings, keep the same values on `analyzer` and `mcp` so live and stored reports use consistent rules. Advanced limits are already set by the application and only need entries in Compose when overriding them.

| Variable | Default | Description |
| --- | --- | --- |
| `POLL_SECONDS` | `900` | Seconds between normal activity checks. Set under `x-settings`. |
| `HISTORY_DAYS` | `42` | First-start summary import window, 1–365 days. The dashboard's historical import is a separate operation. |
| `OVERLAP_DAYS` | `7` | Days to recheck behind the last complete listing to catch late uploads. Must be at most `MAX_LOOKBACK_DAYS`. |
| `MAX_LOOKBACK_DAYS` | `90` | Maximum range for a normal poll. The dashboard can request a longer history import separately. |
| `RETENTION_DAYS` | `0` | Local retention. Zero disables pruning. A positive value can expire activity data and cached health. |
| `REQUEST_TIMEOUT_SECONDS` | `15` | Timeout for Personal API requests. |
| `REQUEST_INTERVAL_MS` | `1000` | Minimum request spacing within a Garmin transport session, in milliseconds. |
| `MAX_DOWNLOAD_BYTES` | `16777216` | Maximum downloaded activity archive size in bytes. |
| `MAX_FIT_BYTES` | `25165824` | Maximum FIT input size in bytes. |
| `FIT_TIMEOUT_SECONDS` | `25` | Timeout for the isolated FIT decoder. |
| `IMPORT_GRACE_SECONDS` | `21600` | Grace period for missing activity detail before a partial report. |
| `BATCH_SIZE` | `8` | Maximum activity import batch size per ordinary worker pass. |
| `BIN_SECONDS` | `60` | Time-series bin width in activity reports, in seconds. |

## Workout management, events, and records

These are optional, except for enabling the integration if you want its features. The `x-workouts` environment is shared by the analyzer, dashboard, and MCP server. The first sign-in is interactive. [Enable and authenticate](workouts.md#enable-and-authenticate)

| Variable | Default | Description |
| --- | --- | --- |
| `GRA_WORKOUTS_ENABLED` | `0` | Set to `1` to use the Garmin Connect session, planner, and optional planning tools. |
| `GRA_WORKOUTS_TOKEN_DIR` | `/data/garmin-connect-tokens` | Private session-token directory in the Compose example. Without an override, the app places it under its data directory. |
| `GRA_WORKOUTS_TZ` | Uses `TZ` | Optional IANA timezone for scheduling and Garmin calendar dates. |
| `GRA_WORKOUTS_DASHBOARD_URL` | Empty | Dashboard origin for links in workout operations, such as `http://dashboard.lan:2000`. Use a scheme and host, with an optional port. |
| `GRA_WORKOUTS_TIMEOUT` | `15` | Garmin workout API timeout in seconds. Interactive sign-in uses SDK timeouts. |
| `GRA_WORKOUTS_COOLDOWN` | `300` | Minimum wait in seconds after Garmin Connect throttling. Garmin can request a longer wait. |
| `GRA_WORKOUTS_BATCH` | `30` | Maximum number of workouts in a plan request. Publication runs in smaller groups. |
| `GRA_EVENT_DAYS` | `365` | Number of days ahead to scan for Garmin events. |
| `GRA_EVENT_REFRESH_SECONDS` | `21600` | Minimum interval for periodic event and calendar checks, in seconds. |

## Training analysis defaults

These optional settings apply through `x-athlete` on the analyzer and dashboard. **Training preferences** is the normal place to save your running distance range, frequency, ambition, and other planning preferences. Saved distance, frequency, and easy-time preferences override corresponding dashboard defaults.

| Variable | Default | Description |
| --- | --- | --- |
| `GRA_WEEKLY_KM` | `0` | Optional fixed weekly running target in km. Zero leaves it unset. |
| `GRA_WEEKLY_RUNS` | `5` | Default weekly running frequency. |
| `GRA_VOLUME_WEEKS`, `GRA_VOLUME_MIN_WEEKS` | `6`, `3` | Number of preceding weeks to consider and minimum usable weeks for the personal distance range. |
| `GRA_EASY_MIN_PERCENT`, `GRA_EASY_MAX_PERCENT` | `75`, `85` | Guideline range for time in easy running zones. |
| `GRA_ZONE_MIN_COVERAGE`, `GRA_ZONE_MIN_RUNS` | `70`, `2` | Minimum valid heart-rate coverage percentage and number of runs for the zone balance assessment. |
| `GRA_LTHR_BPM`, `GRA_LTHR_FROM` | `0`, empty | Optional lactate-threshold override in bpm and local effective date (`YYYY-MM-DD`). Set both to enable the override. |

## MCP access and the OpenAI tunnel

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `MCP_ACCESS_TOKEN` | When running MCP | Empty | Shared secret for `X-GRA-MCP-Token`. Accepts 32–128 ASCII letters, digits, underscores, or hyphens. Generate a value with `openssl rand -hex 32`. The built-in tunnel forwards the same value to MCP. |
| `OPENAI_TUNNEL_ID` | Only when running `mcp-tunnel` | Empty | Secure MCP Tunnel ID for the optional [OpenAI integration](chatgpt.md). Passed as `CONTROL_PLANE_TUNNEL_ID`. |
| `OPENAI_TUNNEL_API_KEY` | Only when running `mcp-tunnel` | Empty | OpenAI Platform runtime key with tunnel access. Passed as `CONTROL_PLANE_API_KEY`. |

The OpenAI service in the template targets `http://mcp:8765/mcp` using `MCP_SERVER_URL`, with `MCP_STARTUP_WAIT_TIMEOUT=30s`. `MCP_EXTRA_HEADERS` resolves the local token from `MCP_LOCAL_TOKEN`. OAuth discovery is disabled with `MCP_OAUTH_DISCOVERY=disabled` because the hub uses the private token. `HEALTH_LISTEN_ADDR=:8080` enables the tunnel readiness listener for the dashboard's status view.
