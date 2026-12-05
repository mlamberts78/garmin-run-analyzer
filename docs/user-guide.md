# Use the dashboard

Open the dashboard from your trusted network. Use **ENG** or **NLD** in the top-right menu to switch languages. The labels here use the English interface. Where offered, select a calendar day, week, month, or year, or a rolling 7-, 30-, or 90-day range. Use **Previous**, **Today**, **Next**, or the date picker to move through history.

## Review today's training

Start on **Dashboard** for today's scheduled and completed training, the latest activity across sports, upcoming events, recovery, and progress against the week's plan. Compare required sessions with optional or additional sessions separately. The coaching card can link to the applicable week or month when an assistant has saved an update.

If your latest workout is missing, sync the device with Garmin Connect and choose **Activities → Sync now**. **System → Garmin imports** shows discovery, detail and analysis queues. The worker can import the summary before Garmin's FIT recording is available. [Historical sync and retries](runbook.md#historical-sync-and-enrichment)

## Review a completed activity

Use **Activities** to filter by sport and data quality. Open a session for recorded laps, time-series charts, training effects, zone time, and, where available, a comparison with structured workout steps. Running charts can show pace and running dynamics. Cycling uses speed and cadence in rpm. Rowing uses pace per 500 m and stroke rate. Heart rate, power, and elevation appear where recorded and relevant.

The analysis distinguishes recorded samples, derived values, and incomplete coverage. A lap's average within its target range tells you about the average, while time in range needs a recording with the appropriate samples. FIT laps without a matching step index may be excluded from a planned-versus-recorded comparison.

## Compare training and performance

- **Training** totals duration, distance, load, Garmin's aerobic and anaerobic training effects, and heart-rate zone time. Select a sport and period to review the applicable measurements. Load ratings compare recorded activity scores against your own history. View the coverage before interpreting comparisons. Running zone views distinguish local threshold-based analysis from the underlying Garmin profiles.
- **Compare periods**, available from Training or Health, shows up to six adjacent periods. Use it to compare volume, activity counts, sleep totals, HRV, and body composition. The current calendar period is marked as ongoing. Health aggregates show the number of contributing dates.
- **Performance** shows separate running, cycling, and rowing analysis by environment. Read the observation and exclusion counts before interpreting the trend. The same page includes best efforts calculated from eligible activity data, Garmin personal records when the optional session has synchronized them, and recorded cycling FTP when available. Running, indoor/outdoor cycling, mountain biking, and indoor/outdoor rowing each use their own supported categories. [How performance and records are calculated](architecture.md#aerobic-efficiency)

Sparse or missing recordings can leave charts empty. The locally derived weekly running distance range compares earlier usable weeks and is separate from Garmin Running Tolerance. [Training analysis settings](configuration.md#training-analysis-defaults)

## Health and recovery

Use **Health** to inspect sleep, HRV, resting heart rate, stress, Body Battery, steps, and other available measurements. Historic views show measured-day counts. A dash means the metric is unavailable, while today's totals can still change. **Update now** requests recent health. Open a date and choose **Fetch daily details** where offered for additional intraday data. The sync status distinguishes saved, empty, queued, unchecked, and failed datasets.

Open a metric to see its measurement history. Hover or use the keyboard to read a chart point, then open its date for detail. The body composition view aligns weight, body fat, and muscle mass on one date axis. It uses the latest valid daily observation for each metric, which can come from different weigh-ins. **Archive** links to saved months beyond the recent ranges.

[Available Garmin health data](garmin-api.md#health-availability) · [Troubleshoot missing measurements](runbook.md#troubleshooting)

## Use the calendar, preferences, and events

Enable the optional [Garmin Connect integration](workouts.md#enable-and-authenticate) to use the planner, structured events, and the workout library.

1. In **Calendar → Training preferences**, define your usual training days, rest, availability, preferred sports and targets, and temporary exceptions. Choose **Training ambition** from Relaxed to Performance-oriented. The default is **3, Balanced**. The assistant uses it as guidance alongside training history and recovery.
2. In **Calendar → Events**, check the next and primary Garmin events and any recorded goal time. Use Garmin Connect to edit event dates and goals. Use **Update events** to request a fresh check when needed.
3. Use the calendar or workout library to build, preview, or reuse a structured workout. A compatible assistant can also create a requested schedule through MCP. Ask it to use your current fitness, recovery, availability and upcoming Garmin objectives. Review the scheduled entries and publication results before relying on them.
4. Open a calendar entry for its step targets, linked activity or execution comparison, and available actions. To remove an eligible entry, use **Remove from calendar** in its detail view. The reusable workout remains in the library.

The separate [Garmin calendar feed](garmin-api.md#optional-calendar-feed) can show published workout dates and titles even without a workout-management session. Structured planning and Garmin publication use the optional session.

## Saved analyses and coaching

After an assistant analyzes an imported activity and saves the result, the activity and its calendar **Analysis** link open the saved feedback. It can be replaced by a new analysis or removed from the activity. The hub stores the assistant's text in SQLite and displays supported Markdown formatting.

For schedule-level feedback, navigate the calendar to the week or month of interest. **Coach Update** appears when a relevant message was saved. The dashboard links to the current or most applicable period rather than simply showing whichever update was edited last. The Events page can link to the same update for an assessment of race goals. [Save analyses and coaching through MCP](mcp.md#saved-activity-analyses)
