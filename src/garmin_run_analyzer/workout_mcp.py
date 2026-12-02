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
from .workout_model import Day, GarminId, PreviewId, RunningWorkout, TrainingPlan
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

    @server.tool(annotations=read)
    async def preview_running_workout(workout: RunningWorkout) -> dict[str, Any]:
        """Validate a running workout using seconds, metres, bpm, watts, steps/minute, and pace in seconds/km or m:ss. Include scheduled_date only when requested. A repeat can skip its final recovery. Returns an approval URL without writing to Garmin."""
        return await result(service.preview, workout, "mcp")

    @server.tool(annotations=write)
    async def create_running_workout(preview_id: PreviewId) -> dict[str, Any]:
        """Publish the exact undated workout after the athlete approves it in the Training Planner. Creates a reusable definition and verifies it in Garmin Connect."""
        return await result(service.publish, preview_id, "create")

    @server.tool(annotations=write)
    async def create_and_schedule_running_workout(preview_id: PreviewId) -> dict[str, Any]:
        """Publish the exact dated workout after dashboard approval. Creation and calendar publication have separate outcomes. Watch synchronization is unknown."""
        return await result(service.publish, preview_id, "create_schedule")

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
        """Read scheduled workouts over 1–90 local calendar days. Includes schedule occurrence IDs where Garmin returns them. Coach plans may be incomplete."""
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
        """Preview an exact change to a managed workout. Use workout_id for schedule, update or delete and occurrence_id for a move or removal. Include a date for schedule/move and a full undated definition for update. Ask the athlete to open and approve the returned URL."""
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
        """Schedule the workout and date bound to a dashboard-approved schedule preview."""
        return await result(service.publish, preview_id, "schedule")

    @server.tool(annotations=destructive)
    async def reschedule_workout(preview_id: PreviewId) -> dict[str, Any]:
        """Move the approved managed calendar occurrence to its previewed date. Keeps the workout definition."""
        return await result(service.publish, preview_id, "reschedule")

    @server.tool(annotations=destructive)
    async def update_workout(preview_id: PreviewId) -> dict[str, Any]:
        """Replace the complete definition of an approved managed workout in place. Retains the workout ID."""
        return await result(service.publish, preview_id, "update")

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
        """Preview a dated running plan with explicit rest days, known weekly totals, conflicts and duplicate candidates. Publication requires dashboard approval."""
        return await result(service.preview_plan, plan, "mcp")

    @server.tool(annotations=write)
    async def publish_training_plan(preview_id: PreviewId) -> dict[str, Any]:
        """Start the exact approved plan. If status is in_progress, use continue_training_plan with operation_id for the next batch. Rest days stay local."""
        return await result(service.publish, preview_id, "plan")

    @server.tool(annotations=write)
    async def continue_training_plan(operation_id: PreviewId) -> dict[str, Any]:
        """Continue the next bounded batch of the exact previously approved plan. No new approval is needed for outstanding entries in that operation."""
        return await result(service.continue_plan, operation_id)

    @server.tool(annotations=read)
    async def preview_training_plan_retry(operation_id: PreviewId) -> dict[str, Any]:
        """Preview only failed or unpublished entries from a previous plan. Reconciles existing Garmin definitions when the approved retry is executed."""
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
