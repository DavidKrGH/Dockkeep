"""Compare planned with actually started runs for the periodic report.

A started run is matched to the due time that triggered it, not to its own start
time: a tick can start a run shortly after a report window has ended.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import takewhile

from ..models.resolved_config import ResolvedAppConfig
from ..notifications.events import NotificationReportScheduledTask
from ..utils.due_times import due_after


@dataclass(frozen=True)
class ScheduledTask:
    """A task with its own schedule."""

    job: str
    target: str
    schedule: str


def scheduled_tasks(config: ResolvedAppConfig) -> list[ScheduledTask]:
    """Return every backup, workflow, and Rclone task that has a schedule."""
    tasks: list[ScheduledTask] = []
    for job_name, job in config.jobs.items():
        schedules = [
            *(("backup", name, backup.schedule) for name, backup in job.backup.items()),
            *(("workflow", name, workflow.schedule) for name, workflow in job.workflows.items()),
            *(("rclone", name, rclone.schedule) for name, rclone in job.rclone.items()),
        ]
        tasks.extend(
            ScheduledTask(job_name, f"{job_name}.{task_type}.{name}", schedule)
            for task_type, name, schedule in schedules
            if schedule
        )
    return tasks


def compare_plan(
    tasks: Iterable[ScheduledTask],
    triggered: Mapping[str, set[datetime]],
    *,
    since: datetime,
    until: datetime,
) -> tuple[NotificationReportScheduledTask, ...]:
    """Count planned and started runs per task with a due time in ``[since, until)``.

    Args:
        tasks: Tasks to evaluate.
        triggered: Due times that led to a run, per task target.
        since: Start of the counted period.
        until: End of the counted period.
    """
    result: list[NotificationReportScheduledTask] = []
    for task in tasks:
        planned = _due_times(task.schedule, since, until)
        if planned:
            started = len(planned & triggered.get(task.target, set()))
            result.append(
                NotificationReportScheduledTask(
                    job=task.job, target=task.target, planned=len(planned), started=started
                )
            )
    return tuple(result)


def _due_times(schedule: str, start: datetime, end: datetime) -> set[datetime]:
    due_times = due_after(schedule, start - timedelta(microseconds=1))
    return set(takewhile(lambda due: due < end, due_times))
