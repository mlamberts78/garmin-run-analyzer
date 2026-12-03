from __future__ import annotations

import argparse
import getpass
import json
import sys
from typing import Any

from .config import AppError, Config
from .planner_events import diagnose_event_goal
from .workout_model import RunningWorkout, parse_model, workout_summary
from .workout_service import WorkoutManager


def workout_command(cfg: Config, args: argparse.Namespace) -> dict[str, Any]:
    service = WorkoutManager(cfg)
    match args.workout_action:
        case "status":
            return service.status()
        case "auth":
            service.enabled()
            if not sys.stdin.isatty():
                raise AppError("workout_interactive_terminal_required")
            return service.authenticate(
                getpass.getpass("Garmin Connect email: "),
                getpass.getpass("Garmin Connect password: "),
                lambda: getpass.getpass("Garmin MFA code: "),
            )
        case "check":
            return service.session_check()
        case "logout":
            return service.session_check(forget=True)
        case "list":
            return service.list_workouts()
        case "diagnose-event":
            return diagnose_event_goal(service, args.event_id)
        case "preview":
            with args.file.open("rb") as stream:
                body = stream.read(64 * 1024 + 1)
            if len(body) > 64 * 1024:
                raise AppError("workout_preview_file_too_large")
            try:
                raw = json.loads(body)
            except (UnicodeError, ValueError):
                raise AppError("invalid_workout_definition") from None
            workout = parse_model(RunningWorkout, raw)
            return {"workout": workout.model_dump(), "summary": workout_summary(workout)}
        case _:
            raise AppError("workout_invalid_command")
