from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import AppError
from .garmin import Activity, Run
from .normalize import TRAINING_METRICS, Metrics
from .payload import ACTIVITY_METRICS_VERSION, refresh_activity_type
from .sports import ENRICHED_SPORTS, SPORT_TYPES
from .util import atomic_write, compact

MIGRATIONS = (
    """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE activities (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        started REAL NOT NULL,
        discovered REAL NOT NULL,
        metrics TEXT,
        details TEXT,
        auto_mail INTEGER NOT NULL CHECK (auto_mail IN (0, 1)),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt REAL NOT NULL DEFAULT 0,
        completed REAL,
        payload TEXT,
        exported INTEGER NOT NULL DEFAULT 0 CHECK (exported IN (0, 1))
    );
    CREATE INDEX activities_started ON activities(started);
    CREATE INDEX activities_import ON activities(next_attempt) WHERE completed IS NULL;
    CREATE TABLE outbox (
        activity_id INTEGER NOT NULL REFERENCES activities(id),
        version INTEGER NOT NULL,
        queued REAL NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'failed', 'sent')),
        next_attempt REAL NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        sent REAL,
        PRIMARY KEY (activity_id, version)
    );
    CREATE INDEX outbox_pending ON outbox(next_attempt) WHERE state = 'pending';
    CREATE TABLE errors (id INTEGER PRIMARY KEY, occurred REAL NOT NULL, stage TEXT NOT NULL,
                         code TEXT NOT NULL);
    """,
    "ALTER TABLE outbox ADD COLUMN generation INTEGER NOT NULL DEFAULT 0;",
    """
    DROP TABLE outbox;
    ALTER TABLE activities DROP COLUMN auto_mail;
    DELETE FROM meta WHERE key='delivery_mode';
    DELETE FROM errors WHERE stage='delivery';
    """,
    """
    ALTER TABLE activities ADD COLUMN import_stage TEXT;
    ALTER TABLE activities ADD COLUMN import_error TEXT;
    """,
    """
    CREATE TABLE other_activities (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        started REAL NOT NULL,
        discovered REAL NOT NULL,
        metrics TEXT NOT NULL
    );
    CREATE INDEX other_activities_started ON other_activities(started);
    """,
    """
    ALTER TABLE other_activities ADD COLUMN payload TEXT;
    ALTER TABLE other_activities ADD COLUMN details TEXT;
    ALTER TABLE other_activities ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE other_activities ADD COLUMN next_attempt REAL;
    ALTER TABLE other_activities ADD COLUMN import_stage TEXT;
    ALTER TABLE other_activities ADD COLUMN import_error TEXT;
    CREATE INDEX other_activities_import ON other_activities(next_attempt) WHERE next_attempt IS NOT NULL;
    """,
    """
    CREATE TABLE health_cache (
        timezone TEXT NOT NULL,
        day TEXT NOT NULL,
        dataset TEXT NOT NULL,
        fetched REAL NOT NULL,
        payload TEXT,
        PRIMARY KEY (timezone, day, dataset)
    );
    """,
    """
    CREATE TABLE training_analysis (activity_id INTEGER PRIMARY KEY, fetched REAL NOT NULL, payload TEXT NOT NULL);
    """,
    "DELETE FROM health_cache WHERE dataset='weight' AND payload IS NULL;",
    """
    CREATE TABLE IF NOT EXISTS workout_requests (
        id TEXT PRIMARY KEY, digest TEXT NOT NULL, operation TEXT NOT NULL,
        body TEXT NOT NULL, source TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
        state TEXT NOT NULL, result TEXT, completed REAL
    );
    CREATE INDEX IF NOT EXISTS workout_requests_state ON workout_requests(state, expires);
    CREATE TABLE IF NOT EXISTS workout_library (
        local_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, marker TEXT NOT NULL,
        garmin_id INTEGER UNIQUE, definition TEXT NOT NULL, source TEXT NOT NULL,
        state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS workout_fingerprint ON workout_library(fingerprint)
        WHERE state!='deleted';
    CREATE TABLE IF NOT EXISTS workout_occurrences (
        id INTEGER PRIMARY KEY, local_id TEXT NOT NULL REFERENCES workout_library(local_id),
        workout_id INTEGER NOT NULL, day TEXT NOT NULL, request_id TEXT NOT NULL
        REFERENCES workout_requests(id), state TEXT NOT NULL, verified REAL, definition TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS workout_occurrences_day ON workout_occurrences(day, state);
    CREATE TABLE IF NOT EXISTS workout_calendar_attempts (
        workout_id INTEGER NOT NULL, day TEXT NOT NULL, request_id TEXT NOT NULL,
        state TEXT NOT NULL, PRIMARY KEY(workout_id, day)
    );
    """,
    """
    CREATE TABLE training_exceptions (
        id TEXT PRIMARY KEY, start_day TEXT NOT NULL, end_day TEXT NOT NULL,
        definition TEXT NOT NULL
    );
    CREATE INDEX training_exceptions_days ON training_exceptions(start_day,end_day);
    -- Legacy strategy data is retained. The workout planner no longer reads or writes it.
    CREATE TABLE training_strategies (
        id TEXT PRIMARY KEY, status TEXT NOT NULL, definition TEXT NOT NULL,
        revision INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL
    );
    CREATE UNIQUE INDEX training_strategies_active ON training_strategies(status)
        WHERE status='active';
    CREATE TABLE training_strategy_revisions (
        plan_id TEXT NOT NULL REFERENCES training_strategies(id), revision INTEGER NOT NULL,
        changed REAL NOT NULL, source TEXT NOT NULL, reason TEXT NOT NULL,
        status TEXT NOT NULL, definition TEXT NOT NULL, PRIMARY KEY(plan_id,revision)
    );
    CREATE TABLE garmin_events (
        id INTEGER PRIMARY KEY, day TEXT NOT NULL, state TEXT NOT NULL,
        observed REAL NOT NULL, definition TEXT NOT NULL
    );
    CREATE INDEX garmin_events_day ON garmin_events(day,state);
    CREATE TABLE local_training_sessions (
        id TEXT PRIMARY KEY, day TEXT, role TEXT NOT NULL, state TEXT NOT NULL,
        definition TEXT NOT NULL, strategy_id TEXT REFERENCES training_strategies(id),
        request_id TEXT NOT NULL REFERENCES workout_requests(id), created REAL NOT NULL
    );
    CREATE INDEX local_training_sessions_day ON local_training_sessions(day,state);
    ALTER TABLE local_training_sessions ADD COLUMN alternative_group TEXT;
    ALTER TABLE workout_occurrences ADD COLUMN role TEXT NOT NULL DEFAULT 'required';
    ALTER TABLE workout_occurrences ADD COLUMN strategy_id TEXT REFERENCES training_strategies(id);
    ALTER TABLE workout_occurrences ADD COLUMN alternative_group TEXT;
    CREATE TABLE training_associations (
        occurrence_id INTEGER PRIMARY KEY REFERENCES workout_occurrences(id),
        activity_id INTEGER UNIQUE NOT NULL, reason TEXT NOT NULL, updated REAL NOT NULL
    );
    CREATE TABLE training_association_history (
        id INTEGER PRIMARY KEY, occurrence_id INTEGER NOT NULL,
        activity_id INTEGER, reason TEXT NOT NULL, updated REAL NOT NULL
    );
    CREATE INDEX training_association_history_occurrence ON training_association_history(occurrence_id,id);
    CREATE TABLE training_local_associations (
        session_id TEXT PRIMARY KEY REFERENCES local_training_sessions(id), activity_id INTEGER UNIQUE NOT NULL,
        reason TEXT NOT NULL, updated REAL NOT NULL
    );
    CREATE TABLE training_local_association_history (
        id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES local_training_sessions(id),
        activity_id INTEGER, reason TEXT NOT NULL, updated REAL NOT NULL
    );
    CREATE TABLE training_calendar_resolutions (
        id INTEGER PRIMARY KEY, occurrence_id INTEGER NOT NULL REFERENCES workout_occurrences(id),
        previous_day TEXT NOT NULL, observed_day TEXT, decision TEXT NOT NULL, changed REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS activity_analyses (
        activity_id INTEGER PRIMARY KEY,
        markdown TEXT NOT NULL CHECK(length(trim(markdown)) > 0),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        source TEXT NOT NULL
    );
    """,
    "ALTER TABLE other_activities ADD COLUMN sport TEXT;",
    """
    CREATE TABLE IF NOT EXISTS coaching_updates (
        period TEXT NOT NULL CHECK(period IN ('week', 'month')),
        period_start TEXT NOT NULL,
        markdown TEXT NOT NULL CHECK(length(trim(markdown)) BETWEEN 1 AND 4000),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (period, period_start)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS activity_efforts (
        activity_id INTEGER PRIMARY KEY,
        version INTEGER NOT NULL,
        efforts TEXT NOT NULL
    );
    """,
)

