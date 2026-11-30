from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import AppError
from .garmin import Run
from .normalize import Metrics
from .payload import VERSION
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
)

SUMMARY_ONLY = (
    "EXISTS (SELECT 1 FROM json_each(payload,'$.warnings') WHERE value='bootstrap_summary')"
)
ENRICHABLE = f"""exported=1 AND completed IS NOT NULL AND auto_mail=0 AND {SUMMARY_ONLY}
    AND NOT EXISTS (SELECT 1 FROM outbox WHERE outbox.activity_id=activities.id
                    AND outbox.state IN ('pending','failed'))"""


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

    def discover(self, run: Run, now: float, auto_mail: bool) -> bool:
        cursor = self.db.execute(
            """INSERT OR IGNORE INTO activities(id,kind,started,discovered,metrics,auto_mail)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (run.id, run.kind, run.start.timestamp(), now, compact(run.metrics), auto_mail),
        )
        return cursor.rowcount == 1

    def history(self, start: float) -> list[tuple[datetime, str, Metrics]]:
        return [
            (datetime.fromtimestamp(r[0], UTC), r[1], json.loads(r[2]))
            for r in self.db.execute(
                """SELECT started, kind, metrics FROM activities
               WHERE started>=? AND started<? AND metrics IS NOT NULL ORDER BY started,id""",
                (start - 42 * 86400, start),
            )
        ]

    def import_due(self, now: float, batch: int) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT * FROM activities WHERE completed IS NULL AND next_attempt<=?
               ORDER BY payload IS NOT NULL, CASE WHEN payload IS NULL THEN started ELSE -started END,id
               LIMIT ?""",
            (now, batch),
        ).fetchall()

    def finish(self, activity_id: int, now: float, payload: dict[str, Any]) -> None:
        metrics = {
            key: entry["value"]
            for key, entry in payload["metrics"].items()
            if entry["value"] is not None
        }
        self.db.execute(
            "UPDATE activities SET completed=?, payload=?, metrics=?, details=NULL, exported=0 WHERE id=?",
            (now, compact(payload), compact(metrics), activity_id),
        )

    def export_pending(self, now: float, *, bootstrap_only: bool = False) -> int:
        self.exports.mkdir(mode=0o700, exist_ok=True)
        count = 0
        rows = self.db.execute(
            f"""SELECT id, payload, auto_mail FROM activities WHERE payload IS NOT NULL AND exported=0
               AND (?=0 OR {SUMMARY_ONLY})""",
            (bootstrap_only,),
        )
        for row in rows.fetchall():
            atomic_write(self.exports / f"{row['id']}.json", row["payload"] + "\n")
            with self.db:
                self.db.execute("UPDATE activities SET exported=1 WHERE id=?", (row["id"],))
                if row["auto_mail"]:
                    self.queue(row["id"], now)
            count += 1
        return count

    def queue(self, activity_id: int, now: float) -> bool:
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO outbox(activity_id,version,queued) VALUES (?, ?, ?)",
            (activity_id, VERSION, now),
        )
        return cursor.rowcount == 1

    def recent_runs(self, page_size: int, offset: int) -> list[sqlite3.Row]:
        return self.db.execute(
            f"""SELECT id, kind, started, metrics, json_extract(payload, '$.partial') AS partial,
                      {SUMMARY_ONLY} AS summary_only, completed IS NULL AS enriching
               FROM activities WHERE payload IS NOT NULL AND exported=1
               ORDER BY started DESC,id DESC LIMIT ? OFFSET ?""",
            (page_size, offset),
        ).fetchall()

    def enrichable_count(self) -> int:
        return int(
            self.db.execute(f"SELECT count(*) FROM activities WHERE {ENRICHABLE}").fetchone()[0]
        )

    def queue_enrichment(self, now: float) -> int:
        # Keep the current export available and give the detail fetch a new retry window.
        with self.db:
            cursor = self.db.execute(
                f"""UPDATE activities SET completed=NULL, discovered=?, attempts=0, next_attempt=0
                    WHERE {ENRICHABLE}""",
                (now,),
            )
            return cursor.rowcount

    def run_export(self, activity_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            """SELECT activities.payload, activities.completed, activities.next_attempt AS details_retry_at,
                      outbox.state, outbox.error, outbox.generation,
                      outbox.next_attempt AS delivery_retry_at
               FROM activities LEFT JOIN outbox
                 ON outbox.activity_id=activities.id AND outbox.version=?
               WHERE activities.id=? AND activities.exported=1 AND activities.payload IS NOT NULL""",
            (VERSION, activity_id),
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

    def handle_coaching_request(self, activity_id: int, now: float, generation: int | None) -> bool:
        row = self.db.execute(
            "SELECT completed,exported FROM activities WHERE id=? AND payload IS NOT NULL",
            (activity_id,),
        ).fetchone()
        if row is None:
            return True
        if row["completed"] is None or not row["exported"]:
            return False
        with self.db:
            if generation is None:
                self.queue(activity_id, now)
            else:
                self.db.execute(
                    """UPDATE outbox SET generation=generation+1, queued=?, state='pending',
                              next_attempt=0, attempts=0, error=NULL, sent=NULL
                       WHERE activity_id=? AND version=? AND generation=?
                         AND state IN ('sent','failed')""",
                    (now, activity_id, VERSION, generation),
                )
        return True

    def queue_latest(self, now: float) -> tuple[int, bool]:
        row = self.db.execute(
            """SELECT id,completed FROM activities WHERE exported=1 AND payload IS NOT NULL
               ORDER BY started DESC,id DESC LIMIT 1"""
        ).fetchone()
        if row is None:
            raise AppError("no_stored_run")
        if row["completed"] is None:
            raise AppError("run_import_in_progress")
        with self.db:
            return row[0], self.queue(row[0], now)

    def delivery_due(self, now: float, batch: int) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT outbox.*, activities.payload FROM outbox JOIN activities
                 ON activities.id = outbox.activity_id
               WHERE outbox.state='pending' AND outbox.next_attempt<=?
               ORDER BY outbox.queued,outbox.activity_id LIMIT ?""",
            (now, batch),
        ).fetchall()

    def prune(self, before: float) -> None:
        for row in self.db.execute(
            """SELECT id FROM activities WHERE completed<? AND payload IS NOT NULL AND exported=1
               AND NOT EXISTS (SELECT 1 FROM outbox WHERE outbox.activity_id=activities.id
                               AND outbox.state IN ('pending','failed'))""",
            (before,),
        ).fetchall():
            (self.exports / f"{row[0]}.json").unlink(missing_ok=True)
            with self.db:
                self.db.execute(
                    "UPDATE activities SET payload=NULL,metrics=NULL,started=0,kind='pruned' WHERE id=?",
                    (row[0],),
                )

    def status(self, now: float) -> dict[str, Any]:
        def iso(value: str | None) -> str | None:
            return datetime.fromtimestamp(float(value), UTC).isoformat() if value else None

        oldest = self.db.execute("SELECT min(queued) FROM outbox WHERE state='pending'").fetchone()[
            0
        ]
        counts = self.db.execute(
            f"""SELECT count(*), count(*) FILTER (WHERE completed IS NULL),
               count(*) FILTER (WHERE payload IS NOT NULL AND exported=0),
               count(*) FILTER (WHERE payload IS NOT NULL AND exported=1),
               count(*) FILTER (WHERE completed IS NOT NULL AND payload IS NULL),
               count(*) FILTER (WHERE completed IS NULL AND exported=1 AND {SUMMARY_ONLY})
               FROM activities"""
        ).fetchone()
        states = {key: 0 for key in ("pending", "failed", "sent")}
        states.update(self.db.execute("SELECT state,count(*) FROM outbox GROUP BY state"))
        return {
            "initialized": self.meta("initialized") is not None,
            "delivery_mode": self.meta("delivery_mode"),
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
            "delivery": {
                **states,
                "oldest_pending_seconds": max(0, int(now - oldest)) if oldest is not None else None,
                "recent_failed": [
                    dict(row)
                    for row in self.db.execute(
                        "SELECT activity_id,version,attempts,error FROM outbox WHERE state='failed' "
                        "ORDER BY next_attempt DESC LIMIT 10"
                    )
                ],
            },
            "recent_errors": [
                {"at": iso(str(t)), "stage": stage, "code": code}
                for t, stage, code in self.db.execute(
                    "SELECT occurred,stage,code FROM errors ORDER BY id DESC LIMIT 10"
                )
            ],
        }
