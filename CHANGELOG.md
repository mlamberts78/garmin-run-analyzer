# Changelog

## Unreleased

### Dashboard and activities

- Present Garmin Training Hub in English and Dutch, with a shared day, week, month, year, and rolling-period picker. Show today's plan, completed activities, upcoming events, and the applicable coaching update on the dashboard.
- Import Garmin activities across sports and automatically enrich recent and historical summaries with available FIT data. Show sport-specific charts, laps, training effects, zone time, and data coverage. Add on-demand sync and retry controls with import status.
- Compare volume, time, load, and health across periods. Keep running variants and other sports filterable, and show planned and completed training alongside optional sessions.

### Performance and recovery

- Compare training load with personal history and calculate a running distance range from prior weeks. Use threshold-based running zones and report the coverage behind intensity comparisons.
- Show running, cycling, and rowing efficiency by environment, with observation counts and trend limitations. Include recorded cycling FTP, Garmin personal records through the optional Garmin Connect session, and best efforts calculated from stored activity data.
- Browse daily and historical Garmin health data, including HRV, sleep, resting heart rate, stress, Body Battery, and body composition where available. Align weight, body fat, and muscle mass charts by date. Show which data was saved, missing, queued, or unavailable.

### Workouts and calendar

- Add a multisport planner, reusable workout library, Garmin events and race goals, and an optional published calendar feed. Publish structured running and cycling workouts via the optional Garmin Connect session and retain local plans for other supported sports.
- Save weekly routines, availability exceptions, preferred workout targets, and a five-level training ambition with Balanced as the default. Reuse equivalent managed workouts and send a complete distance estimate when the steps and targets support one.
- Remove specific agenda occurrences from their detail pages, including optional local workouts and alternatives. Delete managed definitions individually or in bulk after confirmation. Active or unresolved occurrences block library deletion. Completed activities, analyses, and publication history remain accessible.

### MCP and coaching

- Replace SMTP delivery and the dashboard prompt editor with an authenticated Streamable HTTP MCP server. Compatible clients can request a live check for the latest run, retrieve cached data with freshness indicators, and review activity, performance, health, and recovery context.
- Let a connected assistant save an analysis on an imported activity and a coaching update for a calendar week or month. The optional workout tools support publishing and adjusting explicitly requested schedules. Permanent library deletion requires explicit confirmation.
- Support an optional OpenAI Secure MCP Tunnel and document direct Streamable HTTP connections, including Claude Code. Client and authentication requirements are covered in the individual guides.

### Installation and verification

- Keep the private Compose file and persistent `data/` bind mount in the checkout. Bootstrap activity summaries automatically and offer a resumable import of available activity and health data for up to three years. Document dashboard-only installation, backups, and migration from the old named volume.
- Use private network access or an authenticated reverse proxy for the dashboard. Preserve origin and CSRF validation for form submissions. Keep MCP ports unpublished in the example deployment.
- Update the offline CI smoke test to require the exact MCP tool set and report missing and unexpected tools.

## 1.0.0

- Added Garmin Personal API running discovery, explicit summary bootstrap, and overlapping reconciliation.
- Added FIT analysis, strict JSON exports, SQLite state and retryable opt-in SMTP delivery.
- Added the operational CLI, hardened Linux Compose service, offline tests, and operator and coaching documentation.
