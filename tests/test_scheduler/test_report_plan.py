"""Tests for the comparison of planned and started runs in the periodic report."""

import asyncio
import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from src.models.config import RawAppConfig
from src.models.resolve import resolve_config
from src.notifications.events import NotificationDispatchResult, NotificationReportEvent
from src.scheduler.cron import CronScheduler
from src.scheduler.report_plan import ScheduledTask, compare_plan
from src.services.run_manager import RunKind, RunOrigin, RunRecord, RunStatus
from src.utils.due_times import latest_due

WEEK_START = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
WEEK_END = WEEK_START + timedelta(days=7)
TARGET = "demo.backup.local"


@pytest.fixture()
def berlin(monkeypatch: pytest.MonkeyPatch) -> Iterator[ZoneInfo]:
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    yield ZoneInfo("Europe/Berlin")
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(autouse=True)
def utc() -> Iterator[None]:
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    yield
    if previous is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = previous
    time.tzset()


def _scheduler(tmp_path: Path, *, owner: str = "gui") -> CronScheduler:
    config = resolve_config(
        RawAppConfig.model_validate(
            {
                "global": {"notifications": {"report_schedule": "0 8 * * 1"}},
                "jobs": {
                    "demo": {
                        "backup": {
                            "local": {
                                "repository": "/repo",
                                "sources": ["/data"],
                                "schedule": "0 2 * * *",
                            }
                        }
                    }
                },
            }
        )
    )
    scheduler = CronScheduler(
        config,
        lock_dir=tmp_path,
        log_base_dir=tmp_path,
        owner=owner,  # type: ignore[arg-type]
        socket_path=tmp_path / "ctl.sock",
        history_db_path=tmp_path / "appdata.db",
    )
    scheduler._start_time = WEEK_START - timedelta(days=30)
    return scheduler


def _record(
    started_at: datetime, *, origin: RunOrigin = RunOrigin.SCHEDULER, running: bool = False
) -> RunRecord:
    return RunRecord(
        run_id=f"{origin.value}-{started_at.isoformat()}",
        origin=origin,
        run_kind=RunKind.JOB_TASK,
        job="demo",
        task_type="backup",
        task_name="local",
        status=RunStatus.RUNNING if running else RunStatus.SUCCESS,
        started_at=started_at,
        finished_at=None if running else started_at + timedelta(minutes=1),
    )


def _report(
    scheduler: CronScheduler, now: datetime, *, tick_seconds: float = 60
) -> NotificationReportEvent:
    async def run() -> NotificationReportEvent:
        scheduler._last_check_time = now - timedelta(seconds=tick_seconds)
        with (
            patch("src.scheduler.cron.NotificationDispatcher") as dispatcher_cls,
            patch.object(scheduler, "_run_backup", new=AsyncMock()),
        ):
            dispatcher_cls.return_value.notify_report.return_value = NotificationDispatchResult(
                attempted=1, succeeded=1, failed=0
            )
            await scheduler._check_and_run(now)
            event = dispatcher_cls.return_value.notify_report.call_args.args[0]
            assert isinstance(event, NotificationReportEvent)
            return event

    return asyncio.run(run())


def _fill_history(scheduler: CronScheduler, *records: RunRecord) -> None:
    async def run() -> None:
        assert scheduler._run_history_service is not None
        for record in records:
            await scheduler._run_history_service.create_run(record)
            await scheduler._run_history_service.record(record)

    asyncio.run(run())


def _night(day: int) -> datetime:
    return datetime(2026, 1, 5, 2, 0, 20, tzinfo=UTC) + timedelta(days=day)


def test_report_counts_missed_runs_and_ignores_manual_ones(tmp_path: Path) -> None:
    scheduler = _scheduler(tmp_path)
    _fill_history(
        scheduler,
        _record(_night(-7)),
        *(_record(_night(day)) for day in (1, 2, 5, 6)),
        _record(_night(7), running=True),
        _record(_night(3), origin=RunOrigin.MANUAL),
    )

    event = _report(scheduler, WEEK_END + timedelta(seconds=10))

    assert [(t.target, t.planned, t.started, t.missed) for t in event.scheduled] == [
        (TARGET, 7, 5, 2)
    ]
    assert event.scheduled_since is None


def test_report_counts_only_since_config_change(tmp_path: Path) -> None:
    scheduler = _scheduler(tmp_path)
    _fill_history(scheduler, _record(_night(-7)), _record(_night(6)), _record(_night(7)))
    changed = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    scheduler._config_mtime = changed.timestamp()

    event = _report(scheduler, WEEK_END + timedelta(seconds=10))

    assert [(t.planned, t.started) for t in event.scheduled] == [(2, 2)]
    assert event.scheduled_since == changed


def test_pruned_history_does_not_look_like_missed_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DK_APPDATA_RETENTION_COUNT", "3")
    scheduler = _scheduler(tmp_path)
    _fill_history(scheduler, *(_record(_night(day)) for day in range(-7, 8)))

    event = _report(scheduler, WEEK_END + timedelta(seconds=10))

    assert event.scheduled
    assert all(task.missed == 0 for task in event.scheduled)
    assert event.scheduled_since is not None


def test_history_error_omits_plan_but_sends_report(tmp_path: Path) -> None:
    scheduler = _scheduler(tmp_path)
    history = AsyncMock()
    history.list_finished_between.return_value = []
    history.list_scheduled_starts.side_effect = OSError("database is locked")
    scheduler._run_history_service = history

    event = _report(scheduler, WEEK_END + timedelta(seconds=10))

    assert (event.scheduled, event.scheduled_since) == ((), None)


