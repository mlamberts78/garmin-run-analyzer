from __future__ import annotations

import json
import logging
from pathlib import Path

import anyio
import httpx

from .config import AppError
from .util import atomic_write, compact, operational_error_code, parse_time, utcnow

LOG = logging.getLogger(__name__)
STATUS_FILE = "mcp-tunnel-status.json"
LAST_REPORT_FILE = "mcp-last-report-at"
CHECK_SECONDS = 15


async def probe_tunnel(client: httpx.AsyncClient) -> str:
    try:
        async with client.stream("GET", "http://mcp-tunnel:8080/readyz") as response:
            return {200: "ready", 503: "not_ready"}.get(response.status_code, "unavailable")
    except httpx.HTTPError:
        return "unavailable"


async def monitor_tunnel(data: Path) -> None:
    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
        while True:
            state = await probe_tunnel(client)
            snapshot = compact({"state": state, "checked_at": utcnow().isoformat()})
            try:
                await anyio.to_thread.run_sync(atomic_write, data / STATUS_FILE, snapshot)
            except OSError as exc:
                LOG.warning("tunnel status %s", operational_error_code(exc))
            await anyio.sleep(CHECK_SECONDS)


def read_tunnel_status(data: Path) -> dict[str, str | None]:
    try:
        with (data / STATUS_FILE).open(encoding="utf-8") as stream:
            snapshot = json.loads(stream.read(1024))
        checked_at = parse_time(snapshot["checked_at"])
        state = snapshot["state"]
        if state in {"ready", "not_ready", "unavailable"}:
            if not 0 <= (utcnow() - checked_at).total_seconds() <= 3 * CHECK_SECONDS:
                state = "stale"
            return {"state": state, "checked_at": checked_at.isoformat()}
    except (AppError, OSError, ValueError, KeyError, TypeError):
        pass
    return {"state": "unknown", "checked_at": None}


def last_mcp_report(data: Path) -> str | None:
    try:
        with (data / LAST_REPORT_FILE).open(encoding="utf-8") as stream:
            return parse_time(stream.read(64).strip()).isoformat()
    except (AppError, OSError, ValueError):
        return None
