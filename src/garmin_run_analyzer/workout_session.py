from __future__ import annotations

import logging
import os
import stat
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from importlib.metadata import PackageNotFoundError, version
from tempfile import TemporaryDirectory
from typing import Any

from .config import AppError, Config


def library_version() -> str | None:
    try:
        return version("garminconnect")
    except PackageNotFoundError:
        return None


def translate_error(exc: Exception) -> AppError:
    if isinstance(exc, AppError):
        return exc
    root: BaseException | None = exc
    blocked = False
    while root is not None:
        response = getattr(root, "response", None)
        code = getattr(response, "status_code", None)
        name = type(root).__name__
        if code == 429 or name == "GarminConnectTooManyRequestsError":
            header = getattr(response, "headers", {}).get("Retry-After", "")
            try:
                delay = (
                    float(header)
                    if str(header).isdigit()
                    else (
                        parsedate_to_datetime(header).astimezone(UTC) - datetime.now(UTC)
                    ).total_seconds()
                )
            except (TypeError, ValueError, OverflowError):
                delay = 0
            return AppError("workout_garmin_rate_limited", status=429, retry_after=max(0, delay))
        if code in {400, 404, 409, 422}:
            return AppError(f"workout_garmin_http_{code}", status=code)
        if name == "GarminConnectNotFoundError":
            return AppError("workout_garmin_http_404", status=404)
        if code in {401, 403} or name == "GarminConnectAuthenticationError":
            blocked = True
        root = root.__cause__
    if blocked:
        return AppError("workout_reauthentication_required", status=401)
    if isinstance(exc, ImportError):
        return AppError("workout_library_unavailable")
    return AppError("workout_garmin_unavailable")


def sdk_client(timeout: int, email: str | None = None, password: str | None = None, prompt=None):
    from garminconnect import Garmin

    logger = logging.getLogger("garminconnect")
    logger.setLevel(logging.CRITICAL + 1)
    logger.propagate = False
    garmin = Garmin(email, password, prompt_mfa=prompt, retry_attempts=0)
    # The pinned SDK applies this common timeout to its own API requests.
    client: Any = garmin.client
    transport = client._run_request

    def request(method: str, path: str, **kwargs: Any):
        kwargs.setdefault("timeout", timeout)
        return transport(method, path, **kwargs)

    client._run_request = request
    return garmin


class WorkoutSession:
    def __init__(self, config: Config, factory=sdk_client):
        self.cfg = config
        self.factory = factory
        self.directory = config.workouts.tokens or config.data / "garmin-connect-tokens"
        self.path = self.directory / "garmin_tokens.json"
        self.client: Any = None
        self.generation: int | None = None

    def token_info(self) -> os.stat_result:
        if self.path.is_symlink() or self.directory.is_symlink():
            raise AppError("workout_token_storage_unsafe")
        try:
            info = self.path.stat()
        except FileNotFoundError:
            raise AppError("workout_authentication_required") from None
        if not stat.S_ISREG(info.st_mode) or (
            os.name == "posix" and (info.st_mode & 0o077 or self.directory.stat().st_mode & 0o077)
        ):
            raise AppError("workout_token_storage_unsafe")
        return info

    def get(self):
        modified = self.token_info().st_mtime_ns
        if self.client is None or modified != self.generation:
            client = self.factory(self.cfg.workouts.timeout)
            status, _ = client.login(str(self.directory))
            if status is not None:
                raise AppError("workout_reauthentication_required", status=401)
            self.client = client
            self.generation = self.token_info().st_mtime_ns
        return self.client

    def authenticate(self, email: str, password: str, prompt) -> None:
        if not email or not password:
            raise AppError("workout_credentials_required")
        if self.directory.is_symlink() or self.path.is_symlink():
            raise AppError("workout_token_storage_unsafe")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix" and self.directory.stat().st_mode & 0o077:
            raise AppError("workout_token_storage_unsafe")
        client = self.factory(self.cfg.workouts.timeout, email, password, prompt)
        with TemporaryDirectory(dir=self.directory) as bootstrap:
            status, _ = client.login(bootstrap)
            if status is not None:
                raise AppError("workout_reauthentication_required", status=401)
            client.client.dump(str(self.directory))
        self.client = None
        self.token_info()

    def forget(self) -> None:
        if self.directory.is_symlink() or self.path.is_symlink():
            raise AppError("workout_token_storage_unsafe")
        self.path.unlink(missing_ok=True)
        self.client = None
        self.generation = None

    def status(self) -> str:
        try:
            self.token_info()
        except AppError as exc:
            return exc.code
        return "token_saved"
