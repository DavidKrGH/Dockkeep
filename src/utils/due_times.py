"""Due times of cron schedules in the local time zone, including clock changes.

A cron expression describes wall-clock times. This module is the single place
that turns them into real points in time:

- A due time inside a skipped hour is caught up once, at the end of the gap.
- In a repeated hour a schedule is due only the first time.
- A schedule that covers every hour simply follows the clock: nothing is caught
  up, and it is due in both passes of a repeated hour.

The rules depend only on the schedule and the time zone, never on earlier runs,
so a scheduler restart cannot trigger a due time twice.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from croniter import CroniterBadDateError, croniter

_TICK = timedelta(microseconds=1)
# Weit unter dem Abstand zweier Umstellungen, auch bei Unterbrechungen der
# Sommerzeit im Ramadan (Marokko, rund ein Monat).
_TRANSITION_SCAN_STEP = timedelta(days=7)


def latest_due(schedule: str, moment: datetime) -> datetime | None:
    """Return the latest due time at or before ``moment``."""
    return next(_due_backwards(schedule, moment), None)


def next_due(schedule: str, moment: datetime) -> datetime | None:
    """Return the first due time after ``moment``."""
    return next(due_after(schedule, moment), None)


def due_after(schedule: str, moment: datetime) -> Iterator[datetime]:
    """Yield all due times after ``moment`` in ascending order."""
    instant = moment.astimezone(UTC)
    offset = _offset(instant)
    try:
        every_hour = _covers_every_hour(schedule)
        cron = croniter(schedule, _wall(instant, offset))
        while True:
            wall: datetime = cron.get_next(datetime)
            due = _instant(wall, offset)
            change = _first_change(instant, due)
            if change is None:
                instant = due
                if every_hour or not _is_repeated(wall, due):
                    yield due.astimezone()
                continue
            # Vor der Umstellung ist nichts mehr faellig: dahinter weitersuchen.
            instant, offset = change, _offset(change)
            resume = _wall(change, offset)
            if not every_hour and wall < resume:
                yield change.astimezone()
            else:
                resume -= _TICK
            cron = croniter(schedule, resume)
    except (CroniterBadDateError, ValueError, OverflowError):
        return


def _due_backwards(schedule: str, moment: datetime) -> Iterator[datetime]:
    """Yield all due times at or before ``moment`` in descending order."""
    instant = moment.astimezone(UTC)
    offset = _offset(instant)
    try:
        every_hour = _covers_every_hour(schedule)
        cron = croniter(schedule, _wall(instant, offset) + _TICK)
        while True:
            wall: datetime = cron.get_prev(datetime)
            due = _instant(wall, offset)
            change = _last_change(due, instant)
            if change is None:
                instant = due
                if every_hour or not _is_repeated(wall, due):
                    yield due.astimezone()
                continue
            instant = change - _TICK
            offset = _offset(instant)
            resume = _wall(change, offset)
            if not every_hour and wall >= resume:
                yield change.astimezone()
            cron = croniter(schedule, resume)
    except (CroniterBadDateError, ValueError, OverflowError):
        return


def _covers_every_hour(schedule: str) -> bool:
    hours = croniter.expand(schedule)[0][1]
    return hours == ["*"] or len(set(hours)) == 24


def _offset(instant: datetime) -> timedelta:
    """Return the UTC offset that the local time zone has at ``instant``."""
    return instant.astimezone().utcoffset() or timedelta(0)


def _wall(instant: datetime, offset: timedelta) -> datetime:
    return instant.replace(tzinfo=None) + offset


def _instant(wall: datetime, offset: timedelta) -> datetime:
    return (wall - offset).replace(tzinfo=UTC)


def _is_repeated(wall: datetime, instant: datetime) -> bool:
    """Tell whether ``instant`` is the second time the clock shows ``wall``."""
    return wall.replace(fold=0).astimezone(UTC) < instant


def _first_change(start: datetime, end: datetime) -> datetime | None:
    """Return the first clock change in ``(start, end]``."""
    offset = _offset(start)
    while start < end:
        probe = min(start + _TRANSITION_SCAN_STEP, end)
        if _offset(probe) != offset:
            return _locate_change(start, probe)
        start = probe
    return None


def _last_change(start: datetime, end: datetime) -> datetime | None:
    """Return the last clock change in ``(start, end]``."""
    offset = _offset(end)
    while start < end:
        probe = max(end - _TRANSITION_SCAN_STEP, start)
        if _offset(probe) != offset:
            return _locate_change(probe, end)
        end = probe
    return None


def _locate_change(before: datetime, after: datetime) -> datetime:
    """Narrow a clock change in ``(before, after]`` down to its exact second."""
    offset = _offset(before)
    low, high = int(before.timestamp()), int(after.timestamp())
    while high - low > 1:
        middle = (low + high) // 2
        if _offset(datetime.fromtimestamp(middle, UTC)) == offset:
            low = middle
        else:
            high = middle
    return datetime.fromtimestamp(high, UTC)