SUMMARY_ONLY = (
    "EXISTS (SELECT 1 FROM json_each(payload,'$.warnings') WHERE value='bootstrap_summary')"
)
ENRICHABLE = f"exported=1 AND completed IS NOT NULL AND {SUMMARY_ONLY}"
RETRYABLE = """(completed IS NULL OR EXISTS (
    SELECT 1 FROM json_each(payload,'$.warnings')
    WHERE value IN ('bootstrap_summary','details_unavailable','fit_unavailable','no_fit_records')
))"""
# Activities that can receive a training analysis. Imported rows have their Garmin details or
# a final partial report, so the analysis no longer waits for the activity import.
ANALYZABLE = f"""SELECT id, started, 1 AS is_run,
        completed IS NOT NULL AND payload IS NOT NULL AND NOT {SUMMARY_ONLY} AS imported
    FROM activities WHERE kind!='pruned'
    UNION ALL SELECT id, started, 0, payload IS NOT NULL AND next_attempt IS NULL
    FROM other_activities"""
RUN_STATE = f"""id, kind, started, metrics, payload, exported, completed, attempts,
                next_attempt AS details_retry_at, import_stage, import_error, {RETRYABLE} AS retryable,
                {SUMMARY_ONLY} AS summary_only, json_extract(payload, '$.partial') AS partial"""


@contextmanager
def open_store(data: Path, *, write: bool = False) -> Iterator[Store]:
    path = data / "analyzer.sqlite3"
    db = sqlite3.connect(
        path.resolve().as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=5
    )
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        if write:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA secure_delete=ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS) or (not write and version != len(MIGRATIONS)):
            raise AppError("unsupported_database_version")
        for offset, migration in enumerate(MIGRATIONS[version:], start=version + 1):
            db.executescript(
                f"BEGIN IMMEDIATE;\n{migration}\nPRAGMA user_version={offset};\nCOMMIT;"
            )
        if not write:
            db.execute("BEGIN")
        yield Store(db, data / "exports")
    finally:
        db.close()


