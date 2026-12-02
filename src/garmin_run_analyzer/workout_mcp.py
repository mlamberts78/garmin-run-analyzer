from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Annotated, Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .config import AppError
from .util import operational_error_code
from .workout_model import (
    Day,
    GarminId,
    PreviewId,
    RunningWorkout,
    TrainingPlan,
    WeeklyTrainingRoutine,
)
from .workout_service import WorkoutManager


async def result(
    action: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any
) -> dict[str, Any]:
    try:
        return await anyio.to_thread.run_sync(lambda: action(*args, **kwargs))
    except (AppError, OSError, sqlite3.Error) as exc:
        return {"status": "unavailable", "error": operational_error_code(exc)}


def register_workout_tools(server: FastMCP, service: WorkoutManager) -> None:
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
    write = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )
    destructive = ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
    )

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    )
    async def get_workout_management_status() -> dict[str, Any]:
        """Check local workout integration status and whether interactive Garmin Connect authentication is needed."""
        return await result(service.status)

    if not service.cfg.workouts.enabled:
        return

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    )
    async def get_weekly_training_routine() -> dict[str, Any]:
        """Read the athlete's saved Monday-to-Sunday preferences, local date and timezone. Read this before proposing a day or week plan. Preferences are guidance and do not schedule anything."""
        return await result(service.weekly_routine)

    @server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        )
    )
    async def save_weekly_training_routine(routine: WeeklyTrainingRoutine) -> dict[str, Any]:
        """Save the weekday preferences the athlete explicitly asks to remember. Omitted days stay unchanged. Set a day or notes to null to clear it. This changes local preferences only."""
        return await result(service.save_weekly_routine, routine)

    @server.tool(annotations=read)
    async def preview_running_workout(workout: RunningWorkout) -> dict[str, Any]:
        """Preview a running workout in seconds, metres, bpm, watts, steps/minute, and pace in seconds/km or m:ss. A repeat can skip its final recovery. Use when the athlete wants to see a proposal before any Garmin write."""
        return await result(service.preview, workout, "mcp")

    @server.tool(annotations=write)
    async def create_running_workout(
        preview_id: PreviewId | None = None,
        workout: RunningWorkout | None = None,
    ) -> dict[str, Any]:
        """After an explicit request to save a reusable Garmin workout, pass either its full undated definition or an MCP preview ID. This writes to the Garmin workout library."""
        return await submit_running("create", preview_id, workout)

    @server.tool(annotations=write)
    async def create_and_schedule_running_workout(
        preview_id: PreviewId | None = None,
        workout: RunningWorkout | None = None,
    ) -> dict[str, Any]:
        """After an explicit request to put a run in Garmin, pass either a full workout or an MCP preview ID. A full workout with no date uses today in the athlete's timezone. Calendar conflicts are protected. Watch synchronization is unknown."""
        return await submit_running("create_schedule", preview_id, workout)

    async def submit_running(
        operation: str, preview_id: str | None, workout: RunningWorkout | None
    ) -> dict[str, Any]:
        if (preview_id is None) == (workout is None):
            return {"status": "unavailable", "error": "workout_exactly_one_input_required"}
        if workout is not None:
            return await result(service.submit_workout, operation, workout)
        return await result(service.publish, preview_id, operation, direct_mcp=True)

    @server.tool(annotations=destructive)
    async def replace_scheduled_running_workout(
        occurrence_id: GarminId, workout: RunningWorkout
    ) -> dict[str, Any]:
        """After an explicit request to replace one scheduled run, pass its managed occurrence ID from get_scheduled_workouts and the new workout. A date, if supplied, must match the original. Verifies the new appointment before removing the old one and keeps the original workout definition. External or ambiguous appointments are protected."""
        return await result(service.submit_replacement, occurrence_id, workout)

    @server.tool(annotations=read)
    async def get_workouts(
        offset: Annotated[int, Field(ge=0, le=10000)] = 0,
        limit: Annotated[int, Field(ge=1, le=30)] = 20,
        running_only: bool = False,
    ) -> dict[str, Any]:
        """List a page of Garmin Connect workout definitions and identify managed entries."""
        return await result(service.list_workouts, offset, limit, running_only)

    @server.tool(annotations=read)
    async def get_workout_details(workout_id: GarminId) -> dict[str, Any]:
        """Read a specific Garmin workout, including normalized steps and the saved definition for managed workouts."""
        return await result(service.details, workout_id)

    @server.tool(annotations=read)
    async def get_scheduled_workouts(start_date: Day, end_date: Day) -> dict[str, Any]:
        """Read scheduled Garmin workouts and local plan entries over 1–90 calendar days. Includes occurrence IDs when Garmin returns them. Coach plans may be incomplete."""
        return await result(service.scheduled, start_date, end_date)

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    )
    async def compare_planned_training(start_date: Day, end_date: Day) -> dict[str, Any]:
        """Compare local managed workouts with completed activities. Inferred matches need both recorded name and step evidence."""
        return await result(service.completed, start_date, end_date)

    @server.tool(annotations=read)
    async def preview_workout_change(
        operation: Literal["schedule", "reschedule", "unschedule", "update", "delete"],
        workout_id: GarminId | None = None,
        occurrence_id: GarminId | None = None,
        scheduled_date: Day | None = None,
        workout: RunningWorkout | None = None,
    ) -> dict[str, Any]:
        """Preview an exact change to a managed workout. Use workout_id for schedule, update or delete and occurrence_id for a move or removal. Include the new date for schedule or move, or a full undated definition for update. Standalone deletion and removal still require the dashboard confirmation."""
        return await result(
            service.preview_mutation,
            operation,
            "mcp",
            workout_id=workout_id,
            occurrence_id=occurrence_id,
            day=scheduled_date,
            workout=workout,
        )

    @server.tool(annotations=write)
    async def schedule_workout(preview_id: PreviewId) -> dict[str, Any]:
        """After an explicit user request, schedule the workout and date bound to the MCP preview."""
        return await result(service.publish, preview_id, "schedule", direct_mcp=True)

    @server.tool(annotations=destructive)
    async def reschedule_workout(preview_id: PreviewId) -> dict[str, Any]:
        """After an explicit user request, move the managed calendar occurrence to its MCP-previewed date. Keeps the workout definition."""
        return await result(service.publish, preview_id, "reschedule", direct_mcp=True)

    @server.tool(annotations=destructive)
    async def update_workout(preview_id: PreviewId) -> dict[str, Any]:
        """After an explicit request to edit the reusable definition, apply the full replacement from its MCP preview. Every scheduled use shares the definition. Use replace_scheduled_running_workout to change just one day."""
        return await result(service.publish, preview_id, "update", direct_mcp=True)

    @server.tool(annotations=destructive)
    async def unschedule_workout(preview_id: PreviewId) -> dict[str, Any]:
        """Remove the approved, explicitly confirmed calendar occurrence. Keeps the reusable workout."""
        return await result(service.publish, preview_id, "unschedule")

    @server.tool(annotations=destructive)
    async def delete_workout(preview_id: PreviewId) -> dict[str, Any]:
        """Delete the specifically confirmed managed workout after any scheduled uses have been cleared."""
        return await result(service.publish, preview_id, "delete")

    @server.tool(annotations=read)
    async def preview_training_plan(plan: TrainingPlan) -> dict[str, Any]:
        """Preview a dated running plan with weekly totals and calendar conflicts. Rest days and other sessions such as rowing are local plan entries."""
        return await result(service.preview_plan, plan, "mcp")

    @server.tool(annotations=write)
    async def publish_training_plan(
        preview_id: PreviewId | None = None,
        plan: TrainingPlan | None = None,
    ) -> dict[str, Any]:
        """When the athlete explicitly asks to put a week plan in Garmin, pass either a full dated plan or its MCP preview ID. Continue any in-progress batches as part of the same request. Rest days and cross-training stay local."""
        if (preview_id is None) == (plan is None):
            return {"status": "unavailable", "error": "workout_exactly_one_input_required"}
        if plan is not None:
            return await result(service.submit_plan, plan)
        return await result(service.publish, preview_id, "plan", direct_mcp=True)

    @server.tool(annotations=write)
    async def continue_training_plan(operation_id: PreviewId) -> dict[str, Any]:
        """Continue the next bounded batch of the same explicitly requested plan. Repeat while status is in_progress, and report conflicts or partial results."""
        return await result(service.continue_plan, operation_id)

    @server.tool(annotations=read)
    async def preview_training_plan_retry(operation_id: PreviewId) -> dict[str, Any]:
        """Preview only failed or unpublished entries from a previous plan. Reconciles existing Garmin definitions when the athlete requests the retry."""
        return await result(service.retry_plan, operation_id, "mcp")

    @server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    )
    async def get_workout_operation(operation_id: PreviewId) -> dict[str, Any]:
        """Read the state and outcome of a pending approval or publication, including any partial result."""

        def find():
            item = service.inspect_request(operation_id)
            return {
                "operation_id": operation_id,
                "operation": item["operation"],
                "state": item["state"],
                "result": item["result"],
            }

        return await result(find)
