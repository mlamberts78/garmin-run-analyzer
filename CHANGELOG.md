# Changelog

## Unreleased

- Add cycling and rowing development and personal records to the Performance page and MCP, with Garmin Connect records synchronised daily and best efforts calculated from stored minute data.
- Base aerobic efficiency on one steady aerobic segment per run, compare runs with the period's median heart rate and pace, and show observation counts, a rolling median and a robust trend on the website and in the coaching context.
- Show the coach update for the current training period, today's completed activities, the latest activity of any sport and multisport progress that keeps required workouts apart from optional and additional training. Use saved training preferences as weekly targets, group activity measurements, and simplify the period picker and health overview.
- Filter activities and training periods by a sport from the stored history and show only the figures that apply to it.
- Rename the application to Garmin Training Hub in the dashboard, MCP server and documentation.
- Complete training analyses automatically for new and historical activities, including Garmin workouts without a local plan, and show their progress.
- Label chart axes with week numbers, dates or months that fit the period and let charts open in an enlarged view.
- Show today's training and the next Garmin event on the dashboard, add calendar statuses, metrics and weekly progress, and surface stored analyses.
- Move the training calendar to a top-level Agenda menu item and highlight today.
- Add on-demand sync, weekly totals, run charts, import retries and MCP report activity to the dashboard.
- Remove the dashboard prompt editor and clarify MCP guidance for cached or incomplete reports.
- Retire SMTP and add tunnel readiness, history imports, and run filters to the dashboard.
- Add private Garmin MCP tools for on-demand coaching in ChatGPT Work.
- Search Gmail for the newest run report in every coaching task execution.
- Allow intentional coaching email resends from the run dashboard.
- Keep FIT input flowing to the Linux parser when pipe writes span multiple shutdown checks.
- Process dashboard requests between Garmin polls and show outstanding details, mail errors, and retry times.
- Let the worker queue historical details from a durable dashboard request and expose safe dashboard error codes.
- Added per-run coaching email requests, delivery status, and Garmin-to-ChatGPT setup instructions.

- Fixed dashboard form submissions by preserving the request origin on same-origin posts.

- Used advertised SMTP LOGIN on Gmail and reported actionable account requirements for known 534 replies.

- Allowed synthetic test mail during Garmin polling and reported specific SMTP connection failures.

- Added a Dutch coaching prompt and on-demand FIT details for historical run summaries.

- Simplified installation to one ignored Compose file in the checkout, with automatic local-only bootstrap and a Docker-managed data volume.
- Added an optional local dashboard for worker status, stored runs, JSON downloads, and coaching prompt editing.
- Included available local history in activity previews.

## 1.0.0

- Added Garmin Personal API running discovery, explicit summary bootstrap, and overlapping reconciliation.
- Added FIT analysis, strict JSON exports, SQLite state and retryable opt-in SMTP delivery.
- Added the operational CLI, hardened Linux Compose service, offline tests, and operator and coaching documentation.
