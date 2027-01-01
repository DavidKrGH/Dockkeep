"""Which configured tasks use which repository location.

Backups write to a repository, Rclone tasks copy one location to another. Both
are combined here into one entry per location, across all jobs. The mapping is
derived from the configuration alone: it needs neither the database nor access
to the paths, so it also works right after a reinstallation.
"""

import posixpath
from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum

from ..models.resolved_config import ResolvedAppConfig
from .locking import canonical_resource_id

RCLONE_REPOSITORY_PREFIX = "rclone:"


class LocationRole(StrEnum):
    """How a task uses a location."""

    BACKUP = "backup"
    RCLONE_SOURCE = "rclone_source"
    RCLONE_TARGET = "rclone_target"


@dataclass(frozen=True)
class LocationUser:
    """One task using a location.

    A backup and an Rclone task of the same job may share a name, so the role is
    part of the identity.
    """

    role: LocationRole
    job: str
    name: str


@dataclass(frozen=True)
class ConfiguredLocation:
    """One location with everything the configuration knows about it.

    Attributes:
        key: Canonical location key, the same one the artifact store uses.
        repository: Repository string for Restic.
        users: All tasks using the location: backups first, then Rclone tasks.
        backups: ``(job, backup)`` pairs whose password may open the location, in
            the order they should be tried. Empty if no backup leads here; the
            location then holds ordinary files as far as the configuration knows.
    """

    key: str
    repository: str
    users: tuple[LocationUser, ...]
    backups: tuple[tuple[str, str], ...]


def location_key(repository: str) -> str:
    """Keep absolute and relative remote paths distinct even when they share a lock."""
    remote, separator, path = repository.partition(":")
    if repository.startswith(RCLONE_REPOSITORY_PREFIX) and ":" in path:
        remote, separator, path = path.partition(":")
    # Options in a Restic remote may contain "/", e.g. rclone:nas,key_file=/id:/backup.
    if separator and remote and (is_rclone_repository(repository) or "/" not in remote):
        path = path.replace("\\", "/")
        if path.startswith("/"):
            path = "/" + path.lstrip("/")
        normalized = posixpath.normpath(path)
        return f"rclone:{remote}:{'' if normalized == '.' else normalized}"
    return canonical_resource_id(repository)


def is_rclone_repository(repository: str) -> bool:
    return repository.startswith(RCLONE_REPOSITORY_PREFIX)


def repository_for_rclone_endpoint(endpoint: str) -> str:
    """Return the Restic repository string for an Rclone source or target."""
    remote, separator, _path = endpoint.partition(":")
    if not separator or "/" in remote:
        return endpoint
    return f"{RCLONE_REPOSITORY_PREFIX}{endpoint}"


def endpoint_is_repository(endpoint: str, repository: str) -> bool:
    """Return whether an Rclone endpoint and a backup repository may be the same place.

    This decides whether a deleting sync is checked. Some remotes treat "path"
    and "/path" as the same directory, so both count as the same, as for locks.
    """
    return canonical_resource_id(endpoint, allow_direct_rclone=True) == canonical_resource_id(
        repository, allow_direct_rclone=False
    )


def configured_locations(config: ResolvedAppConfig) -> dict[str, ConfiguredLocation]:
    """Map every location used by a backup or an Rclone task, keyed by location key."""
    repositories: dict[str, str] = {}
    users: dict[str, list[LocationUser]] = defaultdict(list)
    own_backups: dict[str, list[tuple[str, str]]] = defaultdict(list)
    neighbours: dict[str, set[str]] = defaultdict(set)

    for job_name, job in sorted(config.jobs.items()):
        for backup_name, backup in sorted(job.backup.items()):
            key = location_key(backup.repository)
            repositories.setdefault(key, backup.repository)
            users[key].append(LocationUser(LocationRole.BACKUP, job_name, backup_name))
            own_backups[key].append((job_name, backup_name))
    for job_name, job in sorted(config.jobs.items()):
        for task_name, task in sorted(job.rclone.items()):
            source = repository_for_rclone_endpoint(task.source)
            target = repository_for_rclone_endpoint(task.target)
            source_key, target_key = location_key(source), location_key(target)
            repositories.setdefault(source_key, source)
            repositories.setdefault(target_key, target)
            users[source_key].append(LocationUser(LocationRole.RCLONE_SOURCE, job_name, task_name))
            users[target_key].append(LocationUser(LocationRole.RCLONE_TARGET, job_name, task_name))
            neighbours[source_key].add(target_key)
            neighbours[target_key].add(source_key)

    locations: dict[str, ConfiguredLocation] = {}
    for key, repository in repositories.items():
        distances = _connected_locations(key, neighbours)
        locations[key] = ConfiguredLocation(
            key=key,
            repository=repository,
            users=tuple(users[key]),
            backups=_password_backups(key, users[key], own_backups, distances),
        )
    return locations


def _connected_locations(key: str, neighbours: dict[str, set[str]]) -> dict[str, int]:
    """Return the number of Rclone tasks between a location and every one linked to it."""
    distances = {key: 0}
    frontier = {key}
    distance = 0
    while frontier:
        distance += 1
        frontier = {
            neighbour for current in frontier for neighbour in neighbours.get(current, ())
        } - distances.keys()
        distances.update(dict.fromkeys(frontier, distance))
    del distances[key]
    return distances


def _password_backups(
    key: str,
    users: list[LocationUser],
    own_backups: dict[str, list[tuple[str, str]]],
    distances: dict[str, int],
) -> tuple[tuple[str, str], ...]:
    """Backups at this location first, then those connected through Rclone tasks.

    Connected backups of a job that uses the location come before those of other
    jobs, nearer ones before those reached through further Rclone tasks.
    """
    jobs = {user.job for user in users}
    connected = [
        (job not in jobs, distance, job, name)
        for other, distance in distances.items()
        for job, name in own_backups.get(other, ())
    ]
    return (
        *own_backups.get(key, ()),
        *((job, name) for _other_job, _distance, job, name in sorted(connected)),
    )
