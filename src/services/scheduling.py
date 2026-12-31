"""Shared scheduling helpers for services and public config mappers."""

from datetime import datetime
from itertools import islice

from ..models.config import validate_cron_schedule
from ..models.resolved_config import ResolvedBackupConfig
from ..utils.due_times import due_after, next_due

SCHEDULE_PREVIEW_RUNS = 3


def next_run_datetime(schedule: str | None) -> datetime | None:
    return next_due(schedule, datetime.now().astimezone()) if schedule else None


def schedule_preview(schedule: str) -> list[str]:
    """Return the upcoming runs of a schedule for the config editor.

    Raises:
        ValueError: If the expression is invalid or never due.
    """
    validate_cron_schedule(schedule, example="'0 2 * * *'")
    runs = islice(due_after(schedule, datetime.now().astimezone()), SCHEDULE_PREVIEW_RUNS)
    return [run.strftime("%a, %Y-%m-%d %H:%M") for run in runs]


def backup_steps(backup: ResolvedBackupConfig) -> list[str]:
    steps = ["backup"]
    if backup.execution.retention:
        steps.append("retention")
    if backup.execution.cleanup:
        steps.append("cleanup")
    return steps


def scheduled_run_display(
    *,
    job: str,
    name: str,
    run_type: str,
    steps: str | None = None,
) -> dict[str, str | None]:
    if run_type == "backup":
        type_label, tone = "Backup", "info"
    elif run_type == "rclone":
        type_label, tone = "Rclone", "success"
    elif run_type == "workflow":
        type_label, tone = "Workflow", "neutral"
    else:
        type_label, tone = "Task", "neutral"
    secondary = None
    if steps and steps != run_type:
        secondary = steps
    return {
        "task_type_label": type_label,
        "task_type_tone": tone,
        "target_primary": f"{job}: {name}" if job and name else job or name or "Task",
        "target_secondary": secondary,
    }
