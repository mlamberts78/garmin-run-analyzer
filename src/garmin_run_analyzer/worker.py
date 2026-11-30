from __future__ import annotations

import json
import logging
import os
import random
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import AppError, Config
from .fit import FitRun
from .fit import parse as parse_fit
from .garmin import Run, Source
from .mail import Transport
from .normalize import Metrics
from .payload import VERSION, build, email_body
from .store import Store
from .util import (
    ENRICHMENT_CLAIM,
    ENRICHMENT_REQUEST,
    atomic_write,
    coaching_request_files,
    compact,
    utcnow,
)

LOG = logging.getLogger(__name__)
DELIVERY_ATTEMPTS = 8
GARMIN_IMPORT_BLOCKERS = {
    "garmin_http_401",
    "garmin_http_403",
    "garmin_http_429",
    "garmin_token_expired",
}


class Worker:
    def __init__(
        self,
        config: Config,
        store: Store,
        source: Source,
        transport: Transport,
        wait: Callable[[float], None],
        clock: Callable[[], datetime] = utcnow,
    ):
        self.cfg = config
        self.store = store
        self.source = source
        self.transport = transport
        self.wait = wait
        self.clock = clock

    def report(self, stage: str, code: str) -> None:
        now = self.clock().timestamp()
        self.store.error(now, stage, code)
        LOG.warning("%s %s", stage, code)

    def payload(self, run: Run, details: Metrics, fit: FitRun | None, warnings: list[str]) -> dict:
        return build(
            run,
            details,
            fit,
            self.cfg,
            warnings=warnings,
            history=self.store.history(run.start.timestamp()),
        )

    def bootstrap(self, days: int) -> int:
        self.publish_delivery_mode()
        started = self.clock()
        runs = self.source.list_runs(started - timedelta(days=days), started)
        count = 0
        with self.store.db:
            for run in runs:
                self.wait(0)
                if self.store.discover(run, started.timestamp(), auto_mail=False):
                    self.store.finish(
                        run.id,
                        started.timestamp(),
                        self.payload(run, {}, None, ["bootstrap_summary"]),
                    )
                    count += 1
            if not self.store.meta("initialized"):
                self.store.set_meta("initialized", str(started.timestamp()))
                self.store.set_meta("watermark", str(started.timestamp()))
        # Repair only local bootstrap exports during this command. Never enqueue existing runs here.
        self.store.export_pending(started.timestamp(), bootstrap_only=True)
        return count

    def poll(self, now: datetime) -> bool:
        watermark = self.store.meta("watermark")
        if watermark is None:
            raise AppError("bootstrap_required")
        last = datetime.fromtimestamp(float(watermark), UTC)
        if now < last:
            raise AppError("clock_before_watermark")
        if float(self.store.meta("poll_not_before") or 0) > now.timestamp():
            return False
        ideal = last - timedelta(days=self.cfg.overlap)
        earliest = now - timedelta(days=self.cfg.lookback)
        if ideal < earliest:
            with self.store.db:
                self.store.set_meta(
                    "lookback_gap", compact({"from": ideal.isoformat(), "to": earliest.isoformat()})
                )
            self.report("listing", "lookback_gap")
        try:
            runs = self.source.list_runs(max(ideal, earliest), now)
        except AppError as exc:
            with self.store.db:
                self.store.set_meta("listing_error", exc.code)
                if exc.retry_after:
                    self.store.set_meta(
                        "poll_not_before", str(self.clock().timestamp() + exc.retry_after)
                    )
            self.report("listing", exc.code)
            return False
        with self.store.db:
            for run in runs:
                self.store.discover(run, now.timestamp(), auto_mail=self.cfg.mode == "smtp")
            self.store.set_meta("watermark", str(now.timestamp()))
            self.store.db.execute(
                "DELETE FROM meta WHERE key IN ('listing_error','poll_not_before')"
            )
        return True

    def fetch_fit(self, run: Run) -> FitRun:
        result = parse_fit(self.source.download(run.id), self.cfg, self.wait)
        if abs(result.start - run.start.timestamp()) > 120:
            raise AppError("fit_activity_mismatch")
        return result

    def imports(self, now: float) -> bool:
        successful = True
        for row in self.store.import_due(now, self.cfg.batch):
            self.wait(0)
            run = Run(
                row["id"],
                row["kind"],
                datetime.fromtimestamp(row["started"], UTC),
                json.loads(row["metrics"]),
            )
            expired = now >= row["discovered"] + self.cfg.grace
            details = json.loads(row["details"]) if row["details"] is not None else None
            fit = None
            warnings = []
            stage = "details"
            try:
                if details is None:
                    try:
                        details = self.source.details(run.id)
                    except AppError as exc:
                        if not expired or exc.status in {401, 403, 429}:
                            raise
                        warnings.append("details_unavailable")
                        self.report(stage, exc.code)
                    else:
                        with self.store.db:
                            self.store.db.execute(
                                "UPDATE activities SET details=? WHERE id=?",
                                (compact(details), run.id),
                            )
                stage = "fit"
                fit = self.fetch_fit(run)
                if not fit.records and not expired:
                    raise AppError("fit_records_unavailable")
            except AppError as exc:
                successful = False
                self.report(stage, exc.code)
                if exc.status in {401, 403, 429} or not expired:
                    delay = max(exc.retry_after, min(3600, 60 * 2 ** min(row["attempts"], 6)))
                    if not expired:
                        delay = max(
                            exc.retry_after, min(delay, row["discovered"] + self.cfg.grace - now)
                        )
                    with self.store.db:
                        self.store.db.execute(
                            "UPDATE activities SET attempts=attempts+1,next_attempt=? WHERE id=?",
                            (self.clock().timestamp() + delay, run.id),
                        )
                    if exc.status in {401, 403, 429}:
                        with self.store.db:
                            self.store.set_meta("listing_error", exc.code)
                            if exc.retry_after:
                                self.store.set_meta(
                                    "poll_not_before",
                                    str(self.clock().timestamp() + exc.retry_after),
                                )
                        break
                    continue
                warnings.append("fit_unavailable")
            with self.store.db:
                self.store.finish(
                    run.id,
                    self.clock().timestamp(),
                    self.payload(run, details or {}, fit, warnings),
                )
        return successful

    def deliver(self, now: float) -> bool:
        if self.cfg.mode != "smtp":
            return True
        successful = True
        for row in self.store.delivery_due(now, self.cfg.batch):
            self.wait(0)
            key = row["activity_id"], row["version"]
            attempt = row["attempts"] + 1
            delay = min(21600, 60 * 2 ** min(attempt - 1, 9)) + random.uniform(0, 15)
            try:
                if row["version"] != VERSION or row["payload"] is None:
                    raise AppError("unsupported_outbox_payload")
                if attempt > DELIVERY_ATTEMPTS:
                    raise AppError("smtp_attempts_exhausted")
                body = email_body(json.loads(row["payload"]), self.cfg.email_limit)
                with self.store.db:
                    self.store.db.execute(
                        "UPDATE outbox SET attempts=?,next_attempt=? WHERE activity_id=? AND version=?",
                        (attempt, self.clock().timestamp() + delay, *key),
                    )
                resend = f"-r{row['generation']}" if row["generation"] else ""
                self.transport.send(
                    f"GARMIN-RUN {key[0]}",
                    body,
                    f"<garmin-run-{key[0]}-v{key[1]}{resend}@garmin-run-analyzer.invalid>",
                )
            except AppError as exc:
                successful = False
                busy = exc.code == "smtp_lock_busy"
                attempts = row["attempts"] if busy else min(attempt, DELIVERY_ATTEMPTS)
                retry_delay = 60 if busy else delay
                failed = not busy and (
                    attempt >= DELIVERY_ATTEMPTS
                    or exc.code
                    in {
                        "email_payload_exceeds_limit",
                        "invalid_payload_schema",
                        "unsupported_outbox_payload",
                    }
                )
                with self.store.db:
                    self.store.db.execute(
                        """UPDATE outbox SET state=?,error=?,attempts=?,next_attempt=?
                           WHERE activity_id=? AND version=?""",
                        (
                            "failed" if failed else "pending",
                            exc.code,
                            attempts,
                            self.clock().timestamp() + retry_delay,
                            *key,
                        ),
                    )
                self.report("delivery", exc.code)
            else:
                with self.store.db:
                    self.store.db.execute(
                        "UPDATE outbox SET state='sent',error=NULL,sent=? WHERE activity_id=? AND version=?",
                        (self.clock().timestamp(), *key),
                    )
        return successful

    def queue_requested_enrichment(self, now: float) -> int:
        claim = self.cfg.data / ENRICHMENT_CLAIM
        if not claim.is_file():
            try:
                (self.cfg.data / ENRICHMENT_REQUEST).replace(claim)
            except FileNotFoundError:
                return 0
        count = self.store.queue_enrichment(now)
        claim.unlink()
        return count

    def publish_delivery_mode(self) -> None:
        if self.store.meta("delivery_mode") != self.cfg.mode:
            with self.store.db:
                self.store.set_meta("delivery_mode", self.cfg.mode)

    def queue_requested_coaching(self, now: float) -> None:
        for activity_id, generation, path in coaching_request_files(self.cfg.data):
            self.wait(0)
            if self.cfg.mode == "local" or self.store.handle_coaching_request(
                activity_id, now, generation
            ):
                path.unlink(missing_ok=True)

    def export_and_deliver(self) -> bool:
        now = self.clock().timestamp()
        self.store.export_pending(now)
        self.queue_requested_coaching(now)
        return self.deliver(self.clock().timestamp())

    def process_dashboard_requests(self) -> None:
        now = self.clock().timestamp()
        self.publish_delivery_mode()
        historical = self.queue_requested_enrichment(now)
        # Deliver stored reports before making any Garmin requests.
        self.queue_requested_coaching(now)
        self.deliver(self.clock().timestamp())
        if historical and self.store.meta("listing_error") not in GARMIN_IMPORT_BLOCKERS:
            self.imports(self.clock().timestamp())
            self.export_and_deliver()

    def once(self) -> bool:
        now = self.clock()
        self.publish_delivery_mode()
        self.queue_requested_enrichment(now.timestamp())
        listed = self.poll(now)
        upstream = self.store.meta("listing_error")
        imported = (
            self.imports(self.clock().timestamp())
            if listed or upstream not in GARMIN_IMPORT_BLOCKERS
            else False
        )
        delivered = self.export_and_deliver()
        self.store.prune(now.timestamp() - self.cfg.retain * 86400)
        return listed and imported and delivered


def heartbeat(path: Path, phase: str) -> None:
    atomic_write(path, compact({"pid": os.getpid(), "at": utcnow().timestamp(), "phase": phase}))