def test_task_due_just_before_report_and_started_in_same_tick_is_not_missed(
    tmp_path: Path,
) -> None:
    scheduler = _scheduler(tmp_path)
    scheduler.config.jobs["demo"].backup["local"].schedule = "59 7 * * 1"
    _fill_history(scheduler, _record(_night(-7)))

    event = _report(scheduler, WEEK_END + timedelta(milliseconds=500), tick_seconds=61)

    assert [(t.planned, t.started) for t in event.scheduled] == [(1, 1)]


def test_cli_mode_compares_runs_triggered_by_this_process(tmp_path: Path) -> None:
    scheduler = _scheduler(tmp_path, owner="scheduler-cli")
    assert scheduler._run_history_service is None
    scheduler._start_time = WEEK_START + timedelta(days=4)

    async def tick(now: datetime) -> None:
        scheduler._last_check_time = now - timedelta(seconds=60)
        with patch.object(scheduler, "_run_backup", new=AsyncMock()):
            await scheduler._check_and_run(now)

    asyncio.run(tick(_night(5)))
    asyncio.run(tick(_night(6)))

    event = _report(scheduler, WEEK_END + timedelta(seconds=10))

    assert [(t.planned, t.started) for t in event.scheduled] == [(3, 2)]
    assert scheduler._triggered == {}


def test_run_started_after_window_counts_for_its_due_time() -> None:
    task = ScheduledTask("demo", TARGET, "59 7 * * *")
    due = latest_due(task.schedule, WEEK_END + timedelta(seconds=10))
    assert due is not None

    (result,) = compare_plan(
        [task], {TARGET: {due}}, since=WEEK_END - timedelta(hours=1), until=WEEK_END
    )

    assert (result.planned, result.started) == (1, 1)


def test_due_time_at_window_end_belongs_to_next_window() -> None:
    task = ScheduledTask("demo", TARGET, "0 8 * * *")
    (result,) = compare_plan([task], {}, since=WEEK_END - timedelta(days=1), until=WEEK_END)
    assert result.planned == 1
    assert compare_plan([task], {}, since=WEEK_END - timedelta(hours=1), until=WEEK_END) == ()


@pytest.mark.parametrize("sunday", [datetime(2026, 3, 29), datetime(2026, 10, 25)])
def test_clock_change_does_not_create_missed_runs(berlin: ZoneInfo, sunday: datetime) -> None:
    task = ScheduledTask("demo", TARGET, "0 5 * * *")
    since = (sunday - timedelta(days=6)).replace(hour=8, tzinfo=berlin)
    until = (sunday + timedelta(days=1)).replace(hour=8, tzinfo=berlin)
    starts = [
        (sunday + timedelta(days=day)).replace(hour=5, second=20, tzinfo=berlin)
        for day in range(-5, 2)
    ]
    triggered = {due for start in starts if (due := latest_due(task.schedule, start)) is not None}

    (result,) = compare_plan([task], {TARGET: triggered}, since=since, until=until)

    assert (result.planned, result.started) == (7, 7)


@pytest.mark.parametrize("owner", ["gui", "scheduler-cli"])
@pytest.mark.parametrize(
    ("sunday", "schedule", "runs"),
    [
        (datetime(2026, 3, 29), "30 2 * * *", 1),
        (datetime(2026, 3, 29), "*/30 * * * *", 46),
        (datetime(2026, 10, 25), "30 2 * * *", 1),
        (datetime(2026, 10, 25), "*/30 * * * *", 50),
    ],
)
def test_scheduler_reports_night_of_clock_change_without_missed_runs(
    berlin: ZoneInfo, tmp_path: Path, owner: str, sunday: datetime, schedule: str, runs: int
) -> None:
    """Tick through the 24 hours (23 or 25 on the clock) between two reports."""
    scheduler = _scheduler(tmp_path, owner=owner)
    scheduler.config.global_.notifications.report_schedule = "0 8 * * *"
    scheduler.config.jobs["demo"].backup["local"].schedule = schedule
    previous_report = (sunday - timedelta(days=1)).replace(hour=8).astimezone(UTC)
    report = sunday.replace(hour=8).astimezone(UTC)
    history = scheduler._run_history_service
    tick = timedelta(minutes=5)
    now = previous_report
    if history is not None:
        # Aelterer Lauf, damit die Historie den ganzen Zeitraum abdeckt.
        _fill_history(scheduler, _record(previous_report - timedelta(days=1)))

    async def start_backup(*_: object) -> None:
        if history is not None:
            await history.create_run(_record(now, running=True))

    backup = AsyncMock(side_effect=start_backup)

    async def play() -> list[NotificationReportEvent]:
        nonlocal now
        with (
            patch("src.scheduler.cron.NotificationDispatcher") as dispatcher_cls,
            patch.object(scheduler, "_run_backup", new=backup),
        ):
            notify = dispatcher_cls.return_value.notify_report
            notify.return_value = NotificationDispatchResult(attempted=1, succeeded=1, failed=0)
            scheduler._last_check_time = now - tick
            while now < report:
                await scheduler._check_and_run(now)
                scheduler._last_check_time = now
                now += tick
            started = backup.await_count
            await scheduler._check_and_run(now)
            assert started == runs
            return [call.args[0] for call in notify.call_args_list]

    first, second = asyncio.run(play())

    assert (first.window_end, second.window_start) == (previous_report, previous_report)
    assert second.window_end == report
    assert [(t.planned, t.started) for t in second.scheduled] == [(runs, runs)]
