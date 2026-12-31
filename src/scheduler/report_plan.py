"""Compare planned with actually started runs for the periodic report.

Due times are handled as naive local wall-clock times, because that is what a
cron expression describes. A started run is matched to the due time that
triggered it, not to its own start time: a tick can start a run shortly after a
report window has ended.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from croniter import CroniterBadDateError, croniter

from ..models.resolved_config import ResolvedAppConfig
from ..notifications.events import NotificationReportScheduledTask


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


def due_time(schedule: str, moment: datetime) -> datetime | None:
    """Return the latest due time at or before ``moment`` as local wall-clock time."""
    try:
        due: datetime = croniter(
            schedule, _wall_clock(moment) + timedelta(microseconds=1)
        ).get_prev(datetime)
    except (CroniterBadDateError, ValueError):
        return None
    return due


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
    start, end = _wall_clock(since), _wall_clock(until)
    result: list[NotificationReportScheduledTask] = []
    for task in tasks:
        planned = _due_times(task.schedule, start, end)
        if planned:
            started = len(planned & triggered.get(task.target, set()))
            result.append(
                NotificationReportScheduledTask(
                    job=task.job, target=task.target, planned=len(planned), started=started
                )
            )
    return tuple(result)


def _due_times(schedule: str, start: datetime, end: datetime) -> set[datetime]:
    due_times: set[datetime] = set()
    try:
        cron = croniter(schedule, start - timedelta(microseconds=1))
        while (due := cron.get_next(datetime)) < end:
            due_times.add(due)
    except (CroniterBadDateError, ValueError):
        pass
    return due_times


def _wall_clock(moment: datetime) -> datetime:
    return moment.astimezone().replace(tzinfo=None)