class Store:
    def __init__(self, db: sqlite3.Connection, exports: Path):
        self.db = db
        self.exports = exports

    def meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def garmin_retry_at(self) -> float:
        return float(self.meta("poll_not_before") or 0)

    def defer_garmin(self, now: float, error: AppError) -> None:
        delay = error.retry_after or (60 if error.status == 429 else 0)
        if delay:
            self.set_meta("poll_not_before", str(max(self.garmin_retry_at(), now + delay)))

    def error(self, now: float, stage: str, code: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO errors(occurred, stage, code) VALUES (?, ?, ?)", (now, stage, code)
            )
            self.db.execute("DELETE FROM errors WHERE id <= (SELECT max(id)-100 FROM errors)")

    def discover(self, run: Run, now: float, *, restore_pruned: bool = False) -> bool:
        cursor = self.db.execute(
            """INSERT INTO activities(id,kind,started,discovered,metrics) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, started=excluded.started,
                discovered=excluded.discovered, metrics=excluded.metrics, details=NULL,
                attempts=0, next_attempt=0, completed=NULL, exported=0,
                import_stage=NULL, import_error=NULL
               WHERE ? AND activities.kind='pruned'""",
            (run.id, run.kind, run.start.timestamp(), now, compact(run.metrics), restore_pruned),
        )
        if cursor.rowcount == 1:
            self.db.execute("DELETE FROM other_activities WHERE id=?", (run.id,))
            return True
        self.fill_training_metrics(run.id, run.metrics, running=True)
        if run.kind != "running":
            row = self.db.execute(
                "SELECT payload FROM activities WHERE id=? AND kind NOT IN (?, 'pruned')",
                (run.id, run.kind),
            ).fetchone()
            if row is not None:
                raw = row["payload"]
                if raw is not None:
                    payload = json.loads(raw)
                    refresh_activity_type(payload, run, self.history(run.start.timestamp()))
                    raw = compact(payload)
                self.db.execute(
                    "UPDATE activities SET kind=?, payload=?, exported=0 WHERE id=?",
                    (run.kind, raw, run.id),
                )
        return False

    def discover_activity(
        self, activity: Activity, now: float, *, fetch_details: bool = False
    ) -> bool:
        if self.db.execute(
            "SELECT 1 FROM activities WHERE id=? AND kind!='pruned'", (activity.id,)
        ).fetchone():
            return False
        fields = (activity.kind, activity.start.timestamp(), compact(activity.metrics))
        cursor = self.db.execute(
            """INSERT INTO other_activities(kind, started, metrics, id, discovered, next_attempt, sport)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO NOTHING""",
            (*fields, activity.id, now, now if fetch_details else None, activity.sport),
        )
        if cursor.rowcount == 1:
            return True
        previous = json.loads(
            self.db.execute(
                "SELECT metrics FROM other_activities WHERE id=?", (activity.id,)
            ).fetchone()[0]
        )
        fields = (*fields[:2], compact({**previous, **activity.metrics}))
        self.db.execute(
            """UPDATE other_activities SET kind=?, started=?, metrics=?, sport=COALESCE(?, sport)
               WHERE id=? AND ((kind, started, metrics) != (?, ?, ?) OR (? IS NOT NULL AND sport IS NOT ?))""",
            (*fields, activity.sport, activity.id, *fields, activity.sport, activity.sport),
        )
        self.fill_training_metrics(activity.id, activity.metrics, running=False)
        return False

    def fill_training_metrics(self, activity_id: int, metrics: Metrics, *, running: bool) -> None:
        table = "activities" if running else "other_activities"
        publish = ", exported=CASE WHEN payload IS NULL THEN exported ELSE 0 END" if running else ""
        for key in TRAINING_METRICS:
            if (value := metrics.get(key)) is None:
                continue
            entry: object = {"value": value, "source": "garmin_rest"} if running else value
            metric, payload = f"$.{key}", f"$.metrics.{key}"
            existing = f"{payload}.value" if running else payload
            self.db.execute(
                f"""UPDATE {table} SET metrics=json_set(COALESCE(metrics,'{{}}'), ?, ?),
                        payload=CASE WHEN payload IS NULL THEN NULL
                            ELSE json_set(payload, ?, json(?)) END {publish}
                    WHERE id=? AND kind!='pruned' AND
                        (CASE WHEN payload IS NULL THEN json_extract(metrics, ?)
                              ELSE json_extract(payload, ?) END) IS NULL""",
                (metric, value, payload, compact(entry), activity_id, metric, existing),
            )

    def activities_between(self, start: float, end: float) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT sessions.*, json_extract(analysis.payload, '$.zones') AS zones,
                      json_extract(analysis.payload, '$.friel') AS friel,
                      json_extract(analysis.payload, '$.workouts') AS workouts,
                      json_extract(analysis.payload, '$.interval_workout') AS interval_workout,
                      json_extract(analysis.payload, '$.threshold_speed_mps') AS threshold_speed_mps,
                      json_extract(analysis.payload, '$.threshold_power_w') AS threshold_power_w,
                      json_extract(analysis.payload, '$.race') AS race
               FROM (
                 SELECT id, kind, started, metrics, 1 AS is_run, 'running' AS sport,
                        json_extract(payload, '$.trend') AS trend,
                        exported=1 AND payload IS NOT NULL AS report_ready FROM activities
                 WHERE kind!='pruned' AND started>=? AND started<?
                 UNION ALL
                 SELECT id, kind, started, json_patch(metrics, COALESCE(json_extract(payload, '$.metrics'), '{}')), 0, sport, NULL, 1
                 FROM other_activities WHERE started>=? AND started<?
               ) AS sessions LEFT JOIN training_analysis AS analysis ON analysis.activity_id=sessions.id
               ORDER BY sessions.started DESC, sessions.id DESC""",
            (start, end, start, end),
        ).fetchall()

    def aerobic_runs(self, start: float, end: float) -> list[sqlite3.Row]:
        """Runs with their stored per-minute series and training analysis, newest first."""
        return self.db.execute(
            """SELECT a.id, a.kind, a.started, a.metrics,
                      json_extract(a.payload, '$.time_series.bins') AS bins,
                      json_extract(a.payload, '$.time_series.bin_s') AS bin_s,
                      json_extract(a.payload, '$.trend') AS trend,
                      json_extract(t.payload, '$.friel') AS friel,
                      json_extract(t.payload, '$.workouts') AS workouts,
                      json_extract(t.payload, '$.interval_workout') AS interval_workout,
                      json_extract(t.payload, '$.race') AS race
               FROM activities AS a LEFT JOIN training_analysis AS t ON t.activity_id=a.id
               WHERE a.kind!='pruned' AND a.started>=? AND a.started<?
               ORDER BY a.started DESC, a.id DESC""",
            (start, end),
        ).fetchall()

    def aerobic_activities(self, start: float, end: float) -> list[sqlite3.Row]:
        """Other sports with their stored per-minute series and training analysis, newest first."""
        return self.db.execute(
            """SELECT o.id, o.kind, o.sport AS parent, o.started,
                      json_patch(o.metrics, COALESCE(json_extract(o.payload, '$.metrics'), '{}')) AS metrics,
                      json_extract(o.payload, '$.time_series.bins') AS bins,
                      json_extract(o.payload, '$.time_series.bin_s') AS bin_s,
                      json_extract(t.payload, '$.friel') AS friel,
                      json_extract(t.payload, '$.interval_workout') AS interval_workout,
                      json_extract(t.payload, '$.race') AS race
               FROM other_activities AS o LEFT JOIN training_analysis AS t ON t.activity_id=o.id
               WHERE o.started>=? AND o.started<?
               ORDER BY o.started DESC, o.id DESC""",
            (start, end),
        ).fetchall()

    def previous_threshold(self, started: float) -> dict[str, Any] | None:
        row = self.db.execute(
            """SELECT json_extract(t.payload, '$.friel') AS threshold, a.started
               FROM activities AS a JOIN training_analysis AS t ON a.id=t.activity_id
               WHERE a.started>=? AND a.started<? AND a.kind!='pruned'
                 AND json_extract(t.payload, '$.friel.source')='garmin_activity'
               ORDER BY a.started DESC LIMIT 1""",
            (started - 42 * 86400, started),
        ).fetchone()
        if row is None:
            return None
        threshold = json.loads(row["threshold"])
        threshold.setdefault("effective", datetime.fromtimestamp(row["started"], UTC).isoformat())
        return threshold

    def training_analysis(self, activity_id: int) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT payload FROM training_analysis WHERE activity_id=?", (activity_id,)
        ).fetchone()
        return json.loads(row["payload"]) if row else None

    def save_training_analysis(self, activity_id: int, now: float, report: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO training_analysis VALUES (?,?,?)",
            (activity_id, now, compact(report)),
        )

    def activity_exists(self, activity_id: int) -> bool:
        return (
            self.db.execute(
                """SELECT 1 FROM activities WHERE id=? AND kind!='pruned'
               UNION ALL SELECT 1 FROM other_activities WHERE id=? LIMIT 1""",
                (activity_id, activity_id),
            ).fetchone()
            is not None
        )

    def activity_analysis(self, activity_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            "SELECT * FROM activity_analyses WHERE activity_id=?", (activity_id,)
        ).fetchone()
        return row

    def activity_analysis_ids(self, activity_ids: set[int]) -> set[int]:
        if not activity_ids:
            return set()
        parameters = ",".join("?" for _ in activity_ids)
        return {
            row[0]
            for row in self.db.execute(
                f"SELECT activity_id FROM activity_analyses WHERE activity_id IN ({parameters})",
                tuple(activity_ids),
            )
        }

    def save_activity_analysis(self, activity_id: int, markdown: str, now: float) -> sqlite3.Row:
        row: sqlite3.Row = self.db.execute(
            """INSERT INTO activity_analyses(activity_id,markdown,created_at,updated_at,source)
               VALUES (?,?,?,?,'ChatGPT')
               ON CONFLICT(activity_id) DO UPDATE SET
               markdown=excluded.markdown, updated_at=max(activity_analyses.updated_at,excluded.updated_at)
               RETURNING *""",
            (activity_id, markdown, now, now),
        ).fetchone()
        return row

    def remove_activity_analysis(self, activity_id: int) -> None:
        self.db.execute("DELETE FROM activity_analyses WHERE activity_id=?", (activity_id,))

    def save_coaching_update(
        self, period: str, start: date, markdown: str, now: float
    ) -> sqlite3.Row:
        row: sqlite3.Row = self.db.execute(
            """INSERT INTO coaching_updates(period,period_start,markdown,created_at,updated_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(period,period_start) DO UPDATE SET
               markdown=excluded.markdown, updated_at=max(coaching_updates.updated_at,excluded.updated_at)
               RETURNING *""",
            (period, start.isoformat(), markdown, now, now),
        ).fetchone()
        return row

    def coaching_update(self, period: str, start: date) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            "SELECT * FROM coaching_updates WHERE period=? AND period_start=?",
            (period, start.isoformat()),
        ).fetchone()
        return row

    def applicable_coaching_update(self, today: date) -> tuple[sqlite3.Row | None, str]:
        """Select the update for the athlete's current training period, not the latest edit.

        Order: current week, already planned next week, current month, then the update
        whose period started most recently before today.
        """
        monday = today - timedelta(days=today.weekday())
        for period, start, relation in (
            ("week", monday, "current"),
            ("week", monday + timedelta(days=7), "upcoming"),
            ("month", today.replace(day=1), "month"),
        ):
            if (row := self.coaching_update(period, start)) is not None:
                return row, relation
        row = self.db.execute(
            """SELECT * FROM coaching_updates WHERE period_start<=?
               ORDER BY period_start DESC, period='week' DESC LIMIT 1""",
            (today.isoformat(),),
        ).fetchone()
        return row, "previous" if row is not None else ""

    def coaching_updates(self, limit: int) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT * FROM coaching_updates
               ORDER BY updated_at DESC, period_start DESC, period LIMIT ?""",
            (limit,),
        ).fetchall()

    def activity_summary(self, activity_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            """SELECT *, payload IS NULL OR json_extract(payload, '$.partial') AS retryable,
               next_attempt AS details_retry_at FROM other_activities WHERE id=?""",
            (activity_id,),
        ).fetchone()
        return row

    def history(self, start: float) -> list[tuple[datetime, str, Metrics]]:
        return [
            (datetime.fromtimestamp(r[0], UTC), r[1], json.loads(r[2]))
            for r in self.db.execute(
                """SELECT started, kind, metrics FROM activities
               WHERE started>=? AND started<? AND metrics IS NOT NULL ORDER BY started,id""",
                (start - 42 * 86400, start),
            )
        ]

    def import_due(
        self, now: float, batch: int, priority_ids: tuple[int, ...] = ()
    ) -> list[sqlite3.Row]:
        priority = ",".join("?" for _ in priority_ids) or "NULL"
        return self.db.execute(
            f"""SELECT * FROM (
                 SELECT id,kind,started,metrics,details,discovered,attempts,payload,1 AS is_run,'running' AS sport
                 FROM activities WHERE completed IS NULL AND next_attempt<=?
                 UNION ALL
                 SELECT id,kind,started,metrics,details,discovered,attempts,payload,0 AS is_run,sport
                 FROM other_activities WHERE next_attempt<=?
               ) ORDER BY id IN ({priority}) DESC, is_run DESC, payload IS NOT NULL,
               CASE WHEN is_run AND payload IS NULL THEN started ELSE -started END,id
               LIMIT ?""",
            (now, now, *priority_ids, batch),
        ).fetchall()

    def save_details(self, activity_id: int, details: Metrics, *, running: bool) -> None:
        table = "activities" if running else "other_activities"
        self.db.execute(f"UPDATE {table} SET details=? WHERE id=?", (compact(details), activity_id))

    def defer_import(
        self,
        activity_id: int,
        retry_at: float,
        failure: tuple[str | None, str | None],
        *,
        running: bool,
    ) -> None:
        table = "activities" if running else "other_activities"
        self.db.execute(
            f"""UPDATE {table} SET attempts=attempts+1, next_attempt=?, import_stage=?,
                     import_error=? WHERE id=?""",
            (retry_at, *failure, activity_id),
        )

    def finish_activity(
        self, activity_id: int, payload: dict[str, Any], failure: tuple[str | None, str | None]
    ) -> None:
        self.forget_efforts(activity_id)
        self.db.execute(
            """UPDATE other_activities SET payload=?, details=NULL, next_attempt=NULL,
                    import_stage=?, import_error=? WHERE id=?""",
            (compact(payload), *failure, activity_id),
        )

    def finish(
        self,
        activity_id: int,
        now: float,
        payload: dict[str, Any],
        *,
        failure: tuple[str | None, str | None] = (None, None),
    ) -> None:
        metrics = {
            key: entry["value"]
            for key, entry in payload["metrics"].items()
            if entry["value"] is not None
        }
        self.forget_efforts(activity_id)
        self.db.execute(
            """UPDATE activities SET completed=?, payload=?, metrics=?, details=NULL, exported=0,
                      next_attempt=0, import_stage=?, import_error=? WHERE id=?""",
            (now, compact(payload), compact(metrics), *failure, activity_id),
        )

    def forget_efforts(self, activity_id: int) -> None:
        """A new or corrected recording invalidates the cached best efforts of the activity."""
        self.db.execute("DELETE FROM activity_efforts WHERE activity_id=?", (activity_id,))

    def pending_efforts(self, version: int, limit: int) -> list[sqlite3.Row]:
        """Recordings without current best efforts, newest first."""
        return self.db.execute(
            """SELECT * FROM (
                   SELECT id, kind, NULL AS parent, 1 AS is_run, started,
                          json_extract(payload, '$.time_series.bins') AS bins,
                          json_extract(payload, '$.time_series.bin_s') AS bin_s
                   FROM activities WHERE kind!='pruned' AND payload IS NOT NULL
                   UNION ALL
                   SELECT id, kind, sport, 0, started,
                          json_extract(payload, '$.time_series.bins'),
                          json_extract(payload, '$.time_series.bin_s')
                   FROM other_activities WHERE payload IS NOT NULL
               ) AS sessions LEFT JOIN activity_efforts AS e ON e.activity_id=sessions.id
               WHERE sessions.bins IS NOT NULL AND (e.version IS NULL OR e.version!=?)
               ORDER BY sessions.started DESC, sessions.id DESC LIMIT ?""",
            (version, limit),
        ).fetchall()

    def save_efforts(self, activity_id: int, version: int, efforts: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO activity_efforts VALUES (?,?,?)",
            (activity_id, version, compact(efforts)),
        )

    def record_rows(self) -> list[sqlite3.Row]:
        """Every stored activity with summary metrics and cached best efforts, without series."""
        return self.db.execute(
            """SELECT sessions.*, json_extract(t.payload, '$.race') AS race,
                      e.efforts, e.version AS efforts_version
               FROM (
                   SELECT id, kind, NULL AS parent, 1 AS is_run, started, metrics,
                          json_type(payload, '$.time_series.bins') IS NOT NULL AS has_series
                   FROM activities WHERE kind!='pruned'
                   UNION ALL
                   SELECT id, kind, sport, 0, started,
                          json_patch(metrics, COALESCE(json_extract(payload, '$.metrics'), '{}')),
                          json_type(payload, '$.time_series.bins') IS NOT NULL
                   FROM other_activities
               ) AS sessions
               LEFT JOIN training_analysis AS t ON t.activity_id=sessions.id
               LEFT JOIN activity_efforts AS e ON e.activity_id=sessions.id"""
        ).fetchall()

    def export_pending(self) -> int:
        self.exports.mkdir(mode=0o700, exist_ok=True)
        count = 0
        rows = self.db.execute(
            "SELECT id, payload FROM activities WHERE payload IS NOT NULL AND exported=0"
        )
        for row in rows.fetchall():
            atomic_write(self.exports / f"{row['id']}.json", row["payload"] + "\n")
            with self.db:
                self.db.execute("UPDATE activities SET exported=1 WHERE id=?", (row["id"],))
            count += 1
        return count

    def recent_activities(
        self,
        page_size: int,
        offset: int,
        quality: str = "all",
        *,
        include_other: bool = False,
        kind: str | None = None,
        kinds: tuple[str, ...] = (),
    ) -> list[sqlite3.Row]:
        entries = f"""SELECT id, kind, started, metrics, json_extract(payload, '$.partial') AS partial,
                      {SUMMARY_ONLY} AS summary_only, completed IS NULL AS enriching, 1 AS is_run, 'running' AS sport
                      FROM activities WHERE payload IS NOT NULL AND exported=1"""
        if include_other:
            entries += """ UNION ALL SELECT id, kind, started,
                             json_patch(metrics, COALESCE(json_extract(payload, '$.metrics'), '{}')),
                             json_extract(payload, '$.partial'), payload IS NULL,
                             next_attempt IS NOT NULL, 0, sport
                           FROM other_activities"""
        selected = ",".join("?" for _ in kinds) or "NULL"
        return self.db.execute(
            f"""SELECT * FROM ({entries}) WHERE (? IS NULL OR kind=?)
               AND (? OR kind IN ({selected}))
               AND (?='all' OR CASE WHEN enriching THEN 'queued'
                    WHEN summary_only THEN 'summary' WHEN partial
                    THEN 'partial' ELSE 'full' END = ?)
               ORDER BY started DESC,id DESC LIMIT ? OFFSET ?""",
            (kind, kind, not kinds, *kinds, quality, quality, page_size, offset),
        ).fetchall()

    def activity_kinds(self) -> list[sqlite3.Row]:
        """Return every stored activity type with its number of activities."""
        return self.db.execute(
            """SELECT kind, 1 AS is_run, count(*) AS activities, 'running' AS sport FROM activities
               WHERE kind!='pruned' GROUP BY kind
               UNION ALL
               SELECT kind, 0, count(*), max(NULLIF(sport, 'other')) FROM other_activities GROUP BY kind"""
        ).fetchall()

    def enrichable_count(self) -> int:
        return int(
            self.db.execute(f"SELECT count(*) FROM activities WHERE {ENRICHABLE}").fetchone()[0]
        )

    def activity_enrichable_count(self) -> int:
        return int(
            self.db.execute(
                "SELECT count(*) FROM other_activities WHERE payload IS NULL AND next_attempt IS NULL"
            ).fetchone()[0]
        )

    def queue_enrichment(
        self, now: float, *, limit: int = -1, discovered: float | None = None
    ) -> int:
        # Keep the current export available and give the detail fetch a new retry window.
        # Automatic backfill passes a bounded newest-first batch and an expired retry window.
        found = now if discovered is None else discovered
        with self.db:
            cursor = self.db.execute(
                f"""UPDATE activities SET completed=NULL, discovered=?, attempts=0, next_attempt=0
                    WHERE id IN (SELECT id FROM activities WHERE {ENRICHABLE}
                                 ORDER BY started DESC, id DESC LIMIT ?)""",
                (found, limit),
            )
            activities = self.db.execute(
                """UPDATE other_activities SET discovered=?, next_attempt=?
                    WHERE id IN (SELECT id FROM other_activities
                                 WHERE payload IS NULL AND next_attempt IS NULL
                                 ORDER BY started DESC, id DESC LIMIT ?)""",
                (found, now, limit),
            )
            return cursor.rowcount + activities.rowcount

    def queue_sport_enrichment(self, now: float, limit: int) -> int:
        kinds = sorted({kind for sport in ENRICHED_SPORTS for kind in SPORT_TYPES[sport]})
        kind_parameters = ",".join("?" for _ in kinds)
        sport_parameters = ",".join("?" for _ in ENRICHED_SPORTS)
        with self.db:
            return self.db.execute(
                f"""UPDATE other_activities SET next_attempt=?, attempts=0
                    WHERE id IN (SELECT id FROM other_activities
                        WHERE payload IS NOT NULL AND next_attempt IS NULL
                          AND (kind IN ({kind_parameters}) OR sport IN ({sport_parameters}))
                          AND COALESCE(json_extract(payload, '$.metrics_version'), 0) < ?
                        ORDER BY started DESC, id DESC LIMIT ?)""",
                (now, *kinds, *ENRICHED_SPORTS, ACTIVITY_METRICS_VERSION, limit),
            ).rowcount

    def next_analysis(self, now: float) -> sqlite3.Row | None:
        """Return the newest imported activity whose training analysis is due."""
        row: sqlite3.Row | None = self.db.execute(
            f"""SELECT sessions.id, sessions.is_run FROM ({ANALYZABLE}) AS sessions
               LEFT JOIN training_analysis AS analysis ON analysis.activity_id=sessions.id
               WHERE sessions.imported AND (analysis.payload IS NULL OR (
                   json_extract(analysis.payload, '$.status') IS NOT 'complete'
                   AND COALESCE(json_extract(analysis.payload, '$.retry_at'), 0) <= ?))
               ORDER BY sessions.started DESC, sessions.id DESC LIMIT 1""",
            (now,),
        ).fetchone()
        return row

    def analysis_progress(self) -> dict[str, Any]:
        total, complete, failed, retry_at = self.db.execute(
            f"""SELECT count(*),
                   count(*) FILTER (WHERE json_extract(analysis.payload, '$.status')='complete'),
                   count(*) FILTER (WHERE json_extract(analysis.payload, '$.status')='retry'),
                   min(json_extract(analysis.payload, '$.retry_at'))
                       FILTER (WHERE json_extract(analysis.payload, '$.status')='retry')
               FROM ({ANALYZABLE}) AS sessions
               LEFT JOIN training_analysis AS analysis ON analysis.activity_id=sessions.id"""
        ).fetchone()
        return {
            "total": total,
            "complete": complete,
            "remaining": total - complete,
            "failed": failed,
            "retry_at": retry_at,
        }

    def queue_run_retry(self, activity_id: int, now: float) -> bool:
        with self.db:
            cursor = self.db.execute(
                f"""UPDATE activities SET completed=NULL, discovered=?, attempts=0, next_attempt=0
                    WHERE id=? AND kind!='pruned' AND {RETRYABLE}""",
                (now, activity_id),
            )
            if cursor.rowcount == 1:
                return True
            activity = self.db.execute(
                """UPDATE other_activities SET discovered=?, attempts=0, next_attempt=?
                    WHERE id=? AND (payload IS NULL OR json_extract(payload, '$.partial'))""",
                (now, now, activity_id),
            )
            return activity.rowcount == 1

    def run_state(self, activity_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            f"SELECT {RUN_STATE} FROM activities WHERE id=? AND kind!='pruned'", (activity_id,)
        ).fetchone()
        return row

    def latest_run_state(self) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            f"SELECT {RUN_STATE} FROM activities WHERE kind!='pruned' ORDER BY started DESC,id DESC LIMIT 1"
        ).fetchone()
        return row

    def completed_metrics(self, since: float, until: float) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT started, json_extract(metrics, '$.distance_m') AS distance_m,
                      json_extract(metrics, '$.timer_s') AS timer_s FROM activities
               WHERE started>=? AND started<? AND exported=1 AND payload IS NOT NULL""",
            (since, until),
        ).fetchall()

    def run_export(self, activity_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            """SELECT payload, completed, next_attempt AS details_retry_at
               FROM activities WHERE id=? AND exported=1 AND payload IS NOT NULL""",
            (activity_id,),
        ).fetchone()
        return row

    def run_payload(self, activity_id: int) -> str | None:
        row = self.run_export(activity_id)
        return str(row["payload"]) if row is not None else None

    def latest_run_payload(self) -> str | None:
        row = self.db.execute(
            """SELECT payload FROM activities WHERE exported=1 AND payload IS NOT NULL
               ORDER BY started DESC,id DESC LIMIT 1"""
        ).fetchone()
        return str(row[0]) if row else None

    def cached_health(self, timezone: str, start: str, end: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM health_cache WHERE timezone=? AND day BETWEEN ? AND ?",
            (timezone, start, end),
        ).fetchall()

    def health_values_between(self, timezone: str, start: str, end: str) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT day, json_extract(payload, '$.values') AS metrics
               FROM health_cache
               WHERE timezone=? AND day BETWEEN ? AND ? AND payload IS NOT NULL
                   AND json_type(payload, '$.values') = 'object'
               ORDER BY day, dataset""",
            (timezone, start, end),
        ).fetchall()

    def health_months(
        self, timezone: str, end: str, metric: str, *, dataset: str = ""
    ) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT substr(day, 1, 7) AS month, count(DISTINCT day) AS measured_days,
                      min(day) AS first_day, max(day) AS last_day
               FROM health_cache
               WHERE timezone=? AND day<=? AND payload IS NOT NULL
                   AND (?='' OR dataset=?)
                   AND (?='' OR json_extract(payload, ?) IS NOT NULL)
               GROUP BY month ORDER BY month DESC""",
            (timezone, end, dataset, dataset, metric, f"$.values.{metric}"),
        ).fetchall()

    def health_coverage(self, timezone: str, start: str, end: str) -> dict[str, dict[str, int]]:
        return {
            dataset: {"saved": saved, "empty": empty}
            for dataset, saved, empty in self.db.execute(
                """SELECT dataset, count(payload), count(*) - count(payload)
                   FROM health_cache WHERE timezone=? AND day BETWEEN ? AND ?
                   GROUP BY dataset""",
                (timezone, start, end),
            )
        }

    def latest_weight(self, timezone: str, end: str) -> sqlite3.Row | None:
        return self.db.execute(
            """SELECT day, payload
               FROM health_cache
               WHERE timezone=? AND day<=? AND dataset='weight'
                   AND json_extract(payload, '$.values.weight_kg') IS NOT NULL
               ORDER BY day DESC LIMIT 1""",
            (timezone, end),
        ).fetchone()

    def save_health(self, records: list[tuple[str, str, str, float, str | None]]) -> None:
        self.db.executemany(
            """INSERT INTO health_cache(timezone, day, dataset, fetched, payload) VALUES (?,?,?,?,?)
               ON CONFLICT(timezone, day, dataset) DO UPDATE SET
                   fetched=excluded.fetched, payload=excluded.payload""",
            records,
        )

    def training_activities(self, start: float, end: float) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT json_extract(metrics, '$.timer_s') AS timer_s,
                      json_extract(metrics, '$.distance_m') AS running_distance_m, 1 AS is_run,
                      json_extract(metrics, '$.activity_training_load') AS activity_training_load,
                      started, kind
               FROM activities
               WHERE kind!='pruned' AND started>=? AND started<?
               UNION ALL
               SELECT COALESCE(json_extract(payload, '$.metrics.timer_s'), json_extract(metrics, '$.timer_s')),
                      NULL, 0, COALESCE(json_extract(payload, '$.metrics.activity_training_load'),
                                       json_extract(metrics, '$.activity_training_load')), started, kind
               FROM other_activities WHERE started>=? AND started<?""",
            (start, end, start, end),
        ).fetchall()

    def training_history_start(self) -> float | None:
        started = self.db.execute(
            """SELECT MIN(started) FROM (
                   SELECT MIN(started) AS started FROM activities WHERE kind!='pruned'
                   UNION ALL
                   SELECT MIN(started) FROM other_activities
               )"""
        ).fetchone()[0]
        return float(started) if started is not None else None

    def prune(self, before: float) -> None:
        with self.db:
            self.db.execute("DELETE FROM health_cache WHERE fetched<?", (before,))
            self.db.execute(
                """DELETE FROM activity_analyses WHERE activity_id IN (
                       SELECT id FROM other_activities WHERE discovered<?
                   )""",
                (before,),
            )
            self.db.execute("DELETE FROM other_activities WHERE discovered<?", (before,))
        for row in self.db.execute(
            """SELECT id FROM activities WHERE completed<? AND payload IS NOT NULL AND exported=1""",
            (before,),
        ).fetchall():
            (self.exports / f"{row[0]}.json").unlink(missing_ok=True)
            with self.db:
                self.db.execute(
                    "UPDATE activities SET payload=NULL,metrics=NULL,started=0,kind='pruned' WHERE id=?",
                    (row[0],),
                )
                self.remove_activity_analysis(row[0])
        # Keep analyses of retained activities so the automatic backfill does not repeat them.
        with self.db:
            self.db.execute(
                """DELETE FROM training_analysis WHERE activity_id NOT IN (
                       SELECT id FROM activities WHERE kind!='pruned'
                       UNION ALL SELECT id FROM other_activities)"""
            )
            self.db.execute(
                """DELETE FROM activity_efforts WHERE activity_id NOT IN (
                       SELECT id FROM activities WHERE kind!='pruned' AND payload IS NOT NULL
                       UNION ALL SELECT id FROM other_activities)"""
            )

    def status(self, now: float) -> dict[str, Any]:
        def iso(value: str | None) -> str | None:
            return datetime.fromtimestamp(float(value), UTC).isoformat() if value else None

        counts = self.db.execute(
            f"""SELECT count(*), count(*) FILTER (WHERE completed IS NULL),
               count(*) FILTER (WHERE payload IS NOT NULL AND exported=0),
               count(*) FILTER (WHERE payload IS NOT NULL AND exported=1),
               count(*) FILTER (WHERE completed IS NOT NULL AND payload IS NULL),
               count(*) FILTER (WHERE completed IS NULL AND exported=1 AND {SUMMARY_ONLY})
               FROM activities"""
        ).fetchone()
        return {
            "initialized": self.meta("initialized") is not None,
            "history_request_result": json.loads(self.meta("history_request_result") or "null"),
            "archive_result": json.loads(self.meta("archive_result") or "null"),
            "sync_request_result": json.loads(self.meta("sync_request_result") or "null"),
            "garmin_retry_at": iso(str(self.garmin_retry_at())) if self.garmin_retry_at() else None,
            "last_successful_poll": iso(self.meta("watermark")),
            "last_listing_error": self.meta("listing_error"),
            "lookback_gap": json.loads(self.meta("lookback_gap") or "null"),
            "counts": dict(
                zip(
                    (
                        "seen",
                        "awaiting_import",
                        "awaiting_export",
                        "stored",
                        "pruned",
                        "awaiting_details",
                    ),
                    counts,
                )
            ),
            "recent_errors": [
                {"at": iso(str(t)), "stage": stage, "code": code}
                for t, stage, code in self.db.execute(
                    "SELECT occurred,stage,code FROM errors ORDER BY id DESC LIMIT 10"
                )
            ],
        }
