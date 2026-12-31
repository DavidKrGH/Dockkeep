"""Tests for cron due times around clock changes."""

import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from itertools import takewhile

import pytest
from croniter import croniter

from src.scheduler.cron import _is_due, _report_window
from src.scheduler.report_plan import ScheduledTask, compare_plan
from src.services import scheduling
from src.utils.due_times import due_after, latest_due, next_due

SetZone = Callable[[str], None]
MARCH = datetime(2026, 3, 29)
OCTOBER = datetime(2026, 10, 25)
MINUTE = timedelta(minutes=1)
HOURLY_MARCH = ["00:00+0100", "01:00+0100", "03:00+0200", "04:00+0200"]
HOURLY_OCTOBER = ["00:00+0200", "01:00+0200", "02:00+0200", "02:00+0100", "03:00+0100"]


@pytest.fixture()
def set_zone(monkeypatch: pytest.MonkeyPatch) -> Iterator[SetZone]:
    def apply(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield apply
    monkeypatch.undo()
    time.tzset()


def _day(day: datetime) -> tuple[datetime, datetime]:
    return day.astimezone(UTC), (day + timedelta(days=1)).astimezone(UTC)


def _play(schedule: str, start: datetime, end: datetime, *, drift: int = 0) -> list[datetime]:
    """Run the scheduler's due check once a minute and return the starting ticks."""
    started = []
    now = start + timedelta(seconds=drift)
    last = now - MINUTE
    while now < end:
        if _is_due(schedule, now, 60, last, include_not_before=False):
            started.append(now)
        last, now = now, now + MINUTE
    return started


def _labels(moments: list[datetime]) -> list[str]:
    return [moment.astimezone().strftime("%H:%M%z") for moment in moments]


@pytest.mark.parametrize("drift", [0, 37])
@pytest.mark.parametrize(
    ("day", "schedule", "expected"),
    [
        (MARCH, "0 2 * * *", ["03:00+0200"]),
        (MARCH, "30 2 * * *", ["03:00+0200"]),
        (MARCH, "*/15 2 * * *", ["03:00+0200"]),
        (MARCH, "0 3 * * *", ["03:00+0200"]),
        (MARCH, "0 2,3 * * *", ["03:00+0200"]),
        (MARCH, "0 2 * * 1", []),
        (OCTOBER, "0 2 * * *", ["02:00+0200"]),
        (OCTOBER, "30 2 * * *", ["02:30+0200"]),
        (OCTOBER, "0 1-3 * * *", ["01:00+0200", "02:00+0200", "03:00+0100"]),
        (OCTOBER, "0 3 * * *", ["03:00+0100"]),
    ],
)
def test_fixed_hours_run_once(
    set_zone: SetZone, day: datetime, schedule: str, expected: list[str], drift: int
) -> None:
    set_zone("Europe/Berlin")
    assert _labels(_play(schedule, *_day(day), drift=drift)) == expected


@pytest.mark.parametrize(
    ("day", "schedule", "count", "first"),
    [
        (MARCH, "0 * * * *", 23, HOURLY_MARCH),
        (MARCH, "*/30 * * * *", 46, ["00:00+0100", "00:30+0100", "01:00+0100", "01:30+0100"]),
        (MARCH, "30 * * * *", 23, ["00:30+0100", "01:30+0100", "03:30+0200"]),
        (OCTOBER, "0 * * * *", 25, HOURLY_OCTOBER),
        (OCTOBER, "0 0-23 * * *", 25, HOURLY_OCTOBER),
        (OCTOBER, "*/30 * * * *", 50, ["00:00+0200", "00:30+0200", "01:00+0200"]),
    ],
)
def test_every_hour_follows_the_clock(
    set_zone: SetZone, day: datetime, schedule: str, count: int, first: list[str]
) -> None:
    set_zone("Europe/Berlin")
    started = _labels(_play(schedule, *_day(day)))
    assert len(started) == count
    assert started[: len(first)] == first


def test_restart_in_repeated_hour_does_not_start_again(set_zone: SetZone) -> None:
    set_zone("Europe/Berlin")
    second_pass = datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    for minutes in range(60):
        restart = second_pass + timedelta(minutes=minutes)
        assert not _is_due("0 2 * * *", restart, 60, restart)
        assert not _is_due("30 2 * * *", restart, 60, restart)


@pytest.mark.parametrize(
    ("zone", "day", "schedule", "expected"),
    [
        # Umstellung um Mitternacht
        ("America/Santiago", datetime(2026, 9, 6), "0 0 * * *", ["01:00-0300"]),
        ("America/Santiago", datetime(2026, 4, 4), "30 23 * * *", ["23:30-0300"]),
        # Umstellung um eine halbe Stunde
        ("Australia/Lord_Howe", datetime(2026, 10, 4), "15 2 * * *", ["02:30+1100"]),
        ("Australia/Lord_Howe", datetime(2026, 10, 4), "45 2 * * *", ["02:45+1100"]),
        ("Australia/Lord_Howe", datetime(2026, 4, 5), "45 1 * * *", ["01:45+1100"]),
    ],
)
def test_other_transition_times(
    set_zone: SetZone, zone: str, day: datetime, schedule: str, expected: list[str]
) -> None:
    set_zone(zone)
    assert _labels(_play(schedule, *_day(day))) == expected


@pytest.mark.parametrize("zone", ["UTC", "Asia/Kolkata"])
@pytest.mark.parametrize("schedule", ["0 2 * * *", "*/30 * * * *", "15 3 1,15 * 1"])
def test_zone_without_clock_change_matches_plain_cron(
    set_zone: SetZone, zone: str, schedule: str
) -> None:
    set_zone(zone)
    start, end = datetime(2026, 1, 1), datetime(2027, 1, 1)
    cron = croniter(schedule, start - MINUTE)
    expected = []
    while (due := cron.get_next(datetime)) < end:
        expected.append(due.astimezone())
    limit = end.astimezone()
    actual = takewhile(lambda due: due < limit, due_after(schedule, (start - MINUTE).astimezone()))
    assert list(actual) == expected


@pytest.mark.parametrize(
    ("zone", "days"),
    [
        ("Europe/Berlin", [MARCH, OCTOBER]),
        ("America/Santiago", [datetime(2026, 4, 5), datetime(2026, 9, 6)]),
        ("Australia/Lord_Howe", [datetime(2026, 4, 5), datetime(2026, 10, 4)]),
    ],
)
@pytest.mark.parametrize("schedule", ["30 2 * * *", "0 0 * * 0", "*/30 * * * *", "0 */2 * * *"])
def test_searching_forwards_and_backwards_agree(
    set_zone: SetZone, zone: str, days: list[datetime], schedule: str
) -> None:
    set_zone(zone)
    for day in days:
        start = (day - timedelta(days=8)).astimezone()
        end = (day + timedelta(days=8)).astimezone()
        forwards = list(takewhile(lambda due: due < end, due_after(schedule, start)))  # noqa: B023
        assert forwards == sorted(set(forwards))
        for previous, due in zip(forwards, forwards[1:], strict=False):
            assert latest_due(schedule, due) == due
            assert latest_due(schedule, due - timedelta(seconds=1)) == previous
            assert next_due(schedule, previous) == due


def test_unreachable_schedule_is_never_due() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert next_due("0 0 30 2 *", now) is None
    assert latest_due("0 0 30 2 *", now) is None


@pytest.mark.parametrize("day", [MARCH, OCTOBER])
def test_report_window_starts_at_previous_report(set_zone: SetZone, day: datetime) -> None:
    set_zone("Europe/Berlin")
    due = day.replace(hour=8)
    window = _report_window("0 8 * * *", due.astimezone() + timedelta(seconds=20))
    assert window == ((due - timedelta(days=1)).astimezone(), due.astimezone())


@pytest.mark.parametrize("day", [MARCH, OCTOBER])
@pytest.mark.parametrize(
    "schedule", ["0 2 * * *", "30 2 * * *", "0 * * * *", "30 * * * *", "*/30 * * * *"]
)
def test_report_plan_matches_started_runs(set_zone: SetZone, day: datetime, schedule: str) -> None:
    set_zone("Europe/Berlin")
    since, until = _day(day)
    started = _play(schedule, since, until, drift=20)
    triggered = {due for tick in started if (due := latest_due(schedule, tick)) is not None}

    (result,) = compare_plan(
        [ScheduledTask("demo", "target", schedule)], {"target": triggered}, since=since, until=until
    )

    assert (result.planned, result.started) == (len(started), len(started))


@pytest.mark.parametrize(
    ("now", "schedule", "expected"),
    [
        (datetime(2026, 3, 28, 18), "30 2 * * *", "2026-03-29 03:00:00+02:00"),
        (datetime(2026, 3, 28, 18), "0 8 * * *", "2026-03-29 08:00:00+02:00"),
        (datetime(2026, 10, 24, 18), "0 8 * * *", "2026-10-25 08:00:00+01:00"),
        (datetime(2026, 10, 25, 2, 10, fold=1), "30 2 * * *", "2026-10-26 02:30:00+01:00"),
    ],
)
def test_next_run_shows_actual_start(
    set_zone: SetZone,
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    schedule: str,
    expected: str,
) -> None:
    set_zone("Europe/Berlin")

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return now

    monkeypatch.setattr(scheduling, "datetime", Clock)
    assert str(scheduling.next_run_datetime(schedule)) == expected
