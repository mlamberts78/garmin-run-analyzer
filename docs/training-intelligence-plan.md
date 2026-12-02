# Training intelligence implementation

## Repository audit

The HTTP handler and presentation share `dashboard.py`. The two static assets already provide responsive tables, private canvas charts, linked cursors, and keyboard access. The old landing page combined recent activities, import controls, and activity status. Training placed sport totals and load tables before running intensity, and showed two zone systems side by side.

`training.py`, `fit.py`, and `analysis.py` already implement the original Friel running boundaries, bounded FIT decoding, pause and gap handling, and privacy-filtered run reports. Previously the worker fetched FIT again for manual zone requests and could use today's Garmin profile for historical activities. The existing private `training_analysis` table supports additional fields without a schema migration.

`training_load.py` calculates Garmin-score coverage and comparable calendar windows. Activity ratings previously used all sports as candidates. `health.py` and `health_data.py` normalize dated health observations and retain independent dataset coverage in SQLite. The dashboard can use the same local cache without entering Garmin's shared lock.

The MCP transport, tools, reports and tunnel have independent contracts. The current CLI and Compose installation no longer contain email reporting, as confirmed by the historical outbox removal migration. The redesign preserves the currently installed capabilities.

The weekly running volume uses a local range calculated from prior running weeks. Garmin Running Tolerance uses biomechanical impact, which is a separate measurement from weekly distance.

## Delivery checklist

- [x] Audit routing, styling, analytics, FIT, SQLite, worker, configuration, and the MCP contract.
- [x] Establish baseline: 114 passed, 1 skipped.
- [x] Resolve threshold provenance, automatic analysis, and resumable historical requests.
- [x] Introduce the common zone component, dashboard, and navigation.
- [x] Improve training, activity, performance, and health views.
- [x] Replace the fixed default distance goal with a personal weekly range.
- [x] Validate synthetic scenarios, existing deep links, and MCP regression coverage.
- [x] Review layout and document configuration and upgrade.

## Validation and upgrade

The final synthetic regression suite passed 129 tests, with the POSIX signal test skipped on Windows. The Compose configuration, Python types, formatting, and browser script syntax passed their checks. Edge rendered the six navigation sections, a run, and representative empty and populated pages at 1920 × 1080, 1366 × 768, and 390 × 844. Prior thresholds, heart rate histograms, and optional activity context stay in the existing private analysis table.

The existing Compose installation and data volume can be reused. No database migration or historical reimport is required. Older activities with missing analysis can be queued in Training. Follow the runbook to enable optional athlete settings in a local Compose file.
